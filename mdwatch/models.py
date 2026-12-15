"""数据模型。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from .logprogress import Progress


@dataclass
class ProcInfo:
    pid: str
    ppid: str = ""
    cpu: float = 0.0
    mem: float = 0.0
    etime: str = ""
    stat: str = ""
    args: str = ""
    role: str = "other"          # engine / wrapper / other（procclass.classify）

    # 由远端 / 本地补充
    cwd: str = ""
    dirlist: list[str] = field(default_factory=list)
    gpus: list[str] = field(default_factory=list)   # 形如 ["2", "3"]
    is_md: bool = False

    # 容器归属（两种识别逻辑共用）
    container: str = ""          # 容器名，空表示不在容器里 / 未识别
    container_id: str = ""
    via: str = ""                # cgroup（cgroup scope）/ mount（容器归属+挂载路径）
    host_pid: str = ""           # 容器内 pid 对应的宿主 pid（cgroup 路线为空）
    container_pid: str = ""      # 容器内 pid（mount 路线有值）

    @property
    def display_pid(self) -> str:
        """面板上显示的 pid：容器任务显示容器内 pid。"""
        return self.container_pid or self.pid

    @property
    def is_running(self) -> bool:
        return "Z" not in self.stat  # Z = zombie

    @property
    def state_label(self) -> str:
        s = self.stat or ""
        if "D" in s:
            return "D"
        if "R" in s:
            return "R"
        if "S" in s:
            return "S"
        if "T" in s:
            return "T"
        if "Z" in s:
            return "Z"
        return s[:1] or "?"

    @property
    def short_cmd(self) -> str:
        return self.args.split()[0] if self.args else ""


@dataclass
class LogFileInfo:
    path: str                     # 实际访问路径（可能是 /proc/<pid>/root/...）
    display: str = ""             # 展示路径（去掉 /proc/<pid>/root 前缀）
    pid: str = ""
    source: str = "scan"          # proc / scan / file
    lines: int = 0
    size: int = 0
    progress: Optional[Progress] = None

    def label(self) -> str:
        return self.display or self.path


@dataclass
class TaskView:
    """一个“任务” = 一个 MD 进程（可能带多个日志）。"""
    proc: ProcInfo
    logs: list[LogFileInfo] = field(default_factory=list)
    # engine: 真正的 MD 引擎进程；wrapper: 启动它的 shell/docker；orphan: 只有日志
    role: str = "engine"
    # 识别来源：直接扫描（空）/ cgroup（cgroup scope）/ mount（容器归属+挂载路径）
    via: str = ""

    @property
    def container(self) -> str:
        return self.proc.container

    @property
    def best_log(self) -> Optional[LogFileInfo]:
        return self.logs[0] if self.logs else None

    @property
    def progress(self) -> Optional[Progress]:
        b = self.best_log
        return b.progress if b else None

    @property
    def has_progress(self) -> bool:
        pr = self.progress
        return bool(pr and pr.ok)


@dataclass
class GpuInfo:
    index: str = ""
    uuid: str = ""
    name: str = ""
    util: str = ""
    mem_used: str = ""
    mem_total: str = ""


@dataclass
class HostSnapshot:
    alias: str
    dest: str
    ok: bool = True
    error: str = ""
    hostname: str = ""
    ncores: str = ""
    load: str = ""
    gpu_count: str = ""
    procs: list[ProcInfo] = field(default_factory=list)
    gpus: list[GpuInfo] = field(default_factory=list)
    gpu_names: dict[str, str] = field(default_factory=dict)     # idx -> 短名
    gpu_pid_map: dict[str, list[str]] = field(default_factory=dict)  # pid -> [gpu idx]
    tasks: list[TaskView] = field(default_factory=list)
    all_logs: list[LogFileInfo] = field(default_factory=list)
    updated: float = 0.0
    latency: float = 0.0
    note: str = ""
    cpu_line: str = ""      # top 的 %Cpu 行
    mem_line: str = ""      # top 的 KiB Mem 行
