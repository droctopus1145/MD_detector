"""窗口滚动 / 自动降级 / 按键解析的单元测试（不连远端）。"""

import io

from rich.console import Console, Group
from rich.text import Text

from mdwatch.watch import _ESC_SEQ, _apply_esc, split_keys
from mdwatch.window import Frame


def _frame(short: int = 10, long: int = 40) -> Frame:
    def factory(compact: bool):
        n = short if compact else long
        return Group(*[Text(f"L{i}") for i in range(n)])
    return Frame(factory=factory, header=lambda: Text("TITLE"),
                 footer=lambda: Text("FOOT"))


def _render(frame: Frame, height: int, width: int = 40) -> list[str]:
    buf = io.StringIO()
    Console(file=buf, width=width, height=height, color_system=None).print(frame)
    return buf.getvalue().splitlines()


def test_frame_fills_exact_screen_height():
    frame = _frame()
    for h in (10, 24, 40):
        lines = _render(frame, h)
        assert len(lines) == h, (h, len(lines))


def test_frame_auto_compacts_when_content_too_tall():
    frame = _frame(short=10, long=40)
    _render(frame, 24)          # 内容 40 行 > 22 可用行 → 自动紧凑
    assert frame.compact is True
    assert frame.auto is True
    assert frame.total == 10


def test_frame_no_compact_when_fits():
    frame = _frame(short=5, long=8)
    _render(frame, 24)
    assert frame.compact is False
    assert frame.total == 8


def test_forced_layout_overrides_auto():
    frame = _frame(short=10, long=40)
    _render(frame, 24)
    assert frame.compact is True
    frame.forced = False
    _render(frame, 24)
    assert frame.compact is False and frame.total == 40
    assert frame.auto is False


def test_scroll_clamps_and_reports_position():
    frame = _frame(short=10, long=40)
    _render(frame, 10)          # 可用 8 行，紧凑后 10 行 → 可滚动 2 行
    assert frame.compact is True
    frame.scroll(100)
    assert frame.offset == frame.max_offset == 2
    assert frame.position() == "3-10/10"
    assert frame.hints() == "↑2行"
    frame.to_top()
    assert frame.offset == 0
    assert frame.hints() == "↓2行"
    frame.page(1)
    assert frame.offset == frame.max_offset


def test_scroll_never_negative():
    frame = _frame()
    _render(frame, 10)
    frame.scroll(-50)
    assert frame.offset == 0
    assert frame.at_top


def test_position_when_content_fits():
    frame = _frame(short=5, long=8)
    _render(frame, 24)
    assert frame.position() == "1-8/8"
    assert frame.hints() == ""


def test_esc_sequences_are_split_from_plain_keys():
    plain, escs = split_keys(["\x1b", "[", "H"])
    assert plain == [] and escs == ["[H"]
    # 关键回归：Home 序列里的 H 不能被当成「h 帮助」
    plain, escs = split_keys(["\x1b", "[", "F"])
    assert "F" not in plain and plain == []
    plain, escs = split_keys(["h"])
    assert plain == ["h"] and escs == []


def test_apply_esc_moves_offset():
    class F:
        def __init__(self):
            self.off, self.top, self.bot = 0, False, False
        def scroll(self, d):
            self.off += d
        def page(self, d):
            self.off += d * 10
        def to_top(self):
            self.top = True
        def to_bottom(self):
            self.bot = True

    f = F()
    _apply_esc(f, ["[6~", "[B"])
    assert f.off == 11
    f = F()
    _apply_esc(f, ["[H"])
    assert f.top
    f = F()
    _apply_esc(f, ["[F"])
    assert f.bot
    # 未识别序列不应崩溃
    _apply_esc(F(), ["[Z", "?"])


def test_all_bindings_are_known_sequences():
    assert set(_ESC_SEQ) >= {"[A", "[B", "[5~", "[6~", "[H", "[F"}