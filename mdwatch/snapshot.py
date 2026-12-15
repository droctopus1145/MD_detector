"""从一次 SSH 返回的文本构造 HostSnapshot。"""

from __future__ import annotations

import os
import re
import time
from typing import Optional

from .logprogress import parse_log, score_filename
from .procclass import classify
from .models import GpuInfo, HostSnapshot, LogFileInfo, ProcInfo, TaskView
from .remote import parse_kv



# /proc/<pid>/root/... 形式：展示时去掉前缀
_ROOT_PREFIX = re.compile(r"^/proc/(\d+)/root")


def display_path(path: str) -> str:
    return _ROOT_PREFIX.sub("", path)


def _parse_ps_line(line: str) -> Optional[ProcInfo]:
    # 部分系统 LAST 字段可能不存在；这里以 ps 默认的 6 个前缀字段定位 args
    m = re.match(r"\s*(\d+)\s+(\d+)\s+([\d.]+)\s+([\d.]+)\s+(\S+)\s+(\S+)\s+(.*)$", line)
    if not m:
        return None
    return ProcInfo(pid=m.group(1), ppid=m.group(2), cpu=float(m.group(3)),
                    mem=float(m.group(4)), etime=m.group(5), stat=m.group(6),
                    args=m.group(7).strip())


def _nv_rows(text: str, tag: str = "NV") -> list[str]:
    """取出 NV 段的行（保留原顺序，供旧式 @@NVINFO 分隔解析用）。

    远端有两种写法：
    * 主采集脚本：`mark NV "<行>"` → "NV\\t<行>"
    * GPU 单独采集：`printf 'NV\\t%s\\n' "<行>"` → 同上
    """
    rows: list[str] = []
    for line in text.splitlines():
        if not line:
            continue
        if line.startswith(f"{tag}\t"):
            rows.append(line.split("\t", 1)[1])
        elif "\t" not in line and "," in line:
            rows.append(line)
    return rows


def _nv_split(text: str) -> tuple[list[str], list[str]]:
    """拆出 compute-apps 行与 GPU 信息行。

    支持三种形式：
    * 带前缀：``GV-img:pid, uuid, mem`` / ``GV-gpu:idx, uuid, ...``
    * 旧式分隔符：``@@NVINFO`` 之前是 apps，之后是 GPU
    * 无标记：按行特征判断
    """
    app: list[str] = []
    gpu: list[str] = []
    legacy: list[str] = []
    for raw in _nv_rows(text):
        if raw.startswith("GV-img:"):
            app.append(raw[len("GV-img:"):])
        elif raw.startswith("GV-gpu:"):
            gpu.append(raw[len("GV-gpu:"):])
        else:
            legacy.append(raw)

    if not (app or gpu) and legacy:
        if "@@NVINFO" in legacy:
            i = legacy.index("@@NVINFO")
            app = [x for x in legacy[:i] if x]
            gpu = [x for x in legacy[i + 1:] if x]
        else:
            app = [l for l in legacy if re.match(r"^\d+,\s*GPU-", l.strip())]
            gpu = [l for l in legacy if l not in app]
    return app, gpu


def _short_gpu_name(name: str) -> str:
    short = re.sub(r"^NVIDIA\s+", "", name)
    short = re.sub(r"\s+GeForce\s+", " ", short)
    short = re.sub(r"-SXM\d*", "", short)
    short = re.sub(r"[- ]\d+\s*G(?:B)?$", "", short)
    return short.strip()


def _parse_gpus(gpu_rows: list[str]) -> tuple[list[GpuInfo], dict[str, str]]:
    """GPU 信息行：每行 "idx, uuid, name, util, used, total"。"""
    gpus: list[GpuInfo] = []
    uuid2idx: dict[str, str] = {}
    for raw in gpu_rows:
        parts = [x.strip() for x in raw.split(",")]
        if len(parts) >= 6 and parts[0].isdigit():
            g = GpuInfo(index=parts[0], uuid=parts[1], name=parts[2],
                        util=parts[3], mem_used=parts[4], mem_total=parts[5])
            g.name = _short_gpu_name(g.name)
            gpus.append(g)
            uuid2idx[parts[1]] = parts[0]
    return gpus, uuid2idx


def _parse_compute_apps(app_rows: list[str], uuid2idx: dict[str, str]) -> dict[str, list[str]]:
    """compute-apps 行：每行 "pid, gpu_uuid, used_mem"。同一 pid 可能占多张卡。"""
    pid2gpu: dict[str, list[str]] = {}
    for raw in app_rows:
        parts = [x.strip() for x in raw.split(",")]
        if len(parts) >= 2 and parts[0].isdigit():
            idx = uuid2idx.get(parts[1], parts[1][-6:])
            pid2gpu.setdefault(parts[0], [])
            if idx not in pid2gpu[parts[0]]:
                pid2gpu[parts[0]].append(idx)
    return pid2gpu


def build_snapshot(alias: str, dest: str, text: str, latency: float,
                   *, keyword_pattern: str = "md|step7|production",
                   preprobe: Optional[dict] = None) -> HostSnapshot:
    snap = HostSnapshot(alias=alias, dest=dest, updated=time.time(), latency=latency)
    kv = parse_kv(text)

    # ---- 进程 ----
    procs: list[ProcInfo] = []
    for rec in kv.get("P", []):
        if rec:
            info = _parse_ps_line(rec[0])
            if info and info.pid != "0":
                procs.append(info)
    snap.procs = procs

    # ---- GPU ----
    app_rows, gpu_rows = _nv_split(text)
    gpus, uuid2idx = _parse_gpus(gpu_rows)
    pid2gpu = _parse_compute_apps(app_rows, uuid2idx)
    snap.gpus = gpus
    snap.gpu_pid_map = pid2gpu
    snap.gpu_names = {g.index: g.name for g in gpus}

    # ---- 主机 CPU / 内存（top） ----
    for rec in kv.get("TOP", []):
        if rec:
            snap.cpu_line = rec[0]
    for rec in kv.get("MEM", []):
        if rec:
            snap.mem_line = rec[0]

    # ---- 工作目录 / 目录清单 ----
    pid2cwd: dict[str, str] = {}
    pid2ls: dict[str, list[str]] = {}
    for rec in kv.get("CWD", []):
        if len(rec) >= 2:
            pid2cwd[rec[0]] = display_path(rec[1])
    for rec in kv.get("DIRLIST", []):
        if len(rec) >= 3:
            pid2ls[rec[0]] = [x for x in rec[2].split("|") if x]

    # ---- 容器（两条识别逻辑的结果归并） ----
    # CINFO: short \t name \t full_id \t mounts
    # PSC:   host_pid \t container_short        （路径 A：cgroup scope）
    # CP:    short \t name \t cpid \t "cpid args..." \t via   （路径 B：容器内进程）
    # CCWD:  short \t name \t cwd \t mounts
    # CDIR:  short \t name \t cwd \t "a|b|c"
    # CFILE/CHDR/CSTEP/CTALL/CHEAD: short \t relpath \t ...
    cname_of: dict[str, str] = {}
    for rec in kv.get("CINFO", []):
        if len(rec) >= 2:
            cname_of[rec[0]] = rec[1]
    pid2container: dict[str, str] = {}
    for rec in kv.get("PSC", []):
        if len(rec) >= 2 and rec[1] in cname_of:
            pid2container[rec[0]] = rec[1]

    container_procs: list[ProcInfo] = []
    cpid2key: dict[tuple[str, str], str] = {}
    # CT: short \t name \t host_pid \t "hpid pcpu args..."  —— 容器在宿主上的进程（有 CPU / GPU 关联）
    ct_by_container: dict[str, list[tuple[str, float, str]]] = {}
    for rec in kv.get("CT", []):
        if len(rec) < 4:
            continue
        short, cname, hpid, raw = rec[0], rec[1], rec[2], rec[3]
        parts = raw.split(None, 2)
        cpu = 0.0
        try:
            cpu = float(parts[1]) if len(parts) > 1 else 0.0
        except ValueError:
            cpu = 0.0
        cargs = parts[2] if len(parts) > 2 else raw
        ct_by_container.setdefault(short, []).append((hpid, cpu, cargs))
    for rec in kv.get("CP", []):
        if len(rec) < 4:
            continue
        short, cname, cpid, raw = rec[0], rec[1], rec[2], rec[3]
        m = re.match(r"\s*(\d+)\s+(.*)$", raw)
        args = (m.group(2) if m else raw).strip()
        key = f"c:{short}:{cpid}"
        cpid2key[(short, cpid)] = key
        # 同容器、同命令行 -> 对应宿主 pid 与 CPU
        hpid, cpu = "", 0.0
        for h, c, ha in ct_by_container.get(short, []):
            if ha.strip() == args.strip():
                hpid, cpu = h, c
                break
        container_procs.append(ProcInfo(
            pid=hpid or key, args=args, stat="R", cpu=cpu,
            container=cname or cname_of.get(short, ""),
            container_id=short, via="mount",
            container_pid=cpid, host_pid=hpid))
    for rec in kv.get("CCWD", []):
        if len(rec) < 3:
            continue
        short, cname, cwd = rec[0], rec[1], display_path(rec[2])
        for p in container_procs:
            if p.container_id == short:
                p.cwd = cwd
    for rec in kv.get("CDIR", []):
        if len(rec) < 4:
            continue
        short = rec[0]
        items = [x for x in rec[3].split("|") if x]
        for p in container_procs:
            if p.container_id == short:
                p.dirlist = items
    # 路径 A：宿主进程的容器归属（cgroup scope）
    for pid, short in pid2container.items():
        pass
    procs.extend(container_procs)

    # ---- 发现的日志路径 ----
    found: dict[str, list[tuple[str, str]]] = {}
    for rec in kv.get("FOUND", []):
        if len(rec) >= 3:
            found.setdefault(rec[1], []).append((rec[0], rec[2]))

    # ---- 日志摘要 -> 进度 ----
    file_records: dict[str, dict] = {}
    for key in ("HDR", "HEAD", "STEP", "CHK", "TAIL"):
        for rec in kv.get(key, []):
            if not rec:
                continue
            d = file_records.setdefault(rec[0], {})
            if key == "HDR":
                d["lines"] = int(rec[1]) if len(rec) > 1 and rec[1].isdigit() else 0
                d["size"] = int(rec[2]) if len(rec) > 2 and rec[2].lstrip("-").isdigit() else 0
            else:
                d[key.lower()] = rec[1] if len(rec) > 1 else ""
    file_pid: dict[str, str] = {}
    file_disp: dict[str, str] = {}
    for rec in kv.get("FILE", []):
        if len(rec) >= 3:
            file_pid[rec[1]] = rec[0]
            file_disp[rec[1]] = rec[2]
        elif len(rec) >= 2:
            file_pid[rec[0]] = rec[1]

    # 容器内文件：键用 "c:<short>:<relpath>" 避免与宿主路径混淆
    cfile_key: dict[tuple[str, str], str] = {}
    for key in ("CFILE", "CHDR", "CSTEP", "CTALL", "CHEAD"):
        for rec in kv.get(key, []):
            if len(rec) < 2:
                continue
            short, rel = rec[0], rec[1]
            k = f"c:{short}:{rel}"
            cfile_key[(short, rel)] = k
            d = file_records.setdefault(k, {})
            if key == "CHDR":
                d["lines"] = int(rec[2]) if len(rec) > 2 and rec[2].isdigit() else 0
                d["size"] = int(rec[3]) if len(rec) > 3 and rec[3].lstrip("-").isdigit() else 0
            elif key == "CSTEP":
                d["step"] = rec[2] if len(rec) > 2 else ""
            elif key == "CTALL":
                d["tail"] = rec[2] if len(rec) > 2 else ""
            elif key == "CHEAD":
                d["head"] = rec[2] if len(rec) > 2 else ""
            file_disp[k] = rel
    # 容器内文件 -> 所属容器进程（同容器内按 pid=1 的引擎进程归属）
    for (short, _rel), k in cfile_key.items():
        owner = next((p.pid for p in container_procs if p.container_id == short), "")
        if owner:
            file_pid[k] = owner
            found.setdefault(owner, []).append(("container", k))

    logs: list[LogFileInfo] = []
    for path, d in file_records.items():
        if "lines" not in d:
            continue
        sample = "\n".join(filter(None, [
            d.get("head", "").replace("\x01", "\n"),
            d.get("step", ""),
            d.get("chk", "").replace("\x01", "\n"),
            d.get("tail", "").replace("\x01", "\n"),
        ]))
        if not sample.strip():
            continue
        prog = parse_log(sample, filename=os.path.basename(path))
        logs.append(LogFileInfo(path=path, display=file_disp.get(path) or display_path(path),
                                pid=file_pid.get(path, ""), source="file",
                                lines=d.get("lines", 0), size=d.get("size", 0),
                                progress=prog))

    # ---- 归并为任务 ----
    by_pid = {p.pid: p for p in procs}
    for pid, cwd in pid2cwd.items():
        if pid in by_pid:
            by_pid[pid].cwd = cwd
            by_pid[pid].dirlist = pid2ls.get(pid, [])
    for pid, idxs in pid2gpu.items():
        if pid in by_pid:
            by_pid[pid].gpus = list(idxs)
    for p in procs:
        role, _engine = classify(p.args)
        p.role = role
        p.is_md = role in ("engine", "wrapper")

    def log_key(lf: LogFileInfo):
        pr = lf.progress
        # 优先级：文件名关键字 > 有进度 > (mdinfo 最实时) > 行数/大小
        base = os.path.basename(lf.path).lower()
        live = 3 if base == "mdinfo" else (2 if lf.path.endswith(".stdout") else 0)
        return (score_filename(lf.path, keyword_pattern),
                1 if (pr and pr.ok) else 0,
                live, lf.size, lf.lines)

    attached: set[str] = set()
    tasks: list[TaskView] = []
    for p in procs:
        cand: list[LogFileInfo] = []
        for _src, path in found.get(p.pid, []):
            if path in attached:
                continue
            lf = next((l for l in logs if l.path == path), None)
            if lf is None:
                continue
            cand.append(lf)
            attached.add(path)
        cand.sort(key=log_key, reverse=True)
        has_prog = any(l.progress and l.progress.ok for l in cand)
        role = "engine" if p.role == "engine" else ("wrapper" if p.role == "wrapper" else "other")
        if not _keep(role, p, has_prog):
            continue
        tasks.append(TaskView(proc=p, logs=cand, role=role))

    # 按日志归属 pid 再挂一遍（远端 FILE 记录带回 pid）
    for lf in logs:
        if lf.path in attached or not lf.pid:
            continue
        t = next((t for t in tasks if t.proc.pid == lf.pid), None)
        if t is not None:
            t.logs.append(lf)
            t.logs.sort(key=log_key, reverse=True)
            attached.add(lf.path)

    snap.tasks = _finalize_tasks(tasks)
    snap.all_logs = [l for l in logs if l.path not in attached]

    if preprobe:
        snap.hostname = preprobe.get("hostname", "")
        snap.ncores = preprobe.get("ncores", "")
        snap.load = preprobe.get("load", "")
    if gpus:
        snap.gpu_count = str(len(gpus))
    return snap


def _keep(role: str, p: ProcInfo, has_prog: bool) -> bool:
    """一个进程是否值得作为任务展示。"""
    if role == "engine":
        return True
    if role == "wrapper":
        return bool(p.gpus) or p.cpu >= 1.0 or has_prog
    return has_prog or bool(p.gpus)


def _finalize_tasks(tasks: list[TaskView]) -> list[TaskView]:
    """合并同一进程树里的重复卡片。

    ``bash -c "gmx mdrun ..."`` 与它 fork 出的 ``gmx mdrun ...`` 属于同一任务，
    只保留真正在计算的那个（有 GPU / 有进度 / CPU 高）。
    """
    by_pid = {t.proc.pid: t for t in tasks}
    if len(tasks) < 2:
        return tasks

    def score(t: TaskView) -> tuple:
        p = t.proc
        return (0 if t.role == "engine" else 1,
                0 if t.has_progress else 1,
                0 if p.gpus else 1,
                -p.cpu)

    # 被父任务吸收掉的子任务 pid
    drop: set[str] = set()
    for t in tasks:
        if t.role != "wrapper":
            continue
        for other in tasks:
            if other is t:
                continue
            if other.proc.pid in drop:
                continue
            if other.proc.ppid == t.proc.pid:
                # 子任务是 engine → 丢父；否则父保留
                if other.role == "engine":
                    drop.add(t.proc.pid)
                elif score(other) < score(t):
                    drop.add(other.proc.pid)
    kept = [t for t in tasks if t.proc.pid not in drop]

    # 同一根进程下若还有多条，只留最优
    groups: dict[str, list[TaskView]] = {}
    for t in kept:
        groups.setdefault(_root_of(t.proc.pid, by_pid), []).append(t)
    out: list[TaskView] = []
    for root, items in groups.items():
        out.append(min(items, key=score))
    out.sort(key=lambda t: (0 if t.has_progress else 1, t.proc.pid))
    return out


def _root_of(pid: str, by_pid: dict[str, TaskView]) -> str:
    cur, guard = pid, 0
    while guard < 40:
        guard += 1
        t = by_pid.get(cur)
        if t is None:
            return cur
        parent = t.proc.ppid
        if parent not in by_pid:
            return cur
        cur = parent
    return cur


def parse_probe(text: str) -> dict:
    out: dict[str, str] = {}
    for line in text.splitlines():
        parts = line.split("\t", 1)
        if len(parts) == 2:
            out[parts[0].strip().lower()] = parts[1].strip()
    return {
        "hostname": out.get("host", ""),
        "load": out.get("load", ""),
        "ncores": out.get("ncores") or out.get("ncores2", ""),
        "gpu_count": out.get("gpucount", ""),
        "whoami": out.get("whoami", ""),
    }