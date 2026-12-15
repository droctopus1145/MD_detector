"""主循环：持续刷新 + 键盘交互。"""

from __future__ import annotations

import os
import re
import select
import sys
import threading
import time
from typing import Optional

from rich.console import Console, Group
from rich.live import Live
from rich.text import Text

from . import render
from .monitor import Monitor
from .window import Frame


class KeyReader:
    """非阻塞读取单键（Unix termios）。"""

    def __init__(self):
        self.enabled = False
        self._old = None
        try:
            import termios
            import tty
            self._termios = termios
            if sys.stdin.isatty():
                self._fd = sys.stdin.fileno()
                self._old = termios.tcgetattr(self._fd)
                tty.setcbreak(self._fd)
                self.enabled = True
        except Exception:
            self.enabled = False

    def poll(self, timeout: float = 0.0) -> list[str]:
        """读一次按键；方向键等 ESC 序列会被聚合到同一个列表里。"""
        if not self.enabled:
            return []
        keys: list[str] = []
        try:
            r, _, _ = select.select([self._fd], [], [], timeout)
            if not r:
                return []
            raw = os.read(self._fd, 64)
            if not raw:
                return []
            keys = list(raw.decode("utf-8", "ignore"))
            # ESC 开头的序列可能还没读完：等到 40ms 内没有新字节为止
            if keys and keys[0] == "\x1b":
                while len(keys) < 8:
                    r, _, _ = select.select([self._fd], [], [], 0.04)
                    if not r:
                        break
                    more = os.read(self._fd, 64)
                    if not more:
                        break
                    keys.extend(more.decode("utf-8", "ignore"))
        except Exception:
            pass
        return keys

    def close(self):
        if self.enabled and self._old is not None:
            try:
                self._termios.tcsetattr(self._fd, self._termios.TCSADRAIN, self._old)
            except Exception:
                pass


def build_view(mon: Monitor, order: list[str], interval: float, once: bool,
               console: Console, show_help: bool = False,
               busy: bool = False, since: float = 0.0,
               compact: bool = False) -> Group:
    parts: list = [render.render_header(interval, once, mon.pattern, busy, since)]
    for alias in order:
        snap = mon.states[alias].last
        if snap is None:
            continue
        sp: dict[str, Optional[float]] = {}
        stall: dict[str, Optional[float]] = {}
        if snap.ok:
            for t in snap.tasks:
                if t.best_log:
                    k = f"{snap.alias}:{t.proc.pid}"
                    sp[k] = mon.speed(snap.alias, t.proc.pid, t.best_log.path)
                    stall[k] = mon.stalled(snap.alias, t.proc.pid, t.best_log.path)
        if not compact:
            parts.append(Text(""))
        parts.append(render.host_panel(snap, console.width, sp, stall,
                                       compact=compact))
    return Group(*parts)


def build_footer(show_help: bool, frame) -> Text:
    foot = Text()
    if show_help:
        foot.append("q 退出 · r 刷新 · +/- 间隔 · c 紧凑/详细 · "
                    "↑↓/PgUp/PgDn 滚动 · Home/End 首尾 · h 关闭帮助", style="dim")
    else:
        hint = frame.hints() if frame else ""
        if hint:
            foot.append(f"{hint}  ", style="bold yellow")
        if frame and frame.compact:
            foot.append("[手动紧凑] " if frame.forced is not None else "[自动紧凑] ",
                        style="bold cyan")
        elif frame and frame.forced is False:
            foot.append("[详细] ", style="bold cyan")
        foot.append(f"{frame.position() if frame else ''}  ", style="grey58")
        foot.append(f"h 帮助 · q 退出 · ↑↓ 滚动 · {time.strftime('%H:%M:%S')}",
                    style="grey58")
    return foot


def watch(mon: Monitor, *, interval: float = 5.0, once: bool = False,
          order: Optional[list[str]] = None, console: Optional[Console] = None,
          interactive: bool = True) -> None:
    """持续刷新。

    采集在后台线程里进行（慢主机不会卡住界面），界面按固定节奏重绘并显示
    「上次刷新 / 下次刷新」的倒计时，保证刷新频率可控。

    内容高于终端时自动切成紧凑布局；仍然超高时可用方向键/PgUp/PgDn 翻页，
    底部状态栏始终显示当前位置与上下方剩余行数。
    """
    console = console or Console()
    order = order or list(mon.states)
    interval = max(0.5, interval)

    if once:
        mon.fetch_all(order)
        console.print(build_view(mon, order, interval, True, console))
        return

    keys = KeyReader() if interactive else None
    show_help = False
    state = {"interval": interval, "last": 0.0, "busy": False, "quit": False,
             "stop": threading.Event()}
    lock = threading.Lock()

    def worker() -> None:
        while not state["quit"]:
            with lock:
                wait = state["interval"] - (time.monotonic() - state["last"])
            if state["last"] and wait > 0:
                if state["stop"].wait(min(wait, 0.5)):
                    return
                continue
            with lock:
                state["busy"] = True
            try:
                mon.fetch_all(order)
            finally:
                with lock:
                    state["busy"] = False
                    state["last"] = time.monotonic()

    def content(compact: bool):
        with lock:
            busy = state["busy"]
            since = time.monotonic() - state["last"] if state["last"] else 0.0
        return build_view(mon, order, state["interval"], False, console,
                          busy=busy, since=since, compact=compact)

    frame = Frame(factory=content,
                  header=lambda: render.render_header(
                      state["interval"], False, mon.pattern,
                      state["busy"],
                      time.monotonic() - state["last"] if state["last"] else 0.0),
                  footer=lambda: build_footer(show_help, frame))

    th = threading.Thread(target=worker, name="mdwatch-fetch", daemon=True)
    th.start()
    try:
        with Live(console=console, screen=True, auto_refresh=False,
                  vertical_overflow="visible") as live:
            while not state["quit"]:
                # 每帧重绘时都重算内容（数据变了就重新渲染行）
                live.update(frame, refresh=True)
                if keys:
                    ks = keys.poll(timeout=0.25)
                else:
                    time.sleep(0.25)
                    ks = []
                dirty = False
                plain, escs = split_keys(ks)
                if escs:
                    _apply_esc(frame, escs)
                    dirty = True
                for k in plain:
                    if k in ("q", "Q", "\x03"):
                        state["quit"] = True
                    elif k in ("r", "R"):
                        with lock:
                            state["last"] = 0.0   # 立刻重采
                    elif k in ("+", "="):
                        with lock:
                            state["interval"] = min(3600.0, state["interval"] * 1.5)
                    elif k in ("-", "_"):
                        with lock:
                            state["interval"] = max(0.5, state["interval"] / 1.5)
                    elif k in ("h", "H", "?"):
                        show_help = not show_help
                        dirty = True
                    elif k in ("c", "C"):
                        # 手动在紧凑 / 详细布局之间切换
                        frame.forced = not frame.compact
                        dirty = True
                if dirty:
                    live.update(frame, refresh=True)
    finally:
        state["quit"] = True
        state["stop"].set()
        if keys:
            keys.close()


_ESC_SEQ = {
    "[A": lambda f: f.scroll(-1),      # ↑
    "[B": lambda f: f.scroll(1),       # ↓
    "[5~": lambda f: f.page(-1),       # PgUp
    "[6~": lambda f: f.page(1),        # PgDn
    "[H": lambda f: f.to_top(),        # Home
    "[F": lambda f: f.to_bottom(),     # End
    "[1~": lambda f: f.to_top(),       # Home（VT220 风格）
    "[4~": lambda f: f.to_bottom(),    # End（VT220 风格）
    "OH": lambda f: f.to_top(),
    "OF": lambda f: f.to_bottom(),
}


def split_keys(keys: list[str]) -> tuple[list[str], list[str]]:
    """把一次读取到的按键分成 (普通字符, ESC 序列)。

    方向键等序列是 ESC 开头的多字节串；里面的 'H'/'F' 等字母若被当成普通按键，
    会误触「h 帮助」之类的快捷键 —— 必须先整体剥离。
    """
    seq = "".join(keys)
    plain: list[str] = []
    escs: list[str] = []
    i = 0
    while i < len(seq):
        if seq[i] != "\x1b":
            plain.append(seq[i])
            i += 1
            continue
        for pat in _ESC_SEQ:
            if seq.startswith(pat, i + 1):
                escs.append(pat)
                i += 1 + len(pat)
                break
        else:
            escs.append(seq[i:i + 2])      # 单独的 ESC（或未识别序列）
            i += 2
    return plain, escs


def _apply_esc(frame: Frame, escs: list[str]) -> None:
    for pat in escs:
        action = _ESC_SEQ.get(pat)
        if action:
            action(frame)


def _cpu_pct(line: str) -> Optional[float]:
    m = re.search(r"([\d.]+)\s*id", line or "")
    if not m:
        return None
    try:
        return max(0.0, min(100.0, 100.0 - float(m.group(1))))
    except ValueError:
        return None


def _mem_pct(line: str) -> Optional[float]:
    m3 = re.search(r"([\d.]+)[+ ]*used\b", line or "")
    m4 = re.search(r"([\d.]+)[+ ]*total\b", line or "")
    if not (m3 and m4):
        return None
    try:
        u, tot = float(m3.group(1)), float(m4.group(1))
    except ValueError:
        return None
    return round(u / tot * 100, 1) if tot > 0 else None


def snapshot_json(mon: Monitor, order: list[str]) -> dict:
    out: dict = {}
    for alias in order:
        snap = mon.states[alias].last
        if snap is None:
            continue
        tasks = []
        for t in snap.tasks:
            pr = t.progress
            tasks.append({
                "pid": t.proc.pid,
                "cmd": t.proc.args,
                "state": t.proc.state_label,
                "cpu_pct": t.proc.cpu,
                "mem_pct": t.proc.mem,
                "etime": t.proc.etime,
                "cwd": t.proc.cwd,
                "gpus": t.proc.gpus,
                "dirlist": t.proc.dirlist,
                "log": t.best_log.path if t.best_log else None,
                "progress": None if not pr else {
                    "kind": pr.kind,
                    "step": pr.step,
                    "time_ps": pr.time_ps,
                    "total_ps": pr.total_ps,
                    "percent": pr.percent,
                    "remaining_ps": pr.remaining_ps,
                    "ns_per_day": pr.ns_per_day,
                    "eta_s": (pr.remaining_ps / (pr.ns_per_day * 1000.0 / 86400.0)
                              if pr.ns_per_day and pr.remaining_ps else None),
                    "stalled_s": mon.stalled(snap.alias, t.proc.pid,
                                             t.best_log.path) if t.best_log else None,
                    "note": pr.note,
                },
            })
        out[alias] = {
            "dest": snap.dest,
            "ok": snap.ok,
            "error": snap.error,
            "hostname": snap.hostname,
            "ncores": snap.ncores,
            "load": snap.load,
            "guest": {
                "hostname": snap.hostname,
                "cpu_used_pct": _cpu_pct(snap.cpu_line),
                "mem_used_pct": _mem_pct(snap.mem_line),
                "gpu_count": snap.gpu_count,
            },
            "gpus": [g.__dict__ for g in snap.gpus],
            "latency_ms": round(snap.latency * 1000, 1),
            "tasks": tasks,
        }
    return out