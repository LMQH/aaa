"""粘贴处理菜单的纯逻辑与草稿标签结构。"""

from __future__ import annotations

import os
import shutil
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Iterable, List, Optional, Tuple

PASTE_MODES = ("ask", "silent")
PASTE_ACTIONS = ("fold", "raw", "file")
PASTE_CHOICES = (
    ("fold", "折叠粘贴", "收起原文，发送时自动展开"),
    ("raw", "原样粘贴", "直接插入可编辑文本"),
    ("file", "存为文件", "保存到本地，模型按需读取"),
)


def normalize_paste(text: str) -> str:
    """整包粘贴统一使用 \\n 换行。"""
    return text.replace("\r\n", "\n").replace("\r", "\n")


def paste_lines(text: str) -> int:
    return len(text.split("\n")) if text else 0


def paste_stats(text: str) -> Tuple[int, int, int]:
    """返回 (行数, 字符数, UTF-8 字节数)。"""
    return paste_lines(text), len(text), len(text.encode("utf-8"))


def format_size(nbytes: int) -> str:
    if nbytes < 1024:
        return f"{nbytes} B"
    if nbytes < 1024 * 1024:
        return f"{nbytes / 1024:.1f} KB"
    return f"{nbytes / (1024 * 1024):.1f} MB"


def is_large_paste(text: str, lines_threshold: int, chars_threshold: int) -> bool:
    return paste_lines(text) >= lines_threshold or len(text) >= chars_threshold


def fold_label(lines: int) -> str:
    return f"〔粘贴 {lines} 行〕"


def file_label(lines: int) -> str:
    return f"〔粘贴 {lines} 行 · 文件〕"


def file_reference(path: str, lines: int) -> str:
    return f"（粘贴文本已保存到 {path}，共 {lines} 行；需要时请用读文件工具读取）"


class PlainMessage(str):
    """排队/插话重放的普通消息；阻止展开后的粘贴内容被重放当成命令或透传。"""

    plain_message = True


@dataclass
class TextSpan:
    """编辑框里作为整体编辑的普通文本范围，例如粘贴生成的 `@路径`。"""

    start: int
    end: int


@dataclass
class PasteTag:
    """编辑框里一个折叠标签及其绑定内容的位置。"""

    start: int
    end: int
    kind: str  # "fold" | "file"
    lines: int
    chars: int
    payload: str  # fold: 原文；file: 绝对路径
    label: str


@dataclass
class PendingPaste:
    """等待用户选择的一段长粘贴。"""

    text: str
    lines: int
    chars: int
    bytes: int

    @property
    def size_text(self) -> str:
        return format_size(self.bytes)


@dataclass(frozen=True)
class PasteSubmission:
    """一次提交的草稿快照：原样、去掉标签的正文、原位展开后的消息。"""

    raw_text: str
    clean_text: str
    expanded_text: str
    had_tags: bool


def _valid_tags(text: str, tags: Iterable[PasteTag]) -> List[PasteTag]:
    valid = [tag for tag in tags if 0 <= tag.start < tag.end <= len(text)]
    valid.sort(key=lambda tag: (tag.start, tag.end))
    return valid


def clean_text(text: str, tags: Iterable[PasteTag]) -> str:
    """把标签位置换成空格，只保留用户自己输入的部分（用于命令/透传判定）。"""
    parts: List[str] = []
    cursor = 0
    for tag in _valid_tags(text, tags):
        if tag.start < cursor:
            continue
        parts.append(text[cursor:tag.start])
        parts.append(" ")
        cursor = tag.end
    parts.append(text[cursor:])
    return "".join(parts)


def expanded_text(text: str, tags: Iterable[PasteTag]) -> str:
    """把每个标签在原位置换成原文或文件说明。"""
    pieces: List[str] = []
    cursor = 0
    for tag in _valid_tags(text, tags):
        if tag.start < cursor:
            continue
        pieces.append(text[cursor:tag.start])
        if tag.kind == "file":
            pieces.append(file_reference(tag.payload, tag.lines))
        else:
            pieces.append(tag.payload)
        cursor = tag.end
    pieces.append(text[cursor:])
    return "".join(pieces)


def submission(text: str, tags: Iterable[PasteTag]) -> PasteSubmission:
    active = _valid_tags(text, tags)
    return PasteSubmission(
        raw_text=text,
        clean_text=clean_text(text, active),
        expanded_text=expanded_text(text, active),
        had_tags=bool(active),
    )


def clamp_cursor(pos: int, previous: int, tags: Iterable[PasteTag]) -> int:
    """光标不允许停在标签内部；按移动方向退到标签边缘。"""
    for tag in tags:
        if tag.start < pos < tag.end:
            if pos > previous:
                return tag.end
            if pos < previous:
                return tag.start
            return tag.start if (pos - tag.start) <= (tag.end - pos) else tag.end
    return pos


def snap_range(start: int, end: int, tags: Iterable[PasteTag]) -> Tuple[int, int]:
    """编辑范围只要碰到标签内部，就扩展到包含整个标签。"""
    if start == end:
        return start, end
    for tag in tags:
        if start < tag.end and end > tag.start:
            start = min(start, tag.start)
            end = max(end, tag.end)
    return start, end


def shift_tags_on_insert(tags: Iterable[PasteTag], pos: int, length: int) -> List[PasteTag]:
    """显式插入：位于插入点及之后的标签右移（同一位置相邻标签也能准确区分）。"""
    return [
        replace(tag, start=tag.start + length, end=tag.end + length)
        if tag.start >= pos and tag.end > pos else tag
        for tag in tags
    ]


def drop_tags_in_range(tags: Iterable[PasteTag], start: int, end: int) -> List[PasteTag]:
    """显式删除 [start, end)：与范围相交的标签丢弃，之后整体左移。"""
    delta = end - start
    updated: List[PasteTag] = []
    for tag in tags:
        if tag.end <= start:
            updated.append(tag)
        elif tag.start >= end:
            updated.append(replace(tag, start=tag.start - delta, end=tag.end - delta))
    return updated


def sync_tags(old: str, new: str, tags: Iterable[PasteTag]) -> List[PasteTag]:
    """文本被修改后移动/删除标签；整体替换或碰到标签内部的编辑丢弃该标签。"""
    tags = list(tags)
    if old == new:
        return tags
    limit = min(len(old), len(new))
    prefix = 0
    while prefix < limit and old[prefix] == new[prefix]:
        prefix += 1
    suffix = 0
    while (
        suffix < limit - prefix
        and old[len(old) - 1 - suffix] == new[len(new) - 1 - suffix]
    ):
        suffix += 1
    old_end = len(old) - suffix
    delta = len(new) - len(old)
    updated: List[PasteTag] = []
    for tag in tags:
        if tag.end <= prefix:
            updated.append(tag)
        elif tag.start >= old_end:
            updated.append(replace(tag, start=tag.start + delta, end=tag.end + delta))
        else:
            # 重叠的编辑：整块删除标签，或外部整体替换时丢弃；不保留错位的标签。
            if prefix <= tag.start and old_end >= tag.end:
                continue
            continue
    return updated


class TempPasteFiles:
    """本次进程会话内的粘贴临时文件；正常退出时整目录删除。"""

    def __init__(self, prefix: str = "aaa-paste-") -> None:
        self._prefix = prefix
        self._dir: Optional[Path] = None
        self._counter = 0

    @property
    def directory(self) -> Optional[Path]:
        return self._dir

    def save(self, text: str) -> Path:
        if self._dir is None:
            self._dir = Path(tempfile.mkdtemp(prefix=self._prefix))
        while True:
            self._counter += 1
            path = self._dir / f"paste-{self._counter}.txt"
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                continue
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                file.write(text)
            return path

    def cleanup(self) -> None:
        directory, self._dir = self._dir, None
        if directory is not None:
            shutil.rmtree(directory, ignore_errors=False)
