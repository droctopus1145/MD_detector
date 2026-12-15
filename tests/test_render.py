"""渲染层测试：不连远端，直接喂快照，检查关键行是否出现。"""

import io
import time

from rich.console import Console

from mdwatch import render
from mdwatch.logprogress import Progress
from mdwatch.models import GpuInfo, HostSnapshot, LogFileInfo, ProcInfo, TaskView


def _snap() -> HostSnapshot:
    pr = Progress(kind="gromacs", step=2254000, time_ps=1127.0,
                  total_ps=10000.0, percent=11.27, remaining_ps=8873.0)
    lf = LogFileInfo(path="/w/production-10ns.log", display="/w/production-10ns.log",
                     pid="42", lines=24000, size=970000, progress=pr)
    p = ProcInfo(pid="42", ppid="1", cpu=190.0, mem=0.7, etime="02:43:06",
                 stat="R", args="gmx mdrun -deffnm production-10ns",
                 cwd="/w", dirlist=["a.log", "b.cpt"], gpus=["0"], role="engine")
    h = HostSnapshot(alias="210", dest="u@h", ok=True, hostname="debian",
                     ncores="224", load="200 210 211",
                     gpus=[GpuInfo(index="0", uuid="GPU-x", name="RTX 5090",
                                   util="92", mem_used="16296", mem_total="32607")],
                     gpu_count="1", latency=0.5, updated=time.time(),
                     cpu_line="%Cpu(s): 40.0 us, 5.0 sy, 55.0 id",
                     mem_line="KiB Mem : 100+total, 69+free, 31 used")
    h.tasks = [TaskView(proc=p, logs=[lf], role="engine")]
    return h


def _draw(panel) -> str:
    buf = io.StringIO()
    Console(file=buf, width=100, color_system=None).print(panel)
    return buf.getvalue()


def test_task_block_shows_both_duration_and_percent():
    h = _snap()
    t = h.tasks[0]
    out = _draw(render.task_block(h, t, 1, speed=0.00806))
    assert "11.27%" in out
    assert "1.127 ns" in out and "10.000 ns" in out       # 时长与总量同时出现
    assert "预计还需" in out                                # 有速度时给 ETA
    assert "ns/day" in out


def test_task_block_without_speed_hides_eta():
    h = _snap()
    out = _draw(render.task_block(h, h.tasks[0], 1, speed=None))
    assert "预计还需" not in out
    assert "11.27%" in out                                 # 没有速度也要显示进度


def test_task_block_flags_stalled_log():
    h = _snap()
    out = _draw(render.task_block(h, h.tasks[0], 1, speed=None, stalled=600))
    assert "未更新" in out


def test_host_panel_shows_gpu_and_cpu_summary():
    h = _snap()
    out = _draw(render.host_panel(h, 100, {}, {}))
    assert "RTX 5090" in out
    assert "主机 CPU" in out
    assert "45%" in out          # 100 - 55(idle) = 45
    assert "内存 31%" in out     # 31 / 100


def test_host_panel_idle_message():
    h = _snap()
    h.tasks = []
    out = _draw(render.host_panel(h, 100, {}, {}))
    assert "没有检测到 MD 任务" in out


def test_host_panel_failure_is_loud():
    h = HostSnapshot(alias="117", dest="u@h", ok=False, error="连接已断开")
    out = _draw(render.host_panel(h, 100, {}, {}))
    assert "连接失败" in out and "连接已断开" in out