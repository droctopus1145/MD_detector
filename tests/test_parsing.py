"""解析层单测（不依赖真实服务器）。"""

import math
import types
import sys

import pytest_shim  # noqa: F401  提供 pytest.approx

from mdwatch import remote
from mdwatch.logprogress import parse_log, fmt_duration, score_filename
from mdwatch.snapshot import build_snapshot, parse_probe


GMX_LOG_HEAD = """
                         :-) GROMACS - gmx mdrun, 2025.1 (-:
Input Parameters:
   integrator                     = md
   tinit                          = 0
   dt                             = 0.002
   nsteps                         = 250000000
   nstlog                         = 1000
Simulations has constraints. Rerun does not recalculate constraints.
           Step           Time
              0        0.00000
"""

GMX_STEP_LAST = "         500000     1000.00000"


def test_gromacs_progress():
    sample = GMX_LOG_HEAD + "\n" + GMX_STEP_LAST + "\n"
    p = parse_log(sample, filename="md.log")
    assert p.kind == "gromacs"
    assert p.step == 500000
    assert p.time_ps == pytest_shim.approx(1000.0)
    assert p.total_ps == pytest_shim.approx(500000.0)
    assert p.percent == pytest_shim.approx(0.2)
    assert fmt_duration(p.total_ps) == "500.000 ns"
    assert "ns" in p.time_human()


def test_gromacs_real_world_step_header():
    txt = ("Input Parameters:\n   dt = 0.002\n   nsteps = 1000000\n"
           "          @@@ Step           Time\n"
           "              0        0.00000\n"
           "        @@@ Step           Time\n"
           "          5000       10.00000\n")
    p = parse_log(txt)
    assert p.step == 5000
    assert p.time_ps == pytest_shim.approx(10.0)
    assert p.percent == pytest_shim.approx(0.5)


def test_gromacs_tinit_offset():
    txt = ("dt = 0.002\n tinit = 1000.0\n nsteps = 100000\n"
           "           Step           Time\n"
           "          10000     1020.00000\n")
    p = parse_log(txt)
    assert p.time_ps == pytest_shim.approx(20.0)
    assert p.total_ps == pytest_shim.approx(200.0)


def test_amber_progress():
    txt = ("|  NSTEP    TIME(PS)      TEMP(K)\n"
           "NSTLIM = 1000000, DT = 0.002000\n"
           "     NSTEP =    50000   TIME(PS) =   100.000  TEMP(K) =   300.00\n")
    p = parse_log(txt, filename="prod.out")
    assert p.kind == "amber"
    assert p.step == 50000
    assert p.percent == pytest_shim.approx(5.0)


def test_unknown_log():
    p = parse_log("hello world\n")
    assert not p.ok


NV_SAMPLE_PREFIXED = """\
GV-img:1001, GPU-aaaa-1111, 8123
GV-img:1001, GPU-bbbb-2222, 7900
GV-gpu:0, GPU-aaaa-1111, NVIDIA A100-SXM4-80GB, 97, 8123, 81920
GV-gpu:1, GPU-bbbb-2222, NVIDIA A100-SXM4-80GB, 95, 7900, 81920
"""

PS_SAMPLE = """\
  1001     1 199.0  3.2  2-10:00:00 Rl  gmx_mpi mdrun -s md.tpr -deffnm md -gpu_id 2,3 -ntomp 32
  1002     1   0.1  0.1  2-10:00:00 Sl  bash run_step7.sh
  1003  1001  50.0  1.0  2-09:59:00 Rl  /opt/gromacs/bin/gmx_mpi mdrun -s md.tpr
"""

NV_SAMPLE = """\
1001, GPU-aaaa-1111, 8123
1001, GPU-bbbb-2222, 7900
@@NVINFO
0, GPU-aaaa-1111, NVIDIA A100-SXM4-80GB, 97, 8123, 81920
1, GPU-bbbb-2222, NVIDIA A100-SXM4-80GB, 95, 7900, 81920
"""

KV_EXTRA = {
    "CWD": ["1001\t/home/u/proj/step7_production"],
    "DIRLIST": ["1001\t/home/u/proj/step7_production\tmd.log|md.tpr|topol.top"],
    "FOUND": ["proc\t1001\t/home/u/proj/step7_production/md.log"],
    "HDR": ["/home/u/proj/step7_production/md.log\t1200\t900000"],
    "HEAD": ["/home/u/proj/step7_production/md.log\t" + GMX_LOG_HEAD.replace("\n", "\x01")],
    "STEP": ["/home/u/proj/step7_production/md.log\t" + GMX_STEP_LAST],
    "FILE": ["1001\t/home/u/proj/step7_production/md.log"],
}

LOG = "/home/u/proj/step7_production/md.log"


def _to_kv(d: dict) -> str:
    out = []
    for k, recs in d.items():
        for r in recs:
            out.append("\t".join([k, r]))
    return "\n".join(out)


def test_build_snapshot():
    nv = "\n".join("NV\t" + line for line in NV_SAMPLE.splitlines())
    text = (_to_kv({"P": PS_SAMPLE.splitlines()}) + "\n" + nv + "\n"
            + _to_kv(KV_EXTRA))
    snap = build_snapshot("server210", "zyt0318@10.109.92.210", text, 0.42)
    assert len(snap.procs) == 3
    assert snap.gpus and snap.gpus[0].index == "0"
    assert snap.gpus[0].name == "A100"
    assert snap.gpu_pid_map["1001"] == ["0", "1"]
    task = next(t for t in snap.tasks if t.proc.pid == "1001")
    assert task.proc.cwd.endswith("step7_production")
    assert task.proc.gpus == ["0", "1"]
    assert task.best_log.path == LOG
    assert task.progress.step == 500000
    assert task.progress.percent == pytest_shim.approx(0.2)
    assert "bash run_step7.sh" in next(p.args for p in snap.procs if p.pid == "1002")


def test_build_snapshot_prefixed_gpu():
    """GPU 单独采集时用 GV-img/GV-gpu 前缀，顺序不保证。"""
    nv = "\n".join("NV\t" + line for line in NV_SAMPLE_PREFIXED.splitlines())
    text = (_to_kv({"P": PS_SAMPLE.splitlines()}) + "\n" + nv + "\n"
            + _to_kv(KV_EXTRA))
    snap = build_snapshot("server210", "zyt0318@10.109.92.210", text, 0.42)
    assert [g.index for g in snap.gpus] == ["0", "1"]
    assert snap.gpus[0].name == "A100"
    assert snap.gpu_pid_map["1001"] == ["0", "1"]


def test_checkpoint_rate_from_log():
    """有 checkpoint 时间戳时，不依赖两轮采样也能算出 ns/day。"""
    chk = ("Writing checkpoint, step 2247400 at Mon Dec 14 08:05:09 2026\n"
           "Writing checkpoint, step 2249600 at Mon Dec 14 08:10:17 2026\n"
           "Writing checkpoint, step 2251800 at Mon Dec 14 08:15:21 2026\n")
    sample = ("GROMACS - gmx mdrun\n nsteps = 20000000\n dt = 0.0005\n" + chk
              + "\nStep           Time\n        2254000     1127.00000\n")
    p = parse_log(sample, filename="production-10ns.log")
    assert p.ok and p.step == 2254000
    assert p.total_ps == pytest_shim.approx(10000.0)
    assert p.ns_per_day is not None
    # 2200 步 × 0.0005 ps = 1.1 ps / 304s ≈ 0.31 ns/day
    assert 0.2 < p.ns_per_day < 0.5


def test_no_checkpoint_still_parses():
    sample = ("GROMACS - gmx mdrun\n nsteps = 1000\n dt = 0.002\n"
              "\nStep           Time\n         500      1.00000\n")
    p = parse_log(sample, filename="md.log")
    assert p.ok and p.percent == pytest_shim.approx(50.0)
    assert p.ns_per_day is None


def test_parse_probe():
    txt = "HOST\tserver210\nLOAD\t1.2 0.9 0.5\nNCORES\t64\nGPUCOUNT\t4\nWHOAMI\tzyt\n"
    d = parse_probe(txt)
    assert d["hostname"] == "server210"
    assert d["ncores"] == "64"
    assert d["gpu_count"] == "4"


def test_build_script_quotes():
    s = remote.build_script([("1001", "/tmp/a b/md.log")])
    assert "'/tmp/a b/md.log'" in s
    assert "MDWATCH" not in s
    assert "1001" in s


def test_kill_cmd_sanitizes():
    assert "kill -TERM" in remote.build_kill_cmd("123", "term")
    assert "kill -KILL" in remote.build_kill_cmd("123; rm -rf /", "KILL")


def test_score_filename():
    assert score_filename("md_1ns.log") > score_filename("leap.log")
    assert score_filename("step7_production_md.log") > score_filename("random.log")


# ---------------------------------------------------------------------------
# 容器任务识别（两条逻辑：cgroup scope / 容器归属 + 挂载路径）
# ---------------------------------------------------------------------------

MOUNTS_ZYT = ("/tmp/nvidia-mps=>/tmp/nvidia-mps;"
              "/data2/zyt/CoDH_optimize/ABMD/replica_01/restart_gpu1=>/root;")
ABMD_HEAD = ("                      :-) GROMACS - gmx mdrun, 2026.1 (-:\n"
             "Command line:\n"
             "  gmx mdrun -s abmd_500ns.tpr -deffnm abmd_500ns -ntomp 6 -gpu_id 1\n"
             "   tinit                          = 0\n"
             "   dt                             = 0.002\n"
             "   nsteps                         = 250000000\n")


def _container_kv(short: str = "8ea4fd8b2ffe", name: str = "codh-ld-r01") -> dict:
    args = "gmx mdrun -s abmd_500ns.tpr -deffnm abmd_500ns -ntomp 6 -gpu_id 1"
    head = ABMD_HEAD.replace("\n", "\x01")
    tail = ("   51140000   102280.00000\n".replace("\n", "\x01"))
    return {
        # 宿主上的容器内进程：有宿主 pid / CPU，可关联 nvidia-smi
        "CT": [f"{short}\t{name}\t24781\t24781 596 {args}"],
        # 容器内 pid（展示用）
        "CP": [f"{short}\t{name}\t1\t1 {args}\tmount"],
        "CINFO": [f"{short}\t{name}\t{short}0000\t{MOUNTS_ZYT}"],
        "CCWD": [f"{short}\t{name}\t/root\t{MOUNTS_ZYT}"],
        "CDIR": [f"{short}\t{name}\t/root\tabmd_500ns.part0007.log|COLVAR|plumed.dat"],
        "CFILE": [f"{short}\tabmd_500ns.part0007.log"],
        "CHDR": [f"{short}\tabmd_500ns.part0007.log\t91989\t4688452"],
        "CSTEP": [f"{short}\tabmd_500ns.part0007.log\t"],
        "CHEAD": [f"{short}\tabmd_500ns.part0007.log\t{head}"],
        "CTALL": [f"{short}\tabmd_500ns.part0007.log\t{tail}"],
        # GPU：pid 是宿主 pid，与 CT 对应
        "NV": [f"GV-gpu:1, GPU-uuid-1, NVIDIA A100-SXM4-80GB, 97, 8123, 81920",
               "GV-img:24781, GPU-uuid-1, 432"],
    }


def test_container_task_via_mount():
    """104 这类节点：任务属主是 root，只能靠容器挂载路径识别。"""
    kv = _container_kv()
    text = _to_kv({k: v for k, v in kv.items() if k != "NV"}) + "\n" + \
        "\n".join("NV\t" + x for x in kv["NV"])
    snap = build_snapshot("104", "zyt@10.109.91.104", text, 1.1)
    assert len(snap.tasks) == 1
    t = snap.tasks[0]
    assert t.proc.container == "codh-ld-r01"
    assert t.proc.display_pid == "1"          # 面板显示容器内 pid
    assert t.proc.pid == "24781"              # 内部用宿主 pid 关联 GPU
    assert t.proc.gpus == ["1"]
    assert t.proc.cpu == pytest_shim.approx(596.0)
    assert t.proc.dirlist and t.proc.dirlist[0] == "abmd_500ns.part0007.log"
    assert t.progress is not None and t.progress.ok
    assert t.progress.percent == pytest_shim.approx(102280.0 / 500000.0 * 100, rel=1e-3)


def test_container_task_via_cgroup():
    """210 这类节点：容器内 UID 映射到宿主，靠 cgroup scope 关联容器名。"""
    ps = ("2057846 2057563 182 3.1 02:54:37 R gmx mdrun -deffnm production-10ns -ntomp 8")
    kv = {
        "P": [ps],
        "CWD": ["2057846\t/build/validate/run"],
        "DIRLIST": ["2057846\t/build/validate/run\tproduction-10ns.log|mdinfo"],
        "PSC": ["2057846\t95eaa6326f34"],
        "CINFO": [f"95eaa6326f34\topesmultit-ani2x-210-gpu0\t95eaa6326f34abcdef\t/data/zyt/x=>/build;"],
    }
    snap = build_snapshot("210", "zyt0318@10.109.92.210", _to_kv(kv), 0.5)
    p = next(x for x in snap.procs if x.pid == "2057846")
    assert p.via == ""            # 宿主进程本身不是容器内进程
    assert p.container == ""      # 归属由 PSC 记录提供，避免和容器内进程重复
