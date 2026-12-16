"""内联表单部件：全屏面板共用的文本编辑、翻页滚动与宽度渲染。

两个面板（`agents_view` 与 `settings_view`）各自管页面与数据，只在这里共用：
- `LineEdit`：单行文本编辑状态（光标移动、插入、粘贴、删除、清空与错误提示）；
- `fit_fragments` / `input_fragments`：精确列宽裁剪补齐与带反色光标的输入框渲染；
- `page_start` / `ScrollBar`：列表居中翻页起点与滚动条字符。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, List, Optional

from .ui import display_width, ellipsize

Fragments = List[tuple]


def fit_fragments(fragments: Iterable[tuple], width: int) -> Fragments:
    """把多段 (style, text) 裁剪并右侧补齐到精确列宽 `width`。"""
    out: Fragments = []
    used = 0
    for style, text in fragments:
        if used >= width:
            break
        remaining = width - used
        w = display_width(text)
        if w <= remaining:
            out.append((style, text))
            used += w
        else:
            cut = ellipsize(text, remaining)
            out.append((style, cut))
            used += display_width(cut)
            break
    if used < width:
        out.append(("", " " * (width - used)))
    return out


def input_fragments(text: str, cursor: int, width: int) -> Fragments:
    """带反色光标的单行输入框；光标超出可见宽时从左侧裁出包含光标的窗口。"""
    prompt = "  ❯ "
    room = max(4, width - display_width(prompt))
    pos = max(0, min(cursor, len(text)))
    shown = text + " " if pos == len(text) else text
    start = 0
    while start < pos and display_width(shown[start:pos + 1]) > room:
        start += 1
    before = shown[start:pos]
    under = shown[pos]
    after = shown[pos + 1:]
    used = display_width(before) + display_width(under)
    tail = ellipsize(after, max(0, room - used)) if display_width(after) > max(0, room - used) else after
    return fit_fragments([
        ("class:picker.pointer", prompt),
        ("", before),
        ("reverse", under),
        ("", tail),
    ], width)


@dataclass
class LineEdit:
    """单行文本编辑状态；所有修改都夹紧光标并清掉旧的错误提示。"""

    text: str = ""
    cursor: Optional[int] = None
    error: str = ""

    def __post_init__(self) -> None:
        self.text = str(self.text)
        self.cursor = len(self.text) if self.cursor is None else max(0, min(self.cursor, len(self.text)))

    def reset(self, text: str = "") -> None:
        self.text = str(text)
        self.cursor = len(self.text)
        self.error = ""

    def move(self, delta: int) -> None:
        self.cursor = max(0, min(len(self.text), self.cursor + delta))

    def home(self) -> None:
        self.cursor = 0

    def end(self) -> None:
        self.cursor = len(self.text)

    def clear(self) -> None:
        self.text = ""
        self.cursor = 0
        self.error = ""

    def insert(self, data: str) -> None:
        pos = max(0, min(self.cursor, len(self.text)))
        self.text = self.text[:pos] + data + self.text[pos:]
        self.cursor = pos + len(data)
        self.error = ""

    def paste(self, data: str) -> bool:
        """去掉换行后插入；全为空则不动作。"""
        clean = (data or "").replace("\r", "").replace("\n", "")
        if not clean:
            return False
        self.insert(clean)
        return True

    def backspace(self) -> None:
        pos = max(0, min(self.cursor, len(self.text)))
        if pos > 0:
            self.text = self.text[:pos - 1] + self.text[pos:]
            self.cursor = pos - 1
            self.error = ""

    def delete(self) -> None:
        pos = max(0, min(self.cursor, len(self.text)))
        if pos < len(self.text):
            self.text = self.text[:pos] + self.text[pos + 1:]
            self.error = ""


def page_start(total: int, selected: int, height: int) -> int:
    """居中翻页的起始行（不溢出时为 0）。"""
    if total <= height or height <= 0:
        return 0
    return max(0, min(total - height, selected - height // 2))


@dataclass(frozen=True)
class ScrollBar:
    """按总行数、起始行与可视高度计算滚动条滑块位置。"""

    total: int
    start: int
    height: int
    overflow: bool
    thumb: int
    thumb_start: int

    @classmethod
    def of(cls, total: int, start: int, height: int) -> "ScrollBar":
        overflow = total > height
        thumb = max(1, round(height * height / max(1, total)))
        thumb_start = 0 if not overflow else round(start * (height - thumb) / max(1, total - height))
        return cls(total, start, height, overflow, thumb, thumb_start)

    def char(self, offset: int, *, empty: str = " ") -> str:
        """第 `offset` 个可见行的滚动条字符；无溢出返回 `empty`。"""
        if not self.overflow:
            return empty
        return "█" if self.thumb_start <= offset < self.thumb_start + self.thumb else "│"
