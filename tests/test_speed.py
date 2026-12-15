"""速度 / ETA / 停滞判定的单元测试（不连远端）。"""

import time

from mdwatch.monitor import Monitor


def _mon() -> Monitor:
    m = Monitor.__new__(Monitor)          # 绕过 __init__，直接喂历史数据
    m.rates = {}
    m.states = {}
    return m


def test_speed_uses_changed_samples_only():
    m = _mon()
    key = ("h", "1", "/x/md.log")
    now = time.time()
    # 日志一跳一跳写：同一数值被采样 5 次，然后前进 0.5 ps
    buf = []
    for i in range(5):
        buf.append((now - 300 + i * 10, 100.0))
    for i in range(5):
        buf.append((now - 250 + i * 10, 100.5))
    for i in range(5):
        buf.append((now - 200 + i * 10, 101.0))
    m.rates[key] = buf
    # 每跳 0.5 ps，用时约 50s（后两跳各间隔 50s）
    v = m.speed(*key)
    assert v is not None
    assert 0.008 < v < 0.012, v
    # 0.01 ps/s ≈ 0.864 ns/day
    assert 0.8 < v * 86400 / 1000 < 0.9


def test_speed_ignores_first_stale_mark():
    """第一个数值可能是开始监控前就写好的，不能拿它当基准。"""
    m = _mon()
    key = ("h", "1", "/x/md.log")
    now = time.time()
    buf = [(now - 2000, 100.0)]          # 远古样本（时间戳不可信）
    buf += [(now - 120 + i * 5, 100.5) for i in range(4)]
    buf += [(now - 60 + i * 5, 101.0) for i in range(4)]
    buf += [(now + i * 5, 101.5) for i in range(4)]
    m.rates[key] = buf
    v = m.speed(*key)
    assert v is not None
    # 真实速率 0.5 ps / 60 s；若把远古样本算进来会得到好几倍的错值
    assert 0.007 < v < 0.010, v


def test_speed_none_when_flat():
    m = _mon()
    key = ("h", "1", "/x/md.log")
    now = time.time()
    m.rates[key] = [(now - 100 + i, 100.0) for i in range(100)]
    assert m.speed(*key) is None


def test_speed_none_when_too_few_marks():
    m = _mon()
    key = ("h", "1", "/x/md.log")
    m.rates[key] = [(time.time(), 10.0)]
    assert m.speed(*key) is None


def test_stalled_scales_with_log_cadence():
    m = _mon()
    key = ("h", "1", "/x/md.log")
    now = time.time()
    # 每 100s 前进一次；最后一行是 150s 前写入的 → 未超过 250s 阈值，不算停滞
    m.rates[key] = [(now - 350, 1.0), (now - 250, 1.5), (now - 150, 2.0)]
    assert m.stalled(*key) is None
    # 同节奏，但最后一行已是 400s 前 → 停滞
    m.rates[key] = [(now - 600, 1.0), (now - 500, 1.5), (now - 400, 2.0)]
    age = m.stalled(*key)
    assert age is not None and age > 250


def test_stalled_floor_protects_fresh_start():
    m = _mon()
    key = ("h", "1", "/x/md.log")
    # 只有一条样本（刚启动）：不应立刻报停滞
    m.rates[key] = [(time.time() - 30, 0.0)]
    assert m.stalled(*key) is None