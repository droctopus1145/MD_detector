"""GROMACS / AMBER 日志进度解析与日志发现。"""

from __future__ import annotations

import calendar
import math
import os
import re
from dataclasses import dataclass, field
from typing import Optional

SOH = "\x01"  # 远端把多行内容用 \x01 拼接

# ---------------------------------------------------------------------------
# 正则
# ---------------------------------------------------------------------------

# GROMACS 的 "Step  Time" 表头，前面常带 '@@@'、'^^^' 等装饰。
# 注意：本机 Python 3.14 的 re 对 "^N{A,B}" 这类「固定文本+区间量词」在 MULTILINE 下
# 存在异常行为，故统一使用 {0,n} 形式的任意字符匹配，避免依赖该行为。
_GMX_STEP_HDR = re.compile(r"^[\x20.@^*+~\-#=]*Step\s+Time\s*$", re.M)
# 表头之后的数字行可能带 @@@/^^^ 装饰，因此不要求以空白开头，只按 "两列数字" 取最后一组
_GMX_STEP_VAL = re.compile(r"^[\x20@^~#*+.-]*(\d+)[ \t]+(\d+(?:\.\d+)?)[ \t]*$", re.M)

_GMX_NSTEPS = re.compile(r"^[ \t]*nsteps[ \t]*=[ \t]*(\d+)", re.M)
_GMX_DT = re.compile(r"^[ \t]*dt[ \t]*=[ \t]*([0-9.eE+-]+)[ \t]*$", re.M)
_GMX_TINIT = re.compile(r"^[ \t]*tinit[ \t]*=[ \t]*([0-9.eE+-]+)", re.M)
_GMX_DONE = re.compile(r"Finished mdrun on rank", re.I)

# GROMACS 的 checkpoint 行带绝对时间戳，可以直接从日志推速度，不用等两轮采样：
#   Writing checkpoint, step 2253900 at Mon Dec 14 08:20:12 2026
_GMX_CHK = re.compile(r"Writing checkpoint, step\s+(\d+)\s+at\s+(\w{3}\s+\w{3}\s+\d+\s+"
                      r"\d{2}:\d{2}:\d{2}\s+\d{4})")

# AMBER: " NSTEP =    50000   TIME(PS) =   100.000  TEMP(K) = ..."
_AMB_NSTEP = re.compile(r"NSTEP\s*=\s*(\d+)\s+TIME\(PS\)\s*=\s*([0-9.]+)")
_AMB_NSTLIM = re.compile(r"NSTLIM\s*=\s*(\d+)")
_AMB_DT = re.compile(r"\bDT\s*=\s*([0-9.]+)")
_AMB_DONE = re.compile(r"Total wall time:", re.I)

_NAMD_STEP = re.compile(r"^TIMESTEP:\s*(\d+)", re.M)
_NAMD_TS = re.compile(r"^TIMESTEP\s*=\s*([0-9.]+)", re.M)

_LMP_STEP = re.compile(r"^[ \t]*Step[ \t]+Time.*\n[ \t]*(\d+)", re.M)


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------

@dataclass
class Progress:
    kind: str = "unknown"
    step: Optional[int] = None
    time_ps: Optional[float] = None
    total_ps: Optional[float] = None
    percent: Optional[float] = None
    remaining_ps: Optional[float] = None
    ns_per_day: Optional[float] = None
    note: str = ""
    extra: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.time_ps is not None

    def time_human(self) -> str:
        return fmt_duration(self.time_ps)

    def total_human(self) -> str:
        return fmt_duration(self.total_ps)

    def remaining_human(self) -> str:
        return fmt_duration(self.remaining_ps)

    def percent_text(self) -> str:
        return f"{self.percent:.2f}%" if self.percent is not None else "-"


def fmt_duration(ps: Optional[float]) -> str:
    if ps is None or math.isnan(ps) or math.isinf(ps):
        return "-"
    if abs(ps) < 1.0:
        return f"{ps * 1000:.1f} fs"
    if abs(ps) < 1000.0:
        return f"{ps:.2f} ps"
    ns = ps / 1000.0
    if abs(ns) < 1000.0:
        return f"{ns:,.3f} ns"
    us = ns / 1000.0
    return f"{us:,.4f} µs"


# ---------------------------------------------------------------------------
# 各引擎
# ---------------------------------------------------------------------------

def _flatten(text: str) -> str:
    return text.replace(SOH, "\n").replace("\r", "")


def _parse_gromacs(text: str) -> Progress:
    p = Progress(kind="gromacs")
    flat = _flatten(text)

    m = _GMX_STEP_HDR.search(flat)
    pairs = _GMX_STEP_VAL.findall(flat)
    # 续跑（restart）日志常常没有 "Step Time" 表头，最后一行仍是 "step time" 两列数字，
    # 因此不再强制要求表头；表头存在时用同样规则取最后一组即可。
    if pairs:
        step_s, time_s = pairs[-1]
        p.step, p.time_ps = int(step_s), float(time_s)

    dt = _GMX_DT.search(flat)
    dt_v = float(dt.group(1)) if dt else None
    tinit = _GMX_TINIT.search(flat)
    tinit_v = float(tinit.group(1)) if tinit else 0.0
    nsteps = _GMX_NSTEPS.search(flat)
    nsteps_v = int(nsteps.group(1)) if nsteps else None

    if nsteps_v and dt_v:
        p.total_ps = nsteps_v * dt_v
        if p.time_ps is not None and tinit_v:
            p.time_ps = max(0.0, p.time_ps - tinit_v)
        elif p.time_ps is None and p.step is not None:
            p.time_ps = p.step * dt_v
    elif p.step is not None and dt_v:
        if p.time_ps is None:
            p.time_ps = max(0.0, p.step * dt_v - tinit_v)
        p.note = "日志中缺少 nsteps，无法计算百分比"

    m_perf = re.search(r"^\s*Performance:\s*([0-9.]+)\s+([0-9.]+)\s*$", flat, re.M)
    if m_perf:
        try:
            p.ns_per_day = float(m_perf.group(1))
        except ValueError:
            pass

    # checkpoint 行的绝对时间戳 → 直接算 ns/day（不必等两轮采样）
    if p.step is not None:
        rate = _gmx_rate_from_checkpoints(flat, dt_v or 0.0)
        if rate is not None:
            p.extra["ns_per_day_log"] = rate
            if p.ns_per_day is None:
                p.ns_per_day = rate

    if _GMX_DONE.search(flat):
        p.kind = "gromacs(done)"
    _finalize(p)
    return p


def _gmx_rate_from_checkpoints(text: str, dt_ps: float,
                               min_gap: float = 20.0) -> Optional[float]:
    """用日志里相邻两条 checkpoint 行的时间戳算速度，返回 ns/day。

    GROMACS 的 checkpoint 间隔与写日志间隔都比一步长得多，用它们自己的
    「步数差 / 时间差」折算最准确；时间差过小的样本（时钟同秒）直接丢弃。
    """
    if dt_ps <= 0:
        return None
    rows: list[tuple[int, float]] = []
    for m in _GMX_CHK.finditer(text):
        try:
            ts = _chk_time(m.group(2))
        except (OverflowError, ValueError):
            continue
        rows.append((int(m.group(1)), ts))
    if len(rows) < 2:
        return None
    best: Optional[float] = None
    for (s0, t0), (s1, t1) in zip(rows, rows[1:]):
        if s1 <= s0 or t1 - t0 < min_gap:
            continue
        ps_per_s = (s1 - s0) * dt_ps / (t1 - t0)
        best = ps_per_s * 86400.0 / 1000.0
    return best


_CHK_MONTHS = {"Jan": 1, "Feb": 2, "Mar": 3, "Apr": 4, "May": 5, "Jun": 6,
               "Jul": 7, "Aug": 8, "Sep": 9, "Oct": 10, "Nov": 11, "Dec": 12}


def _chk_time(s: str) -> float:
    """解析 `Mon Dec 14 08:20:12 2026`（星期名忽略）。"""
    parts = s.split()
    if len(parts) < 5:
        raise ValueError(s)
    mon = _CHK_MONTHS.get(parts[1][:3].title())
    if mon is None:
        raise ValueError(s)
    hh, mm, ss = (int(x) for x in parts[3].split(":"))
    return float(calendar.timegm((int(parts[4]), mon, int(parts[2]), hh, mm, ss, 0, 0, 0)))


def _parse_amber(text: str) -> Progress:
    p = Progress(kind="amber")
    flat = _flatten(text)
    ms = _AMB_NSTEP.findall(flat)
    if ms:
        p.step, p.time_ps = int(ms[-1][0]), float(ms[-1][1])
    nstlim = _AMB_NSTLIM.search(flat)
    dt = _AMB_DT.search(flat)
    if nstlim and dt:
        p.total_ps = int(nstlim.group(1)) * float(dt.group(1))
        if p.time_ps is None and p.step is not None:
            p.time_ps = p.step * float(dt.group(1))
    elif p.time_ps is not None and p.step is not None:
        p.note = "未找到 NSTLIM/DT"
    if _AMB_DONE.search(flat):
        p.kind = "amber(done)"
    _finalize(p)
    return p


def _parse_namd(text: str) -> Progress:
    p = Progress(kind="namd")
    flat = _flatten(text)
    steps = _NAMD_STEP.findall(flat)
    ts = _NAMD_TS.search(flat)
    if steps:
        p.step = int(steps[-1])
        if ts:
            p.time_ps = p.step * float(ts.group(1))
    _finalize(p)
    return p


def _parse_lammps(text: str) -> Progress:
    p = Progress(kind="lammps")
    flat = _flatten(text)
    m = _LMP_STEP.search(flat)
    if m:
        p.step = int(m.group(1))
    _finalize(p)
    return p


def _finalize(p: Progress) -> None:
    if p.time_ps is not None and p.total_ps and p.total_ps > 0:
        p.percent = max(0.0, min(100.0, p.time_ps / p.total_ps * 100.0))
        p.remaining_ps = max(0.0, p.total_ps - p.time_ps)


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def parse_log(sample: str, *, filename: str = "") -> Progress:
    if not sample or not sample.strip():
        return Progress(note="日志为空")
    low = _flatten(sample).lower()
    order = []
    if "gromacs" in low or "mdrun" in low or _GMX_STEP_HDR.search(_flatten(sample)):
        order.append(_parse_gromacs)
    if "amber" in low or _AMB_NSTEP.search(_flatten(sample)) or "pmemd" in low:
        order.append(_parse_amber)
    if "namd" in low:
        order.append(_parse_namd)
    if "lammps" in low:
        order.append(_parse_lammps)
    order += [_parse_gromacs, _parse_amber]
    seen = set()
    for fn in order:
        if id(fn) in seen:
            continue
        seen.add(id(fn))
        p = fn(sample)
        if p.ok:
            return p
    return Progress(note="未识别出模拟进度")


# ---------------------------------------------------------------------------
# 日志挑选
# ---------------------------------------------------------------------------

def score_filename(path: str, pattern: str = "md|step7|production") -> int:
    """文件名命中关键字的得分，越高越像 MD 主日志。"""
    base = os.path.basename(path).lower()
    score = 0
    for kw in (pattern or "").lower().split("|"):
        kw = kw.strip()
        if kw and kw in base:
            score += 3
    if re.search(r"(^|[._-])md([._-]|$)", base):
        score += 2
    if base.endswith(".log"):
        score += 1
    if any(s in base for s in ("getcontact", "leap", "tleap", "parmed", "cluster",
                                "runner", "analysis", "plumed_rerun", "get_dyn")):
        score -= 4
    return score


def rank_log_paths(paths: list[str], pattern: str = "md|step7|production") -> list[str]:
    return sorted(dict.fromkeys(paths), key=lambda p: (-score_filename(p, pattern), p))
