"""本轮过程详情抽屉：Ctrl-O 展开，按时间线浏览本轮完整思考与全部工具调用。

只保留当前/上一轮的思考段与工具调用记录，不建第二套历史库；折行按
「内容版本 + 条目序号 + 宽度」缓存，重绘与滚动不重复折行大输出。文本一律经
render.sanitize，换行与制表保义保留。输入焦点始终留在编辑器，本组件不持有任何
可聚焦部件。
"""

from __future__ import annotations

import json

from prompt_toolkit.utils import get_cwidth

from .errors import safe_text
from .render import render_diff, sanitize
from .run import _args_diff
from .ui import GLYPH, ellipsize

_STATUS = {"running": "运行中", "ok": "完成", "failed": "失败"}
_HEADING_STYLE = {"running": "class:status.activity", "ok": "class:transcript.success",
                  "failed": "class:transcript.error"}
_SECTION_STYLE = "class:table.header"
_TAB_STOP = 8


def _diff_row_style(line: str) -> str:
    """详情正文里的 diff 行样式：增删行分别走成功/错误语义色，头与定位走弱化。

    行内 diff 以无色形态入正文（带行号前缀），判定前先剥掉行号与空白。
    """
    stripped = line.lstrip(" 0123456789")
    if stripped.startswith(("--- ", "+++ ")) or stripped.startswith("@@"):
        return "class:status.hint"
    if stripped.startswith("+"):
        return "class:diff.add"
    if stripped.startswith("-"):
        return "class:diff.del"
    return ""


def _as_text(value) -> str:
    """参数/结果/错误的展示文本：dict、list 转 JSON，其余转字符串。"""
    if value is None or isinstance(value, str):
        return value or ""
    if isinstance(value, (dict, list)):
        try:
            return json.dumps(value, ensure_ascii=False, indent=2, default=str)
        except (TypeError, ValueError):
            return str(value)
    return str(value)


def _wrap(text: str, width: int) -> list[str]:
    """按终端列宽折行；制表按标准列展开，组合字符不额外占列。"""
    lines: list[str] = []
    for raw in text.split("\n"):
        current = ""
        used = column = 0
        for value in raw:
            content = " " * (_TAB_STOP - column % _TAB_STOP) if value == "\t" else value
            for ch in content:
                size = get_cwidth(ch)
                column += size
                if current and used + size > width:
                    lines.append(current)
                    current, used = ch, size
                else:
                    current += ch
                    used += size
        lines.append(current)
    return lines


class ToolDetails:
    """本轮时间线详情视图：支持思考段与全部工具调用的切换、逐行/按页滚动与渲染。"""

    def __init__(self) -> None:
        self.expanded = False
        self._entries: list[dict] = []
        self._index = -1
        self._active_thinking: dict | None = None
        self._revision = 0
        self._scroll = 0
        self._viewport = 0
        self._cache_key: tuple | None = None
        self._cache_lines: list = []

    def _current(self) -> dict | None:
        if not self._entries:
            return None
        idx = min(max(self._index, 0), len(self._entries) - 1)
        return self._entries[idx]

    def _append_entry(self, entry: dict, *, focus_latest: bool = True) -> None:
        was_at_tail = (not self._entries) or (self._index >= len(self._entries) - 1)
        self._entries.append(entry)
        if focus_latest and (not self.expanded or was_at_tail):
            self._index = len(self._entries) - 1
            self._scroll = 0
        elif self._index < 0:
            self._index = 0
        self._revision += 1

    def update(self, kind: str, **data) -> None:
        """消费本轮思考与工具事件；其他事件忽略。"""
        if kind == "reasoning_start":
            self._active_thinking = None
            return
        if kind == "reasoning_delta":
            chunk = str(data.get("text") or "")
            redacted = bool(data.get("redacted"))
            if not chunk and not redacted:
                return
            if self._active_thinking is None:
                entry = {
                    "kind": "thinking",
                    "text": chunk,
                    "redacted": redacted,
                    "duration": None,
                    "ended": False,
                }
                self._active_thinking = entry
                self._append_entry(entry)
            else:
                if chunk:
                    self._active_thinking["text"] += chunk
                if redacted:
                    self._active_thinking["redacted"] = True
                self._revision += 1
            return
        if kind == "reasoning_done":
            text = str(data.get("text") or "")
            redacted = bool(data.get("redacted"))
            duration = data.get("duration")
            if self._active_thinking is not None:
                if text:
                    self._active_thinking["text"] = text
                self._active_thinking["redacted"] = redacted and not self._active_thinking["text"].strip()
                self._active_thinking["duration"] = duration
                self._active_thinking["ended"] = True
                self._active_thinking = None
                self._revision += 1
            elif text.strip() or redacted:
                self._append_entry({
                    "kind": "thinking",
                    "text": text,
                    "redacted": redacted and not text.strip(),
                    "duration": duration,
                    "ended": True,
                })
            return
        if kind in ("tool_start", "approval"):
            entry = {
                "kind": "tool",
                "call_id": data.get("call_id"),
                "tool": str(data.get("tool") or "tool"),
                "args": data.get("args"),
                "description": data.get("description"),
                "duration": None,
                "result": None,
                "error": None,
                "failed": False,
                "ended": False,
            }
            # 审批挂起或新工具开始时，若未翻阅旧条目则自动跟到最新一项；
            # 审批直接切到新项，确保立即看到待批详情。
            if kind == "approval":
                self._entries.append(entry)
                self._index = len(self._entries) - 1
                self._scroll = 0
                self._revision += 1
            else:
                self._append_entry(entry)
            return
        if kind not in ("tool_done", "tool_error") or not self._entries:
            return
        call_id = data.get("call_id")
        tool_name = str(data.get("tool") or "")
        target = None
        for entry in reversed(self._entries):
            if entry.get("kind") != "tool" or entry.get("ended"):
                continue
            known = entry["call_id"]
            if call_id is not None or known is not None:
                if call_id == known:
                    target = entry
                    break
            elif tool_name == entry["tool"]:
                target = entry
                break
        if target is None:
            return
        error = data.get("error")
        target["failed"] = bool(error) or kind == "tool_error"
        target["error"] = error
        target["result"] = data.get("result")
        target["duration"] = data.get("duration")
        target["ended"] = True
        self._revision += 1

    def clear(self) -> None:
        """丢弃本轮记录，收起视图并复位滚动与折行缓存。"""
        self._entries.clear()
        self._index = -1
        self._active_thinking = None
        self.expanded = False
        self._scroll = 0
        self._revision += 1

    def toggle(self) -> bool:
        """无记录时返回 False；否则翻转展开状态（展开时默认定位最新条目）并返回 True。"""
        if not self._entries:
            return False
        if not self.expanded:
            self._index = len(self._entries) - 1
            self._scroll = 0
            self.expanded = True
        else:
            self.expanded = False
        return True

    def step(self, delta: int) -> None:
        """在当前轮的时间线条目间切换（← / →），边界钳制不回绕。"""
        if not self._entries:
            return
        new_index = min(max(self._index + int(delta), 0), len(self._entries) - 1)
        if new_index != self._index:
            self._index = new_index
            self._scroll = 0

    def scroll_lines(self, lines: int) -> None:
        """按行滚动（↑ / ↓）；越界在渲染时按实际内容收敛。"""
        self._scroll += int(lines)

    def scroll(self, pages: int) -> None:
        """按正文视口页数滚动（PgUp / PgDn 兼容）；越界在渲染时按实际内容收敛。"""
        self._scroll += max(1, self._viewport) * int(pages)

    def render(self, width: int, height: int) -> list[tuple[str, str]]:
        """渲染为 (样式, 文本) 行：着色的标题与分区、思考或 diff 正文、按键与位置脚注。"""
        width = max(1, int(width))
        height = max(1, int(height))
        record = self._current()
        if record is None:
            return []
        body = self._body(width, record)
        body_height = max(1, height - 2)
        self._viewport = body_height
        total = len(body)
        self._scroll = min(max(self._scroll, 0), max(0, total - body_height))
        start = self._scroll
        end = min(total, start + body_height)

        count = len(self._entries)
        pos_tag = f" {self._index + 1}/{count}" if count > 1 else ""
        if record.get("kind") == "thinking":
            status = "ok" if record["ended"] else "running"
            heading = f"{GLYPH['mark']} 思考{pos_tag} · {_STATUS[status]}"
            duration = record["duration"]
            if isinstance(duration, (int, float)) and not isinstance(duration, bool):
                heading += f" · {duration:.1f}s"
            head_style = "class:transcript.thinking" if status == "ok" else "class:status.activity"
        else:
            status = "failed" if record["failed"] else ("ok" if record["ended"] else "running")
            prefix = f"工具{pos_tag} · " if count > 1 else ""
            heading = f"{GLYPH['title']} {prefix}{sanitize(record['tool'])} · {_STATUS[status]}"
            duration = record["duration"]
            if isinstance(duration, (int, float)) and not isinstance(duration, bool):
                heading += f" · {duration:.1f}s"
            head_style = _HEADING_STYLE[status]

        rows = [(head_style, ellipsize(heading, width))]
        rows.extend(self._body_rows(body[start:end]))
        position = f"行 {start + 1}-{end}/{total}" if total else "行 0/0"
        nav = "←→ 切换 · ↑↓ 滚动 · Esc 关闭" if count > 1 else "↑↓ 滚动 · Esc 关闭"
        footer = f"{position} · {nav}"
        rows.append(("class:picker.hint", ellipsize(footer, width)))
        return rows

    def _body_rows(self, lines: list) -> list[tuple[str, str]]:
        """正文行：分区标题高亮，diff 行按增删着色（保留符号与行号），其余默认样式。"""
        rows: list[tuple[str, str]] = []
        for line in lines:
            if isinstance(line, tuple):
                rows.append(line)
            elif line in ("审批理由", "参数", "错误", "结果", "思考过程"):
                rows.append((_SECTION_STYLE, line))
            else:
                rows.append((_diff_row_style(line), line))
        return rows

    def _body(self, width: int, record: dict) -> list:
        """折行后的完整正文；按内容版本、当前序号与宽度缓存。"""
        key = (self._revision, self._index, width)
        if self._cache_key == key:
            return self._cache_lines
        lines: list = []
        if record.get("kind") == "thinking":
            lines.append("思考过程")
            if record.get("redacted") and not str(record.get("text") or "").strip():
                lines.extend(("class:transcript.thinking", part) for part in _wrap("提供方已隐藏推理细节。", width))
            else:
                text = sanitize(str(record.get("text") or ""))
                for part in _wrap(text, width):
                    lines.append(("class:transcript.thinking", part))
        else:
            if record.get("description"):
                lines.append("审批理由")
                lines.extend(_wrap(safe_text(str(record["description"])), width))
                lines.append("")
            diff_text = _args_diff(record["tool"], record["args"] if isinstance(record["args"], dict) else None)
            args_text = _as_text(record["args"])
            if args_text:
                lines.append("参数")
                lines.extend(_wrap(safe_text(args_text), width))
                lines.append("")
            if record["error"]:
                lines.append("错误")
                lines.extend(_wrap(safe_text(_as_text(record["error"])), width))
                lines.append("")
            if diff_text is not None:
                lines.extend(_wrap("拟议修改片段（行号非文件行号，实际结果以工具返回为准）", width))
                for line in render_diff(safe_text(diff_text), width=width, color=False).splitlines():
                    style = _diff_row_style(line)
                    lines.extend((style, part) for part in _wrap(line, width))
                lines.append("")
            result_text = _as_text(record["result"])
            if result_text:
                lines.append("结果")
                lines.extend(_wrap(safe_text(result_text), width))
        while lines and lines[-1] == "":
            lines.pop()
        self._cache_key, self._cache_lines = key, lines
        return lines
