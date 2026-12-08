"""受控 ANSI 渲染：Markdown 分块与 diff 行/词高亮。

只做「文本 → ANSI 字符串」，不直接写终端、不持光标：输出由 emitter 统一提交，
避免 Rich 与 prompt_toolkit 抢屏。颜色固定走 truecolor；调用方在无颜色时使用纯文本。
"""

import difflib
import io
import re
import shutil
from typing import Callable, List, Optional

from rich.console import Console
from rich.markdown import Markdown
from rich.text import Text

from .renderers import split_block

RESET = "\x1b[0m"
# C0（保留换行与制表）与 C1、CSI、OSC：模型/工具文本不得驱动终端。
_CONTROL = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))|[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def sanitize(text: str) -> str:
    """移除终端控制序列，保留换行与制表符。"""
    return _CONTROL.sub("", text)


def _console(
    width: Optional[int] = None,
    color: bool = True,
    theme=None,
    *,
    soft_wrap: bool = True,
) -> Console:
    return Console(
        file=io.StringIO(), force_terminal=True, color_system="truecolor",
        width=width, soft_wrap=soft_wrap, no_color=not color, theme=theme,
    )


# 背景剥离：代码块的语法主题（如 monokai）会铺不透明深底；转录流不铺设背景色块，
# 输出前剥掉 SGR 里的背景参数（48;2/48;5 真彩与 256 色、40–47 与 100–107 标准底色、49 默认底色），
# 前景样式原样保留。diff 渲染路径（render_diff）不经过这里，词级反显不受影响。
_SGR = re.compile(r"\x1b\[([0-9;]*)m")


def _strip_background_params(params: List[str]) -> Optional[List[str]]:
    """从 SGR 参数序列里剥掉背景项；没有任何背景时返回 None（原样保留）。"""
    kept: List[str] = []
    index = 0
    removed = False
    while index < len(params):
        value = params[index]
        if value == "38" and index + 1 < len(params) and params[index + 1] in ("2", "5"):
            count = 5 if params[index + 1] == "2" else 3
            kept.extend(params[index:index + count])
            index += count
            continue
        if value == "48" and index + 1 < len(params) and params[index + 1] in ("2", "5"):
            index += 5 if params[index + 1] == "2" else 3
            removed = True
            continue
        if value.isdigit() and (40 <= int(value) <= 47 or 100 <= int(value) <= 107) or value == "49":
            index += 1
            removed = True
            continue
        kept.append(value)
        index += 1
    return kept if removed else None


def strip_background_ansi(text: str) -> str:
    def replace(match: "re.Match[str]") -> str:
        raw = match.group(1)
        params = raw.split(";") if raw else []
        kept = _strip_background_params(params)
        if kept is None:
            return match.group(0)
        cleaned = ";".join(value for value in kept if value != "")
        if not cleaned or cleaned == "0":
            return ""  # 纯背景序列整体丢弃，无前景需要保留
        return f"\x1b[{cleaned}m"

    return _SGR.sub(replace, text)


def render_markdown(
    text: str, width: Optional[int] = None, color: bool = True,
    theme=None, code_theme: str = "monokai",
) -> str:
    """整段 Markdown → ANSI；保留可读文本，样式交由 Rich 并跟随主题。

    `theme` 是 ui.markdown_theme() 生成的 Rich Theme；`code_theme` 选语法高亮
    主题（monokai / default / ansi-dark）。输出一律剥离背景填充；关闭 `soft_wrap`
    以保证 Rich 列表项与引用块按终端列宽完整折行而不被表格单元格硬裁断。
    """
    if not color:
        return text.rstrip("\n") + "\n"
    effective_width = width if width is not None else max(20, shutil.get_terminal_size(fallback=(80, 24)).columns)
    console = _console(effective_width, color, theme, soft_wrap=False)
    # The terminal compositor reads SGR styles, not OSC hyperlinks.
    console.print(Markdown(text, hyperlinks=False, code_theme=code_theme), end="")
    raw = strip_background_ansi(console.file.getvalue()).rstrip("\n")
    cleaned = "\n".join(line.rstrip(" ") for line in raw.splitlines())
    return cleaned + "\n"


# 超长单行熔断阈值：压缩代码、大 JSON 与 base64 一类的行不再做词法解析。
LONG_LINE_BYTES = 4096


def has_overlong_line(text: str) -> bool:
    return any(len(line.encode("utf-8")) > LONG_LINE_BYTES for line in text.splitlines())


def render_plain(text: str, width: Optional[int] = None) -> str:
    """熔断路径跳过词法高亮，保留完整内容，由终端自然折行。"""
    return text.rstrip("\n") + "\n"


def _word_spans(old: str, new: str) -> List[Text]:
    """单删/单增配对行的词级高亮；变化片段反显，公共部分按增删底色。"""
    matcher = difflib.SequenceMatcher(a=old, b=new)
    rem, add = Text(), Text()
    rem.append("-", style="bold red")
    add.append("+", style="bold green")
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        old_chunk, new_chunk = old[i1:i2], new[j1:j2]
        if tag == "equal":
            rem.append(old_chunk, style="red")
            add.append(new_chunk, style="green")
        else:
            rem.append(old_chunk, style="bold white on red")
            add.append(new_chunk, style="bold white on green")
    return [rem, add]


def _diff_rows(text: str):
    """解析统一 diff，产出 (kind, payload)；配对行带行号与两侧文本。"""
    rows = []
    lines = text.splitlines()
    old_no = new_no = 0
    index = 0
    while index < len(lines):
        line = lines[index]
        if line.startswith(("--- ", "+++ ")):
            rows.append(("meta", line))
            index += 1
            continue
        if line.startswith("@@"):
            rows.append(("hunk", line))
            match = re.match(r"@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@", line)
            if match:
                old_no, new_no = int(match.group(1)), int(match.group(2))
            index += 1
            continue
        if line.startswith("-") and not line.startswith("--- "):
            removed = []
            while index < len(lines) and lines[index].startswith("-") and not lines[index].startswith("--- "):
                removed.append(lines[index][1:])
                index += 1
            added = []
            while index < len(lines) and lines[index].startswith("+") and not lines[index].startswith("+++ "):
                added.append(lines[index][1:])
                index += 1
            if len(removed) == len(added) and removed:
                for old, new in zip(removed, added):
                    rows.append(("pair", (old_no, new_no, old, new)))
                    old_no += 1
                    new_no += 1
            else:
                for old in removed:
                    rows.append(("removed", (old_no, old)))
                    old_no += 1
                for new in added:
                    rows.append(("added", (new_no, new)))
                    new_no += 1
            continue
        if line.startswith("+"):
            rows.append(("added", (new_no, line[1:])))
            new_no += 1
        elif line.startswith(" "):
            rows.append(("context", (old_no, new_no, line[1:])))
            old_no += 1
            new_no += 1
        else:
            rows.append(("meta", line))
        index += 1
    return rows


def render_diff(text: str, width: Optional[int] = None, color: bool = True,
                max_lines: Optional[int] = None) -> str:
    """统一 diff → ANSI（或纯文本）：行号、红绿行与配对行词级高亮。

    `max_lines` 限制行内渲染行数，超出部分折叠为一行提示。
    """
    console = _console(width, color)
    lines = []
    for kind, payload in _diff_rows(text):
        if kind == "pair":
            old_no, new_no, old, new = payload
            for number, rendered in zip((old_no, new_no), _word_spans(old, new)):
                line = Text(f"{number:>4} ")
                line.append(rendered)
                lines.append(line)
        elif kind == "removed":
            lines.append(Text(f"{payload[0]:>4} -", style="red").append(payload[1], style="red"))
        elif kind == "added":
            lines.append(Text(f"{payload[0]:>4} +", style="green").append(payload[1], style="green"))
        elif kind == "context":
            lines.append(Text(f"{payload[0]:>4} {payload[1]:>4} {payload[2]}", style="dim"))
        elif kind == "hunk":
            lines.append(Text(payload, style="cyan"))
        else:
            lines.append(Text(payload, style="bold cyan" if payload.startswith(("--- ", "+++ ")) else "dim"))
    if max_lines is not None and width is not None:
        lines = [part for line in lines for part in line.wrap(console, max(1, width), overflow="fold")]
    hidden = max(0, len(lines) - max_lines) if max_lines is not None else 0
    if hidden:
        lines = lines[:max_lines]
        lines.append(Text(f"… 其余 {hidden} 行，按 Ctrl-O 查看完整详情", style="dim"))
    if not color:
        return "\n".join(line.plain for line in lines) + "\n"
    for line in lines:
        console.print(line, soft_wrap=True)
    return console.file.getvalue()


class MarkdownStream:
    """流式 Markdown：按块落地，未完成的块留在缓冲里。

    块边界是空行；代码围栏闭合时立即落地。这样标题/列表/代码块由 Rich 正确
    渲染，又不需要每来一个 token 就重排整段。
    """

    def __init__(
        self, width: Optional[int] = None, color: bool = True,
        theme=None, code_theme: str = "monokai",
    ) -> None:
        self.width = width
        self.color = color
        self.theme = theme
        self.code_theme = code_theme
        self._lines: List[str] = []
        self._pending = ""
        self._in_code = False
        # 可选钩子：(围栏语言, 源码) -> 是否已接管展示；返回 True 时该块不再按 Markdown 渲染。
        self.on_code_block: Optional[Callable[[str, str], bool]] = None

    def retarget(self, theme, code_theme: str) -> None:
        """主题热切后更新样式参数；缓冲中的未完成块原样保留。"""
        self.theme = theme
        self.code_theme = code_theme

    def feed(self, delta: str) -> str:
        """返回本次可落地的 ANSI 文本；没有块边界时返回空串。"""
        self._pending += delta
        *complete, self._pending = self._pending.split("\n")
        out: List[str] = []
        for line in complete:
            self._lines.append(line)
            if line.strip().startswith("```"):
                self._in_code = not self._in_code
                if not self._in_code:
                    out.append(self._flush())
            elif not self._in_code and not line.strip():
                out.append(self._flush())
        return "".join(out)

    def close(self) -> str:
        if self._pending:
            self._lines.append(self._pending)
            self._pending = ""
        return self._flush()

    def _flush(self) -> str:
        block = "\n".join(self._lines).strip("\n")
        self._lines = []
        if not block.strip():
            return ""
        if self.on_code_block is not None:
            split = split_block(block)
            if split is not None and self.on_code_block(*split):
                return ""
        if has_overlong_line(block):
            # 超长单行熔断：跳过词法高亮与 Markdown 解析，直接输出普通文本防卡顿。
            return render_plain(block, self.width)
        return render_markdown(block, self.width, self.color, theme=self.theme, code_theme=self.code_theme)
