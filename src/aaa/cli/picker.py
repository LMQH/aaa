"""自建选择器：单选、多选（含驻留批量开关）、单行与遮蔽输入。

选定项的呈现是 `❯` 前缀 + 主题强调色，不使用背景色块；统一键位契约：
`↑↓` 移动、输入即筛选、`Enter` 确认、`Space` 多选勾选、`Esc` 先清筛选再返回、
`Ctrl-C` 放弃整个命令。`Tab` 不作确认提交。
菜单在独立循环运行，不嵌套主 REPL 的事件循环。
"""

from dataclasses import dataclass
from typing import Any, Callable, Iterable, List, Optional

from prompt_toolkit import PromptSession
from prompt_toolkit.application import Application
from prompt_toolkit.application.current import get_app, get_app_session
from prompt_toolkit.document import Document
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.key_binding.key_bindings import merge_key_bindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import HSplit, Layout, VerticalAlign, Window
from prompt_toolkit.layout.controls import FormattedTextControl

from .ui import GLYPH, display_width, ellipsize, style_for


class _Sentinel:
    __slots__ = ("name",)

    def __init__(self, name: str) -> None:
        self.name = name

    def __repr__(self) -> str:
        return self.name


BACK = _Sentinel("BACK")
ABORT = _Sentinel("ABORT")

MAX_ROWS = 10


@dataclass(frozen=True)
class Item:
    """一个可选项；`description` 只做说明，不参与回车结果。`header` 为分组标题，不可选。

    `segments` 可给出 `((style_class, text), ...)` 用于非选中行的分段着色；label 仍用于
    筛选与宽度计算。
    """

    value: Any
    label: str
    description: str = ""
    header: bool = False
    segments: Optional[tuple] = None


def _same(left: Any, right: Any) -> bool:
    if left is right:
        return True
    try:
        return bool(left == right)
    except Exception:
        return False


def _score(text: str, query: str) -> Optional[tuple]:
    """(排序权重, label 命中下标集合)：子串命中优先，其次按字符顺序的稀疏命中。"""
    low = text.lower()
    at = low.find(query)
    if at >= 0:
        return (0, at), set(range(at, at + len(query)))
    position = -1
    indices: set = set()
    for char in query:
        position = low.find(char, position + 1)
        if position < 0:
            return None
        indices.add(position)
    return (1, position), indices


def _label_segments(label: str, base: str, matched: set) -> list:
    """把 label 按命中下标切成普通/高亮片段；高亮走加粗强调色。"""
    if not matched:
        return [(base, label)]
    out: list = []
    style = None
    chunk = ""
    for index, char in enumerate(label):
        piece = "class:picker.match" if index in matched else base
        if piece == style:
            chunk += char
        else:
            if chunk:
                out.append((style, chunk))
            style, chunk = piece, char
    if chunk:
        out.append((style, chunk))
    return out


def row_fragments(
    item: Item,
    selected: bool,
    width: int,
    label_width: int,
    matched: Optional[set] = None,
    *,
    checked: Optional[bool] = None,
) -> list:
    """一行菜单的片段；在可用宽度内渲染，描述只在不挤爆时出现。"""
    pointer = GLYPH["pointer"] + " "
    pointer_width = display_width(pointer)
    mark = ""
    mark_style = ""
    if checked is not None:
        mark = "● " if checked else "○ "
        mark_style = "class:transcript.success" if checked else "class:picker.description"
    mark_width = display_width(mark)
    prefix_width = pointer_width + mark_width
    label_width = max(1, min(label_width, width - prefix_width - 4))
    marker = pointer if selected else " " * pointer_width
    room = width - prefix_width - label_width - 2
    fragments = [
        ("class:picker.pointer" if selected else "", marker),
    ]
    if mark:
        fragments.append((mark_style, mark))
    if item.segments and not selected:
        rendered = []
        remaining = label_width
        for style, text in item.segments:
            if remaining <= 0:
                break
            piece = ellipsize(str(text), remaining)
            rendered.append((style, piece))
            remaining -= display_width(piece)
        used = sum(display_width(text) for _, text in rendered)
        fragments.extend(rendered)
        fragments.append(("class:picker.description", " " * max(2, label_width - used + 2)))
    else:
        label = ellipsize(item.label, label_width)
        padding = " " * max(2, label_width - display_width(label) + 2)
        fragments.extend(_label_segments(label, "class:picker.selected" if selected else "", matched or set()))
        fragments.append(("class:picker.description", padding))
    if item.description and room > 4:
        fragments.append(("class:picker.description", ellipsize(item.description, room)))
    return fragments


def _match(item: Item, query: str) -> Optional[tuple]:
    """(排序键, label 命中下标集合)；label 与说明都不命中时返回 None。"""
    if not query:
        return ((0, 0), set())
    label_hit = _score(item.label, query)
    description_hit = _score(item.description, query) if item.description else None
    if label_hit is None and description_hit is None:
        return None
    if label_hit is not None and description_hit is not None:
        key = min(label_hit[0], description_hit[0])
    else:
        key = (label_hit or description_hit)[0]
    return key, (label_hit[1] if label_hit is not None else set())


class _Chooser:
    def __init__(
        self,
        title: str,
        items: List[Item],
        default: Any,
        subtitle: str,
        *,
        multi: bool = False,
        checked: Iterable[Any] = (),
        resident: bool = False,
        hint: Optional[str] = None,
    ) -> None:
        self.title = title
        self.subtitle = subtitle
        self.items = items
        self.multi = multi
        self.resident = resident
        self.hint = hint
        self.checked_ids: set[int] = set()
        if multi:
            initial = list(checked)
            for item in items:
                if not item.header and any(_same(item.value, candidate) for candidate in initial):
                    self.checked_ids.add(id(item))
        self.query = ""
        self.filtered: List[Item] = list(items)
        self.index = 0
        self._indices: dict = {}  # id(item) -> label 命中下标集合（仅筛选时非空）
        if default is not None:
            for position, item in enumerate(items):
                if not item.header and _same(item.value, default):
                    self.index = position
                    break
        self._normalize()

    # -- 状态 -----------------------------------------------------------
    def _normalize(self) -> None:
        """选中项永远落在可选条目上：越界收敛，标题条自动跳过。"""
        if not self.filtered or all(item.header for item in self.filtered):
            self.index = 0
            return
        self.index = max(0, min(self.index, len(self.filtered) - 1))
        step = 1
        while self.filtered[self.index].header:
            nxt = self.index + step
            if not 0 <= nxt < len(self.filtered):
                step = -1
                nxt = self.index + step
                if not 0 <= nxt < len(self.filtered):
                    return
            self.index = nxt

    def refilter(self) -> None:
        previous = self.current()
        query = self.query.lower()
        self._indices = {}
        if not query:
            self.filtered = list(self.items)
        else:
            # 组头不参与命中；组内有命中项时保留组头，排序只按可选条目。
            groups: dict = {}
            current_header: Optional[Item] = None
            group_order = -1
            hits: dict = {}
            for order, item in enumerate(self.items):
                if item.header:
                    current_header = item
                    group_order = order
                    continue
                groups[order] = (group_order, current_header)
                matched = _match(item, query)
                if matched is not None:
                    hits[order] = matched
            scored = sorted((groups[order][0], key, order) for order, (key, _) in hits.items())
            emitted: set = set()
            filtered: List[Item] = []
            for _, _, order in scored:
                header = groups[order][1]
                if header is not None and id(header) not in emitted:
                    emitted.add(id(header))
                    filtered.append(header)
                filtered.append(self.items[order])
                self._indices[id(self.items[order])] = hits[order][1]
            self.filtered = filtered
        if previous is not None and any(item is previous for item in self.filtered):
            self.index = next(i for i, item in enumerate(self.filtered) if item is previous)
        else:
            self.index = 0
        self._normalize()

    def current(self) -> Optional[Item]:
        return self.filtered[self.index] if self.filtered else None

    def move(self, delta: int) -> None:
        if not self.filtered or all(item.header for item in self.filtered):
            return
        self.index = (self.index + delta) % len(self.filtered)
        direction = 1 if delta >= 0 else -1
        while self.filtered[self.index].header:
            self.index = (self.index + direction) % len(self.filtered)

    def jump(self, index: int) -> None:
        if not self.filtered:
            return
        self.index = index
        self._normalize()

    def type_text(self, text: str) -> None:
        self.query += text
        self.refilter()

    def backspace(self) -> None:
        if self.query:
            self.query = self.query[:-1]
            self.refilter()

    def clear_query(self) -> None:
        if self.query:
            self.query = ""
            self.refilter()

    def toggle_current(self, on_toggle: Optional[Callable[[Any], Optional[bool]]] = None) -> None:
        item = self.current()
        if item is None or item.header:
            return
        if on_toggle is not None:
            result = on_toggle(item.value)
            if result is True:
                self.checked_ids.add(id(item))
            elif result is False:
                self.checked_ids.discard(id(item))
            return
        if id(item) in self.checked_ids:
            self.checked_ids.discard(id(item))
        else:
            self.checked_ids.add(id(item))

    def checked_values(self) -> List[Any]:
        return [item.value for item in self.items if not item.header and id(item) in self.checked_ids]

    # -- 渲染 -----------------------------------------------------------
    def rows(self) -> FormattedText:
        width = max(1, get_app().output.get_size().columns)
        if not self.filtered or all(item.header for item in self.filtered):
            return FormattedText([("class:picker.description", "  无匹配项")])
        budget = self.visible_rows()
        start = max(0, min(len(self.filtered) - budget, self.index - budget // 2))
        shown = self.filtered[start:start + budget]
        visible = [item for item in shown if not item.header]
        has_description = any(item.description for item in visible)
        max_label = max((display_width(item.label) for item in visible), default=1)
        label_cap = max(8, width // 2) if has_description else max(8, width - 6)
        label_width = min(max_label, label_cap)
        fragments = []
        for offset, item in enumerate(shown):
            if item.header:
                if fragments:
                    fragments.append(("", "\n"))
                fragments.append(("class:picker.header", ellipsize(item.label, max(1, width - 2))))
                continue
            selected = start + offset == self.index
            if fragments:
                fragments.append(("", "\n"))
            fragments.extend(
                row_fragments(
                    item,
                    selected,
                    width,
                    label_width,
                    self._indices.get(id(item)),
                    checked=(id(item) in self.checked_ids) if self.multi else None,
                )
            )
        return FormattedText(fragments)

    def visible_rows(self) -> int:
        screen = max(4, get_app().output.get_size().rows)
        return max(1, min(MAX_ROWS, screen - 4, len(self.filtered)))

    def footer(self) -> FormattedText:
        parts = []
        if self.query:
            parts.append(("class:picker.query", f"筛选：{self.query}"))
            parts.append(("class:picker.description", "   "))
        if self.hint:
            hint_text = self.hint
        elif self.multi and self.resident:
            esc_label = "Esc 清空筛选" if self.query else "Enter/Esc 完成"
            hint_text = f"↑↓ 选择 · Space 切换启停 · {esc_label} · 输入即筛选"
        elif self.multi:
            esc_label = "Esc 清空筛选" if self.query else "Esc 返回"
            hint_text = f"↑↓ 选择 · 空格键 勾选/取消 · Enter 确认 · {esc_label} · 输入即筛选"
        else:
            esc_label = "Esc 清空筛选" if self.query else "Esc 返回"
            hint_text = f"↑↓ 选择 · Enter 确认 · {esc_label} · 输入即筛选"
        parts.append(("class:picker.hint", hint_text))
        if self.multi:
            parts.append(("class:picker.description", f"  已选 {len(self.checked_ids)}"))
        else:
            selectable = [item for item in self.filtered if not item.header]
            current = self.current()
            pos = selectable.index(current) + 1 if current in selectable else 0
            count = f"{pos}/{len(selectable)}" if selectable else "0/0"
            parts.append(("class:picker.description", f"  {count}"))
        return FormattedText(parts)


def _run_chooser(
    chooser: _Chooser,
    *,
    theme: str,
    on_toggle: Optional[Callable[[Any], Optional[bool]]] = None,
    shortcuts: Optional[dict] = None,
    select_current_if_empty: bool = False,
) -> Any:
    session = get_app_session()
    kb = KeyBindings()

    def done(event, result) -> None:
        event.app.exit(result=result)

    @kb.add("up")
    def _(event) -> None:
        chooser.move(-1)

    @kb.add("down")
    def _(event) -> None:
        chooser.move(1)

    # 外接全尺寸键盘静默兼容，不作为底栏必需键。
    @kb.add("pageup")
    def _(event) -> None:
        chooser.move(-chooser.visible_rows())

    @kb.add("pagedown")
    def _(event) -> None:
        chooser.move(chooser.visible_rows())

    @kb.add("home")
    def _(event) -> None:
        chooser.jump(0)

    @kb.add("end")
    def _(event) -> None:
        chooser.jump(len(chooser.filtered) - 1)

    if chooser.multi:
        @kb.add(" ")
        def _(event) -> None:
            chooser.toggle_current(on_toggle)

        @kb.add("enter")
        def _(event) -> None:
            values = chooser.checked_values()
            if select_current_if_empty and not values:
                item = chooser.current()
                if item is None or item.header:
                    return
                values = [item.value]
            done(event, values)
    else:
        @kb.add("enter")
        def _(event) -> None:
            item = chooser.current()
            if item is not None and not item.header:
                done(event, item.value)

    @kb.add("escape", eager=True)
    def _(event) -> None:
        if chooser.query:
            chooser.clear_query()
            return
        if chooser.multi and chooser.resident:
            done(event, chooser.checked_values())
            return
        done(event, BACK)

    @kb.add("c-c", eager=True)
    def _(event) -> None:
        done(event, ABORT)

    @kb.add("backspace")
    def _(event) -> None:
        chooser.backspace()

    @kb.add(Keys.Any)
    def _(event) -> None:
        data = event.data or ""
        if not data or not data.isprintable():
            return
        if chooser.multi and data == " ":
            return
        chooser.type_text(data)

    for key, action in (shortcuts or {}).items():
        def _shortcut(event, action=action) -> None:
            item = chooser.current()
            value = item.value if item is not None and not item.header else None
            done(event, action(value) if callable(action) else action)

        kb.add(key, eager=True)(_shortcut)

    def title_height() -> int:
        return 2 if chooser.subtitle else 1

    def title_text() -> FormattedText:
        fragments = [("class:picker.title", chooser.title)]
        if chooser.subtitle:
            fragments.append(("", "\n"))
            fragments.append(("class:picker.subtitle", chooser.subtitle))
        return FormattedText(fragments)

    layout = Layout(
        HSplit(
            [
                Window(FormattedTextControl(title_text), height=title_height, wrap_lines=False),
                Window(FormattedTextControl(chooser.rows), height=lambda: chooser.visible_rows()),
                Window(FormattedTextControl(chooser.footer), height=1, wrap_lines=False),
            ],
            align=VerticalAlign.TOP,
        )
    )
    app = Application(
        layout=layout,
        key_bindings=kb,
        style=style_for(theme),
        input=session.input,
        output=session.output,
        full_screen=False,
        erase_when_done=True,
        mouse_support=False,
    )
    return app.run(in_thread=True)


def choose(
    title: str,
    items: Iterable[Item],
    *,
    default: Any = None,
    subtitle: str = "",
    theme: str = "default",
    shortcuts: Optional[dict] = None,
) -> Any:
    """弹出单选选择器；返回选中值、`BACK`（Esc）或 `ABORT`（Ctrl-C）。

    `shortcuts` 把单个按键映射到返回值或 `callable(当前项 value) -> 返回值`。
    """
    entries = list(items)
    if not entries:
        return BACK
    chooser = _Chooser(title, entries, default, subtitle)
    return _run_chooser(chooser, theme=theme, shortcuts=shortcuts)


def choose_many(
    title: str,
    items: Iterable[Item],
    *,
    checked: Iterable[Any] = (),
    subtitle: str = "",
    theme: str = "default",
    on_toggle: Optional[Callable[[Any], Optional[bool]]] = None,
    hint: Optional[str] = None,
    select_current_if_empty: bool = False,
) -> Any:
    """弹出多选选择器。

    - 未传 `on_toggle`：`Space` 勾选、`Enter` 返回勾选值列表、`Esc` 先清筛选再返回 `BACK`。
    - 传入 `on_toggle`（驻留批量开关模式）：`Space` 即时回调并留在列表内，`Enter`/`Esc` 完成返回。
    - `Ctrl-C` 均返回 `ABORT`。
    """
    entries = list(items)
    if not entries:
        return BACK
    chooser = _Chooser(
        title,
        entries,
        None,
        subtitle,
        multi=True,
        checked=checked,
        resident=on_toggle is not None,
        hint=hint,
    )
    return _run_chooser(
        chooser, theme=theme, on_toggle=on_toggle,
        select_current_if_empty=select_current_if_empty,
    )


def ask_text(
    title: str,
    *,
    default: str = "",
    hint: str = "Enter 确认 · Esc 返回",
    theme: str = "default",
    secret: bool = False,
) -> Any:
    """单行文本输入（`secret=True` 遮蔽明文）；返回值、`BACK`（Esc）或 `ABORT`（Ctrl-C）。"""
    app_session = get_app_session()
    prompt = PromptSession(
        message=FormattedText(
            [
                ("class:picker.title", title + "\n"),
                ("class:picker.pointer", GLYPH["pointer"] + " "),
            ]
        ),
        style=style_for(theme),
        input=app_session.input,
        output=app_session.output,
        bottom_toolbar=lambda: FormattedText([("class:picker.hint", hint)]),
        complete_while_typing=False,
        enable_history_search=False,
        multiline=False,
        is_password=secret,
    )
    prompt.default_buffer.reset(Document(default))
    extra = KeyBindings()

    @extra.add("escape", eager=True)
    def _(event) -> None:
        event.app.exit(result=BACK)

    prompt.app.key_bindings = (
        merge_key_bindings([prompt.app.key_bindings, extra])
        if prompt.app.key_bindings is not None
        else extra
    )
    try:
        return prompt.app.run(in_thread=True)
    except (KeyboardInterrupt, EOFError):
        return ABORT


def confirm(title: str, *, default: bool = False, theme: str = "default") -> Any:
    """是/否选择；返回 bool、`BACK` 或 `ABORT`。"""
    return choose(
        title,
        [Item(True, "是"), Item(False, "否")],
        default=default,
        theme=theme,
    )
