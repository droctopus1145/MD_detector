"""rich 渲染层：把快照画成终端面板。"""

from __future__ import annotations

import re
import time
from typing import Optional

from rich.console import Group
from rich.panel import Panel
from rich.text import Text

from .models import HostSnapshot, TaskView


STATE_COLORS = {"R": "bright_green", "D": "yellow", "S": "cyan",
                "T": "magenta", "Z": "red", "I": "grey58"}


def _bar(pct: Optional[float], width: int = 20) -> Text:
    if pct is None:
        return Text("─" * width, style="grey37")
    pct = max(0.0, min(100.0, pct))
    filled = int(round(pct / 100.0 * width))
    style = "green" if pct >= 99.999 else ("cyan" if pct < 50 else "yellow")
    t = Text()
    t.append("█" * filled, style=style)
    t.append("░" * (width - filled), style="grey37")
    return t


def _num(s: str) -> Optional[float]:
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def fmt_size(n: int) -> str:
    if not n:
        return "?"
    for unit in ("B", "K", "M", "G", "T"):
        if n < 1024 or unit == "T":
            return f"{n:.0f}{unit}" if unit == "B" else f"{n:.1f}{unit}"
        n /= 1024.0
    return str(n)


def _nsday(value: float) -> str:
    """ns/day 的量级差异很大（0.7 ~ 900），按大小选择小数位。"""
    if value >= 100:
        return f"{value:.0f}"
    if value >= 10:
        return f"{value:.1f}"
    return f"{value:.2f}"


def fmt_wall(seconds: float) -> str:
    if seconds is None or seconds < 0 or seconds != seconds:
        return "-"
    seconds = int(seconds)
    d, rem = divmod(seconds, 86400)
    hh, rem = divmod(rem, 3600)
    mm, ss = divmod(rem, 60)
    if d:
        return f"{d}天{hh:02d}:{mm:02d}:{ss:02d}"
    return f"{hh:02d}:{mm:02d}:{ss:02d}"


def _gpu_cell(h: HostSnapshot, idx: str) -> str:
    for g in h.gpus:
        if g.index == idx:
            used = _num(g.mem_used)
            total = _num(g.mem_total)
            mem = (f"{used / 1024:.0f}/{total / 1024:.0f}G"
                   if used is not None and total else "")
            util = g.util if g.util and g.util != "[N/A]" else "?"
            name = g.name or ""
            return f"GPU{idx} {util}%" + (f" {mem}" if mem else "") + (f" {name}" if name else "")
    return f"GPU{idx}"


def _one_line(t: Text) -> Text:
    """单行截断（超出用 … ），紧凑模式下避免一行被折成三行。"""
    t.no_wrap = True
    t.overflow = "ellipsis"
    return t


def task_block(h: HostSnapshot, t: TaskView, idx: int,
               speed: Optional[float],
               stalled: Optional[float] = None,
               compact: bool = False):
    """单个任务面板；compact=True 时返回不带边框的扁平块（省 2~4 行）。"""
    rows = _task_rows(h, t, idx, speed, stalled, compact)
    if compact:
        return Group(*rows)
    return Panel(Group(*rows), border_style="blue", padding=(0, 1), expand=True)


def _task_rows(h: HostSnapshot, t: TaskView, idx: int,
               speed: Optional[float],
               stalled: Optional[float],
               compact: bool) -> list:
    p, pr = t.proc, t.progress
    rows: list = []

    # -- 标题行 --
    head = Text()
    head.append(f"#{idx} ", style="bold magenta")
    head.append(f"PID {p.display_pid}", style="bold")
    if p.container:
        head.append(f" 容器 ", style="dim")
        head.append(p.container, style="cyan")
    head.append(f" {p.state_label} ", style=STATE_COLORS.get(p.state_label, "white"))
    head.append(p.args, style="grey70")
    rows.append(_one_line(head) if compact else head)

    # -- 资源行 --
    res = Text()
    if p.gpus:
        for i, gi in enumerate(p.gpus):
            res.append(_gpu_cell(h, gi), style="bold green")
            if i + 1 < len(p.gpus):
                res.append(" + ", style="dim")
    else:
        res.append("CPU-only", style="grey58")
    res.append("   CPU ", style="dim")
    res.append(f"{p.cpu:.0f}%", style="bold cyan")
    if h.ncores:
        res.append(f"/{h.ncores}核", style="dim")
    res.append("   内存 ", style="dim")
    res.append(f"{p.mem:.1f}%", style="cyan")
    res.append("   已运行 ", style="dim")
    res.append(p.etime, style="white")
    rows.append(res)

    # -- 目录 --
    if p.cwd:
        row = Text()
        row.append("目录 ", style="dim")
        row.append(p.cwd, style="bright_blue")
        rows.append(_one_line(row) if compact else row)

    # -- 进度 --
    if pr and pr.ok:
        line = Text()
        line.append("模拟 ", style="dim")
        line.append_text(_bar(pr.percent, 20))
        line.append(" ")
        line.append(f"{pr.percent_text():>7}",
                    style="bold green" if (pr.percent or 0) >= 99.999 else "bold yellow")
        line.append("   ", style="dim")
        line.append(pr.time_human(), style="bold white")
        line.append(" / ", style="dim")
        line.append(pr.total_human(), style="white")
        rows.append(line if not compact else _one_line(line))

        sub = Text()
        sub.append("剩余 ", style="dim")
        sub.append(pr.remaining_human(), style="white")
        # 优先用日志 checkpoint 推出的速度（时间跨度长、更准）；
        # 没有 checkpoint 行时才用两轮采样实测的速度。
        rate_ps = None
        if pr.ns_per_day:
            rate_ps = pr.ns_per_day * 1000.0 / 86400.0
            sub.append(f"  ≈{_nsday(pr.ns_per_day)} ns/day", style="grey58")
        elif speed:
            rate_ps = speed
            sub.append(f"  ≈{_nsday(speed * 86400 / 1000)} ns/day", style="grey58")
        if rate_ps and pr.remaining_ps:
            sub.append("  预计还需 ", style="dim")
            sub.append(fmt_wall(pr.remaining_ps / rate_ps), style="magenta")
        if pr.step is not None:
            sub.append(f"  step {pr.step:,}", style="grey58")
        if stalled:
            sub.append(f"  日志 {fmt_wall(stalled)} 未更新", style="yellow")
        rows.append(_one_line(sub) if compact else sub)
    elif pr:
        n = Text()
        n.append("进度 ", style="dim")
        n.append(pr.note or "无法从日志读取进度", style="yellow")
        rows.append(n)
    else:
        n = Text()
        n.append("进度 ", style="dim")
        n.append("未找到日志（可用 --pattern/--depth 调整）", style="yellow")
        rows.append(n)

    # -- 日志 --
    if t.best_log:
        lg = Text()
        lg.append("日志 ", style="dim")
        lg.append(t.best_log.label(), style="bright_white")
        lg.append(f"  ({t.best_log.lines} 行, {fmt_size(t.best_log.size)})", style="grey58")
        rows.append(_one_line(lg) if compact else lg)
        if t.logs[1:] and not compact:
            more = Text()
            more.append("其它 ", style="dim")
            more.append("  ".join(x.label().rsplit("/", 1)[-1] for x in t.logs[1:5]),
                        style="grey58")
            rows.append(more)

    if p.dirlist and not compact:
        dl = Text()
        dl.append("工作目录 ", style="dim")
        shown = p.dirlist[:7]
        dl.append("  ".join(shown), style="white")
        if len(p.dirlist) > len(shown):
            dl.append(f"  …+{len(p.dirlist) - len(shown)}", style="grey58")
        rows.append(dl)

    return rows


def _top_summary(h: HostSnapshot) -> Optional[Text]:
    """解析 top 的 %Cpu(s) 行，展示整机 CPU 使用率。"""
    line = h.cpu_line or ""
    if not line:
        return None
    m = re.search(r"([\d.]+)\s*id", line)
    if not m:
        return None
    try:
        idle = float(m.group(1))
    except ValueError:
        return None
    used = max(0.0, min(100.0, 100.0 - idle))
    t = Text()
    t.append("主机 CPU ", style="dim")
    t.append_text(_bar(used, 14))
    t.append(f" {used:.0f}%", style="bold cyan")
    m2 = re.search(r"([\d.]+)\s*st", line)
    if m2 and float(m2.group(1)) > 0:
        t.append(f"  st {m2.group(1)}%", style="yellow")
    # top 的 Mem 行字段可能被截断成 "26377068+total" 这种形式，故分隔符放宽
    m3 = re.search(r"([\d.]+)[+ ]*used\b", h.mem_line or "")
    m4 = re.search(r"([\d.]+)[+ ]*total\b", h.mem_line or "")
    if m3 and m4:
        try:
            u, tot = float(m3.group(1)), float(m4.group(1))
            if tot > 0:
                t.append(f"   内存 {u / tot * 100:.0f}%", style="cyan")
        except ValueError:
            pass
    return t


def host_panel(h: HostSnapshot, width: int,
               speeds: dict[str, Optional[float]],
               stalls: Optional[dict[str, Optional[float]]] = None,
               compact: bool = False):
    if not h.ok:
        body = Text()
        body.append("✗ 连接失败  ", style="bold red")
        body.append(h.error, style="red")
        if h.note:
            body.append(f"\n{h.note}", style="yellow")
        body.append(f"\n最后尝试 {time.strftime('%H:%M:%S', time.localtime(h.updated))}",
                    style="grey58")
        if compact:
            return _one_line(body)
        return Panel(body, title=f"{h.alias}  {h.dest}", border_style="red",
                     padding=(0, 1), expand=True)

    # -- 头部：主机摘要 --
    top = Text()
    if compact:
        top.append(f"{h.alias}  ", style="bold cyan")
    top.append(h.hostname or h.alias, style="bold white")
    if h.ncores:
        top.append(f"  {h.ncores}核", style="cyan")
    if h.load:
        top.append(f"  load {h.load}", style="grey58")
    if h.gpu_count and h.gpu_count not in ("0", ""):
        names = {g.name for g in h.gpus if g.name}
        top.append(f"  {h.gpu_count}×{('/'.join(sorted(names)) or 'GPU')}", style="green")
    top.append(f"  {h.latency * 1000:.0f}ms", style="grey58")
    top.append(f"  {time.strftime('%H:%M:%S', time.localtime(h.updated))}", style="grey58")
    if h.note:
        top.append(f"  {h.note}", style="yellow")

    parts: list = [_one_line(top) if compact else top]
    if h.gpus:
        cells = []
        for g in h.gpus:
            used = _num(g.mem_used)
            util = g.util if g.util and g.util != "[N/A]" else "?"
            cells.append(f"#{g.index} {util}%"
                         + (f" {used / 1024:.0f}G" if used is not None else ""))
        for i in range(0, len(cells), 8):
            gu = Text()
            if i == 0:
                gu.append("GPU ", style="dim")
            else:
                gu.append("    ", style="dim")
            gu.append("  ".join(cells[i:i + 8]), style="green")
            parts.append(_one_line(gu) if compact else gu)
    cpu_sum = _top_summary(h)
    if cpu_sum is not None:
        parts.append(_one_line(cpu_sum) if compact else cpu_sum)

    md_tasks = [t for t in h.tasks if t.logs or t.proc.is_md]
    if not md_tasks:
        idle = Text()
        idle.append("没有检测到 MD 任务", style="yellow")
        n_c = len({p.container_id for p in h.procs if p.container_id})
        extra = f"，{n_c} 个容器" if n_c else ""
        idle.append(f"（当前用户共 {len(h.procs)} 个进程{extra}）", style="grey58")
        parts.append(_one_line(idle) if compact else idle)
    else:
        # 有进度的排前面
        md_tasks.sort(key=lambda t: (0 if (t.progress and t.progress.ok) else 1,
                                     t.proc.pid))
        for i, t in enumerate(md_tasks, 1):
            if not compact:
                parts.append(Text(""))
            k = f"{h.alias}:{t.proc.pid}"
            parts.append(task_block(h, t, i, speeds.get(k),
                                    (stalls or {}).get(k), compact=compact))

    if compact:
        return Group(*parts)
    return Panel(Group(*parts), title=f"{h.alias}  {h.dest}", title_align="left",
                 border_style="green" if md_tasks else "grey50", padding=(0, 1),
                 expand=True)


def render_header(interval: float, once: bool, pattern: str,
                  busy: bool = False, since: float = 0.0) -> Text:
    t = Text()
    t.append("mdwatch", style="bold cyan")
    t.append("  间隔 ", style="dim")
    t.append(f"{interval:.1f}s" if not once else "单次", style="bold white")
    t.append("  关键字 ", style="dim")
    t.append(pattern, style="white")
    if not once:
        t.append("  ", style="dim")
        if busy:
            t.append("采集中…", style="yellow")
        else:
            left = max(0.0, interval - since)
            t.append(f"{left:.1f}s 后刷新", style="grey58")
            if since:
                t.append(f"（上次 {since:.0f}s 前）", style="grey58")
    t.append(f"  {time.strftime('%H:%M:%S')}", style="grey58")
    return t