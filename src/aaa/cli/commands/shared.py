"""斜杠命令共用的交互与展示工具：菜单、确认、对齐表与数字格式。"""

from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.key_binding.key_bindings import merge_key_bindings

from .. import picker
from ..state import AppState
from ..ui import display_width, emit, pad


def _ask_menu(question):
    """在独立循环运行空闲菜单；Esc、Ctrl-C 与 EOF 均取消，不退出 REPL。"""
    app = question.application
    escape = KeyBindings()

    @escape.add("escape", eager=True)
    def _cancel(event) -> None:
        event.app.exit(result=None)

    app.key_bindings = (
        merge_key_bindings([app.key_bindings, escape])
        if app.key_bindings is not None
        else escape
    )
    try:
        return app.run(in_thread=True)
    except (KeyboardInterrupt, EOFError):
        return None


def _theme(state: AppState) -> str:
    settings = getattr(state, "settings", None)
    return str(settings.get("ui.theme")) if settings is not None else "default"


def _menu(state: AppState, title: str, choices, *, default=None, subtitle: str = "", shortcuts=None):
    """统一选择器：`❯` 前缀、强调色、输入即筛选、Esc 返回。"""
    return picker.choose(
        title, choices, default=default, subtitle=subtitle, theme=_theme(state), shortcuts=shortcuts
    )


def _ask_value(state: AppState, title: str, *, default: str = "", hint: str = "Enter 确认 · Esc 返回"):
    return picker.ask_text(title, default=default, hint=hint, theme=_theme(state))


def _confirm(state: AppState, title: str, *, default: bool = False):
    return picker.confirm(title, default=default, theme=_theme(state))


def _table(state: AppState, headers, rows, aligns: str = "", total=None) -> None:
    """对齐表：`aligns` 每列一个 l/r（默认全左）；表头与合计行走主题样式。"""
    count = len(headers)
    aligns = aligns or "l" * count
    widths = [
        max(display_width(row[i]) for row in [headers, *rows, *([total] if total else [])])
        for i in range(count)
    ]

    def line(cells, style: str = "") -> None:
        emit(state, "  " + "  ".join(
            pad(cell, widths[i], right=aligns[i] == "r") for i, cell in enumerate(cells)
        ), style)

    line(headers, "class:table.header")
    for row in rows:
        line(row)
    if total is not None:
        line(total, "class:table.total")


def _fmt_tokens(value: int) -> str:
    if value >= 1_000_000:
        return f"{value / 1_000_000:.2f}M"
    if value >= 1_000:
        return f"{value / 1_000:.1f}k"
    return str(value)


def _fmt_money(value):
    if value is None:
        return "—"
    if value >= 1:
        return f"${value:.2f}"
    if value >= 0.01:
        return f"${value:.3f}"
    return f"${value:.4f}"


def _format_value(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)
