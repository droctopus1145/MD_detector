"""进程分类：判断一个进程是不是真正的 MD 计算，而不是启动脚本或无关进程。

远端用粗正则筛出候选（避免传输全部进程的深度扫描），本地再用更严格规则定性：

* ``engine``   —— 直接就是 MD 引擎进程（gmx/mdrun/pmemd/namd2/lmp/openmm/cp2k...）
* ``wrapper``  —— shell / docker / srun 包装着 MD 引擎
* ``other``    —— 命中候选但其实无关（例如 ``gmx --version``、grep 关键字）
"""

from __future__ import annotations

import os
import re
import shlex

# 引擎可执行文件名（去掉版本后缀后比较）
ENGINE_NAMES = {
    "gmx", "gmx_mpi", "mdrun", "pmemd", "pmemd.cuda", "pmemd.cuda.mpi",
    "pmemd.mpi", "sander", "sander.mpi", "namd2", "lmp", "lmp_mpi",
    "lmp_gpu", "lmp_serial", "openmm", "cp2k.popt", "cp2k.psmp", "cp2k.ssmp",
    "melting", "automm", "mdgx",
}

# 外壳类可执行文件：其参数里可能还藏着真正的引擎
WRAPPER_NAMES = {
    "bash", "sh", "zsh", "dash", "ksh", "csh", "tcsh",
    "docker", "podman", "singularity", "apptainer", "srun", "sbatch",
    "mpirun", "mpiexec", "nohup", "setsid", "env", "time", "stdbuf",
    "taskset", "numactl",
}

# 明显不是计算的参数（版本/帮助/查看）
NON_RUN_FLAGS = {"--version", "-version", "-v", "--help", "-h", "-h.", "-license", "--list"}

_HELP_ARG_RE = re.compile(r"(^|[.\s])(version|help|license)\b", re.I)

_ENGINE_PATTERNS = [
    re.compile(r"^gmx(_mpi)?(_d|_avx\w*)?$"),
    re.compile(r"^mdrun(_mpi|_d)?$"),
    re.compile(r"^pmemd(\.cuda(\.mpi)?|\.mpi|\.cuda\d*)?$"),
    re.compile(r"^sander(\.mpi)?$"),
    re.compile(r"^namd2?$"),
    re.compile(r"^lmp(\S*)?$"),
    re.compile(r"^cp2k(\.\w+)?$"),
    re.compile(r"^openmm$"),
    re.compile(r"^automm$"),
    re.compile(r"^melting$"),
]


def _base(tok: str) -> str:
    tok = tok.strip("\"'")
    return os.path.basename(tok).lower()


def is_engine_name(name: str) -> bool:
    if name in ENGINE_NAMES:
        return True
    return any(p.match(name) for p in _ENGINE_PATTERNS)


def _tokens(args: str) -> list[str]:
    try:
        return shlex.split(args)
    except ValueError:
        return args.split()


def _looks_like_help(tokens: list[str]) -> bool:
    for t in tokens[1:]:
        if t.lower() in NON_RUN_FLAGS:
            return True
        if _HELP_ARG_RE.search(t) and t.startswith("-"):
            return True
    return False


def classify(args: str) -> tuple[str, str]:
    """返回 (role, engine_name)。

    role ∈ {engine, wrapper, other}
    """
    toks = _tokens(args)
    if not toks:
        return "other", ""

    # 1) 自己的可执行名直接是引擎
    if is_engine_name(_base(toks[0])):
        if _looks_like_help(toks):
            return "other", ""
        return "engine", _base(toks[0])

    # 2) 包装器（shell/docker/mpirun）里找引擎
    if _base(toks[0]) in WRAPPER_NAMES:
        # 只看前 30 个 token，避免把很长的内联脚本误判；
        # 内联脚本里的 "--version"/grep 之类的探测命令不算运行中的任务
        head = _expand(toks[1:], depth=2)
        if any(t.lower() in NON_RUN_FLAGS for t in head):
            return "other", ""
        for t in head:
            name = _base(t).lstrip("-")
            if not name or name in WRAPPER_NAMES:
                continue
            if is_engine_name(name):
                return "wrapper", name
        return "other", ""

    # 3) 其它：可能是绝对路径的引擎（/opt/gromacs/bin/gmx_mpi 已在 1 中覆盖）
    return "other", ""


def _expand(toks: list[str], depth: int = 2) -> list[str]:
    """把 bash -c "cmd ..." 这类 token 再拆一层，最多 depth 层。"""
    out: list[str] = []
    for t in toks[:30]:
        if t in ("-c", "-lc", "-ic") or not t:
            continue
        if " " in t or "\t" in t:
            if depth > 0:
                out.extend(_expand(_tokens(t), depth - 1))
                continue
        out.append(t)
        if len(out) >= 40:
            break
    return out


def is_active(role: str, cpu: float, gpus: list[str], has_progress: bool,
              threshold: float = 1.0) -> bool:
    """是否值得作为“任务卡片”展示。"""
    if role == "engine":
        return True
    if role == "wrapper":
        return bool(gpus) or cpu >= threshold or has_progress
    return has_progress or bool(gpus)
