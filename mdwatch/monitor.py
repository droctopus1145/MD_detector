"""并行查询多台主机，并维护每台主机的任务/日志记忆。"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, Optional

from .logprogress import rank_log_paths
from .models import HostSnapshot
from .remote import (build_gpu_script, build_quick_probe, build_script,
                     parse_kv)
from .snapshot import build_snapshot, parse_probe
from .ssh import Channel, ChannelPool, HostEntry, tcp_probe


@dataclass
class HostState:
    host: HostEntry
    probe: dict = field(default_factory=dict)          # hostname/load/ncores/gpus
    probe_ok: bool = False
    probe_err: str = ""
    probe_latency: float = 0.0
    known: dict[str, str] = field(default_factory=dict)  # path -> pid（上一轮发现的日志）
    gpu_rows: str = ""                                   # 最近一次 GPU 采样原始记录
    gpu_at: float = 0.0                                  # 最近一次尝试的时间
    gpu_busy: bool = False
    gpu_none: bool = False                               # 已确认这台机器没有 GPU
    dead: bool = False                                   # 端口不可达：本轮不再尝试
    last: Optional[HostSnapshot] = None


class Monitor:
    def __init__(self, pool: ChannelPool, keyword_pattern: str = "md|step7|production",
                 timeout: float = 25.0, gpu_timeout: float = 30.0, depth: int = 2,
                 verbose: Callable[[str], None] = lambda _s: None):
        self.pool = pool
        self.pattern = keyword_pattern
        self.depth = max(0, depth)
        self.timeout = timeout
        self.gpu_timeout = gpu_timeout
        self.verbose = verbose
        # 单次模式（--once/--json）下 GPU 同步采集，保证输出完整
        self.block_on_gpu = False
        self.states: dict[str, HostState] = {h.alias: HostState(h) for h in pool.hosts}
        self.rates: dict[tuple, list[tuple[float, float]]] = {}
        self._req = 0
        self._lock = threading.Lock()

    # -- 工具 ---------------------------------------------------------------
    def _next_id(self) -> int:
        with self._lock:
            self._req += 1
            return self._req

    def run_cmd(self, alias: str, cmd: str, timeout: Optional[float] = None,
                idle_only: bool = False):
        ch = self.pool.pick_idle(alias) if idle_only else self.pool.pick(alias)
        if ch is None:
            return None
        try:
            return ch.run(cmd, timeout or self.timeout, self._next_id())
        finally:
            ch.release()

    # -- 探测 ---------------------------------------------------------------
    def probe(self, alias: str) -> HostState:
        st = self.states[alias]
        t0 = time.monotonic()
        res = self.run_cmd(alias, build_quick_probe(), timeout=self.timeout)
        st.probe_latency = time.monotonic() - t0
        if res is None or not res.ok:
            st.probe_ok = False
            st.probe_err = (res.err if res else "无连接") or "探测失败"
            return st
        st.probe = parse_probe(res.out)
        st.probe_ok = True
        st.probe_err = ""
        return st

    def probe_all(self, aliases: Optional[list[str]] = None,
                  skip: Optional[set[str]] = None) -> dict[str, HostState]:
        """并行探活；skip 里的主机直接标记为不可达（端口都不通，不用再等 SSH）。"""
        names = [n for n in (aliases or list(self.states))
                 if not skip or n not in skip]
        for n in (skip or set()):
            if n in self.states:
                st = self.states[n]
                st.probe_ok = False
                st.probe_err = "端口不可达"
                st.dead = True
        if not names:
            return self.states
        self.pool.start_all(names)
        with ThreadPoolExecutor(max_workers=max(1, len(names))) as ex:
            list(ex.map(self.probe, names))
        return self.states

    def port_probe_all(self, aliases: Optional[list[str]] = None,
                       timeout: float = 1.5) -> dict[str, bool]:
        names = aliases or list(self.states)
        out: dict[str, bool] = {}
        with ThreadPoolExecutor(max_workers=max(1, len(names))) as ex:
            futs = {ex.submit(tcp_probe, self.states[n].host, timeout): n for n in names}
            for f, n in futs.items():
                try:
                    out[n] = f.result()
                except Exception:
                    out[n] = False
        return out

    # -- 采集 ---------------------------------------------------------------
    def fetch(self, alias: str) -> HostSnapshot:
        st = self.states[alias]
        if st.dead:
            # 端口都不通，别再花一次 SSH 连接超时；保留上次数据并标注
            prev = st.last
            snap = HostSnapshot(alias=alias, dest=st.host.dest, ok=False,
                                error=st.probe_err or "端口不可达",
                                updated=time.time(), latency=0.0)
            if prev:
                snap.hostname = prev.hostname
                snap.ncores = prev.ncores
            st.last = snap
            return snap
        self._maybe_refresh_gpu(alias)
        known = [(pid, path) for path, pid in st.known.items()]
        script = build_script(known, head_n=500, tail_n=120, depth=self.depth)
        t0 = time.monotonic()
        res = self.run_cmd(alias, script, timeout=self.timeout)
        latency = time.monotonic() - t0
        if res is None or not res.ok:
            err = (res.err if res else "无连接") or "采集失败"
            if st.last and st.last.tasks:
                # 已有上一轮结果：保留任务内容，但明确标注为「过期」
                prev = st.last
                prev.ok = False
                prev.error = err
                prev.latency = latency
                prev.note = "显示上一轮数据"
                prev.updated = time.time()
                return prev
            snap = HostSnapshot(alias=alias, dest=st.host.dest, ok=False, error=err,
                                updated=time.time(), latency=latency)
            if st.last:
                snap.hostname = st.last.hostname
                snap.ncores = st.last.ncores
                snap.gpus = st.last.gpus
            st.last = snap        # 记住失败状态，界面上才会显示「连接失败」
            return snap
        text = res.out
        if st.gpu_rows:
            # GPU 是异步采样、独立连接取回的，这里拼回主采集文本
            text = text + "\n" + st.gpu_rows
        snap = build_snapshot(alias, st.host.dest, text, latency,
                              keyword_pattern=self.pattern, preprobe=st.probe)
        if not snap.hostname and st.probe:
            snap.hostname = st.probe.get("hostname", "")
        if not snap.ncores and st.probe:
            snap.ncores = st.probe.get("ncores", "")
            snap.load = st.probe.get("load", "")
            snap.gpu_count = st.probe.get("gpu_count", "")
        # 更新已知文件集合：优先保留与 MD 进程相关的、关键字得分高的
        discovered = _found_map(res.out)
        pid_of = {path: pid for pid, paths in discovered.items() for path in paths}
        last_pid: dict[str, str] = {}
        for rec in parse_kv(res.out).get("FILE", []):
            if len(rec) >= 2:
                last_pid[rec[1]] = rec[0]
        candidates = set(last_pid) | set(pid_of)
        ranked = rank_log_paths(list(candidates), self.pattern)
        st.known = {path: last_pid.get(path) or pid_of.get(path, "") for path in ranked[:24]}
        self._update_history(st, snap)
        st.last = snap
        return snap

    def _maybe_refresh_gpu(self, alias: str, max_age: float = 20.0) -> None:
        """GPU 采样单独跑在一条连接上（部分节点 nvidia-smi 要 10~20s）。

        用后台线程异步刷新并缓存，主采集不必等它，界面仍能拿到最近一次结果。
        """
        st = self.states[alias]
        if st.gpu_busy or st.gpu_none:
            return
        if st.gpu_at and time.monotonic() - st.gpu_at < max_age:
            return

        def apply(res) -> None:
            st.gpu_at = time.monotonic()
            if res is None or not res.ok:
                return
            rows = "\n".join(l for l in res.out.splitlines() if l.strip())
            if rows:
                st.gpu_rows = rows
            else:
                st.gpu_none = True     # nvidia-smi 有输出但没卡 → 别再来回问

        if self.block_on_gpu:
            apply(self.run_cmd(alias, build_gpu_script(), timeout=self.gpu_timeout))
            return

        def job() -> None:
            st.gpu_busy = True
            try:
                if self.pool.pick_idle(alias) is None:
                    return           # 通道都忙，下轮再试，绝不抢占主采集
                apply(self.run_cmd(alias, build_gpu_script(),
                                   timeout=self.gpu_timeout, idle_only=True))
            finally:
                st.gpu_busy = False

        threading.Thread(target=job, name=f"mdwatch-gpu-{alias}", daemon=True).start()

    def _update_history(self, st: HostState, snap: HostSnapshot) -> None:
        """记录每个任务的模拟时长采样，用于估算速度与 ETA。"""
        now = snap.updated
        for t in snap.tasks:
            pr = t.progress
            if not pr or pr.time_ps is None:
                continue
            key = (snap.alias, t.proc.pid, t.best_log.path if t.best_log else "")
            buf = self.rates.setdefault(key, [])
            buf.append((now, pr.time_ps))
            # GROMACS 默认每 5000 步才写一行日志，采样间隔可能长达几分钟，
            # 所以按时间而不是条数裁剪（保留最近 40 分钟）。
            cutoff = now - 2400
            if len(buf) > 600:
                del buf[: len(buf) - 600]
            while len(buf) > 4 and buf[0][0] < cutoff:
                buf.pop(0)
        # 清理已消失的任务
        live = {(snap.alias, t.proc.pid, t.best_log.path if t.best_log else "") for t in snap.tasks}
        for key in list(self.rates):
            if key[0] == snap.alias and key not in live:
                self.rates.pop(key, None)

    def speed(self, alias: str, pid: str, log: str,
              min_dt: float = 3.0) -> Optional[float]:
        """返回已观测的模拟速度 (ps / 秒)；样本不足以判断时返回 None。

        两点讲究：
        1. 日志是「一跳一跳」写的（GROMACS 按固定步数），同一数值会被采样很多次，
           所以先把采样压成「数值第一次出现」的序列，只用跳变之间的间隔算速率。
        2. **第一个数值要丢掉**：它可能是我们开始监控之前就写好的，它的「首次看到
           时间」远晚于真实写入时间，拿它做分母会把速度算快好几倍。
        """
        marks = self._marks(alias, pid, log)
        if len(marks) < 3:
            return None
        rates = []
        recent = marks[1:][-5:]
        for (t0, p0), (t1, p1) in zip(recent, recent[1:]):
            dt = t1 - t0
            if dt >= min_dt and p1 > p0:
                rates.append((p1 - p0) / dt)
        if not rates:
            return None
        rates.sort()
        return rates[len(rates) // 2]        # 取中位数，抗单次抖动

    def _marks(self, alias: str, pid: str, log: str) -> list[tuple[float, float]]:
        """把采样压缩成「数值第一次出现」的序列：(时间, 值)。"""
        buf = self.rates.get((alias, pid, log)) or []
        marks: list[tuple[float, float]] = []
        for ts, val in buf:
            if not marks or val != marks[-1][1]:
                marks.append((ts, val))
        return marks

    def stalled(self, alias: str, pid: str, log: str,
                floor: float = 120.0) -> Optional[float]:
        """日志里的模拟时长有多久没前进了（秒）；没停滞返回 None。

        GROMACS 按固定步数写日志，写日志的间隔取决于速度（这台 210 实测约 2 分钟
        一行）。所以阈值不是常数，而是「最近几次写日志间隔的 2.5 倍」，并设下限
        floor 秒，避免刚启动、样本少时误报。
        """
        marks = self._marks(alias, pid, log)
        if not marks:
            return None
        gaps = [b[0] - a[0] for a, b in zip(marks, marks[1:]) if b[0] > a[0]]
        recent = sorted(gaps[-6:])
        typical = recent[len(recent) // 2] if recent else 0.0
        limit = max(floor, typical * 2.5)
        age = time.time() - marks[-1][0]
        return age if age >= limit else None

    def fetch_all(self, aliases: Optional[list[str]] = None) -> list[HostSnapshot]:
        names = aliases or list(self.states)
        with ThreadPoolExecutor(max_workers=max(1, len(names))) as ex:
            return list(ex.map(self.fetch, names))

    # -- 交互（列表 / 结束任务） --------------------------------------------
    def list_dir(self, alias: str, path: str) -> str:
        from .remote import build_listdir_cmd
        res = self.run_cmd(alias, build_listdir_cmd(path))
        return res.out if res else "无连接"

    def kill(self, alias: str, pid: str, sig: str = "TERM") -> str:
        from .remote import build_kill_cmd
        res = self.run_cmd(alias, build_kill_cmd(pid, sig))
        if res is None:
            return "无连接"
        return res.out.strip() + (" " + res.err if res.err else "")

    def close(self) -> None:
        self.pool.close()


def _found_map(text: str) -> dict[str, list[str]]:
    from .remote import parse_kv
    out: dict[str, list[str]] = {}
    for rec in parse_kv(text).get("FOUND", []):
        if len(rec) >= 3:
            out.setdefault(rec[1], []).append(rec[2])
    return out
