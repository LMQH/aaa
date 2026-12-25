"""只读报告面板：边框、标题、滚动与 Esc 关闭。

与 `picker` 同构：在独立线程里运行全屏 Application，关闭后回到输入区，
报告本身不写进滚动历史。
"""

from prompt_toolkit.application import get_app
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.layout import Layout, Window
from prompt_toolkit.layout.controls import FormattedTextControl

from .ui import FullScreenApplication, report_lines, style_for


def show(title: str, lines, theme: str = "default", pages=None, *, groups=None) -> None:
    """全屏显示一段只读文本；`Esc` 或 `Ctrl-C` 关闭。

    多页按当前可用宽高生成内容，第一项为命令指定的起始页。`groups` 提供两级页签：
    `←/→` 在组内翻页，`Tab/Shift+Tab` 切换组。
    """
    if groups:
        pages = groups[0]
    if not pages and not lines:
        return
    page_index = [0]
    group_index = [0]
    scroll = [0]

    def page_list():
        return groups[group_index[0]] if groups else pages

    def body_rows() -> int:
        return max(1, get_app().output.get_size().rows - 4)

    def content():
        current = page_list()
        if not current:
            return lines
        width = max(24, get_app().output.get_size().columns) - 4
        return current[page_index[0]](width, body_rows())

    def move(delta: int) -> None:
        limit = max(0, len(content()) - body_rows())
        scroll[0] = max(0, min(scroll[0] + delta, limit))
        get_app().invalidate()

    def switch(delta: int) -> None:
        current = page_list()
        if not current:
            return
        page_index[0] = (page_index[0] + delta) % len(current)
        scroll[0] = 0
        get_app().invalidate()

    def switch_group(delta: int) -> None:
        if not groups:
            return
        group_index[0] = (group_index[0] + delta) % len(groups)
        scroll[0] = 0
        get_app().invalidate()

    kb = KeyBindings()

    @kb.add("escape", eager=True)
    @kb.add("c-c", eager=True)
    def _(event) -> None:
        event.app.exit()

    @kb.add("up", eager=True)
    def _(event) -> None:
        move(-1)

    @kb.add("down", eager=True)
    def _(event) -> None:
        move(1)

    @kb.add("pageup", eager=True)
    def _(event) -> None:
        move(-body_rows())

    @kb.add("pagedown", eager=True)
    def _(event) -> None:
        move(body_rows())

    if pages:
        @kb.add("left", eager=True)
        def _(event) -> None:
            switch(-1)

        @kb.add("right", eager=True)
        def _(event) -> None:
            switch(1)

    if groups:
        @kb.add("tab", eager=True)
        def _(event) -> None:
            switch_group(1)

        @kb.add("s-tab", eager=True)
        def _(event) -> None:
            switch_group(-1)

    if groups:
        footer_text = "Shift+Tab / Tab 切类型 · ← → 切周期 · ↑↓ 滚动 · Esc 关闭"
    elif pages:
        footer_text = "← → 翻页 · ↑↓ 滚动 · Esc 关闭"
    else:
        footer_text = "↑↓ 滚动 · Esc 关闭"

    def text() -> FormattedText:
        size = get_app().output.get_size()
        body = content()
        scroll[0] = min(scroll[0], max(0, len(body) - body_rows()))
        rows = report_lines(title, body, scroll[0], size.columns, size.rows,
                            footer_hint=True, footer_text=footer_text)
        fragments = []
        for index, row in enumerate(rows):
            fragments.extend(row)
            if index < len(rows) - 1:
                fragments.append(("", "\n"))
        return FormattedText(fragments)

    FullScreenApplication(
        layout=Layout(Window(FormattedTextControl(text), wrap_lines=False)),
        key_bindings=kb,
        style=style_for(theme),
        full_screen=True,
        erase_when_done=True,
        mouse_support=False,
    ).run(in_thread=True)
