"""按终端高度开「窗口」，让超长内容可以翻页看完。

`rich` 的 `Live(screen=True)` 是全屏重绘：内容一旦超过终端高度就被裁掉，而终端
自己不会产生 scrollback —— 任务（主机）一多，就只剩「缩小字体/放大窗口」这条路。

这里做两件事：

1. **自动降级**：先用常规布局渲染，若超过一屏，自动换成紧凑布局（单行截断、无
   边框、不显示次要信息），尽量一屏看完。可用 `c` 键手动在两种布局间切换。
2. **滚动**：仍超过一屏时，用 ↑↓ / PgUp PgDn / Home End 移动视口；底部状态栏显示
   「第 x-y / n 行」以及上下方还剩多少行，所以永远不会「看不见还有内容」。
"""

from __future__ import annotations

from typing import Callable, Optional

from rich.console import Console, ConsoleOptions, RenderResult
from rich.segment import Segment
from rich.text import Text


class Frame:
    """固定「标题 + 视口 + 状态栏」的三段式全屏渲染器，带滚动与自动降级。"""

    def __init__(self, factory: Callable[[bool], object],
                 header: Callable[[], Text], footer: Callable[[], Text]):
        self.factory = factory
        self.header = header
        self.footer = footer
        self.offset = 0
        self.compact = False        # 当前是否使用紧凑布局
        self.forced: Optional[bool] = None   # 用户用 c 键强制指定布局
        self.auto = False           # 本次是否因超高自动降级
        self.total = 0
        self.view_rows = 1

    # -- 渲染 ---------------------------------------------------------------
    def __rich_console__(self, console: Console,
                         options: ConsoleOptions) -> RenderResult:
        height = options.height or console.height or 24
        avail = max(1, height - 2)          # 1 行标题 + 1 行状态栏
        opt = options.update(height=None)

        # 每次都重新渲染：数据每帧都在变，缓存反而会显示旧内容
        full = console.render_lines(self.factory(False), opt, pad=False)
        if self.forced is not None:
            self.compact = self.forced
        else:
            self.compact = len(full) > avail
        self.auto = self.compact and self.forced is None
        lines = full if not self.compact else console.render_lines(
            self.factory(True), opt, pad=False)

        self.total = len(lines)
        self.view_rows = avail
        self.offset = max(0, min(self.offset, self.max_offset))
        shown = lines[self.offset:self.offset + avail]

        yield from _first_line(console, options, self.header())
        yield Segment.line()
        for line in shown:
            yield from line
            yield Segment.line()
        # 内容不足一屏时补空行，保证状态栏始终在同一位置
        for _ in range(avail - len(shown)):
            yield Segment.line()
        yield from _first_line(console, options, self.footer())

    # -- 滚动 ---------------------------------------------------------------
    @property
    def max_offset(self) -> int:
        return max(0, self.total - self.view_rows)

    @property
    def at_top(self) -> bool:
        return self.offset <= 0

    def scroll(self, delta: int) -> None:
        self.offset = max(0, min(self.max_offset, self.offset + delta))

    def to_top(self) -> None:
        self.offset = 0

    def to_bottom(self) -> None:
        self.offset = self.max_offset

    def page(self, direction: int) -> None:
        self.scroll(direction * max(1, self.view_rows - 2))

    # -- 状态栏文本 ---------------------------------------------------------
    def hints(self) -> str:
        above = self.offset
        below = max(0, self.total - self.offset - self.view_rows)
        out = []
        if above:
            out.append(f"↑{above}行")
        if below:
            out.append(f"↓{below}行")
        return " ".join(out)

    def position(self) -> str:
        first = min(self.offset, self.max_offset) + 1
        last = min(first + self.view_rows - 1, self.total)
        return f"{first}-{last}/{self.total}"


def _first_line(console: Console, options: ConsoleOptions,
                renderable: Text) -> list:
    """把一行文本渲染成恰好一行 segment（防止标题/状态栏折行破坏布局）。"""
    renderable = renderable.copy()
    renderable.no_wrap = True
    renderable.overflow = "ellipsis"
    lines = console.render_lines(renderable, options.update(height=None), pad=False)
    return lines[0] if lines else []