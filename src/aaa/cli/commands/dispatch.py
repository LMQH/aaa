"""命令分派：把 `/x` 路由到各命令族，行首 `>` 透传给用户 shell；路由本身保持薄。"""

from ...config.loader import SECRET_FILE
from .. import agents_view
from ..compaction import format_compaction_result, record_result_usage
from ..state import AppState, PartialConfigSaveError
from ..ui import GLYPH, clear_terminal, print_help
from .channel import configure
from .export import _export_command
from .extensions import _mcp_command, _panel_command, _plugin_command, _skills_command
from .insight import _insight_command
from .knowledge import _knowledge_command
from .memory import _memory_command
from .model import _model_command
from .passthrough import run as run_passthrough
from .permissions import _permissions_command
from .session import _session_command, _session_menu
from .settings import _config_command
from .todos import _todos_command
from .trust import _trust_command
from .usage import _usage_command
from .work import work_command
from .workflow import _workflow_command


def handle_command(state: AppState, text: str) -> bool:
    """处理斜杠命令与行首 `>` 透传；返回 True 表示已处理，False 表示这行交给模型。"""
    if text.startswith(">"):
        run_passthrough(state, text)
        return True
    if text == "/insight":
        _insight_command(state)
        return True
    if text == "/trust" or text.startswith("/trust "):
        _trust_command(state, text[len("/trust"):].strip())
        return True
    if text.split(maxsplit=1)[:1] == ["/help"]:
        parts = text.split()
        if parts[1:] and parts[1:] != ["all"]:
            print("用法：/help 或 /help all")
        else:
            print_help(state, expanded=len(parts) == 2)
        return True

    if text == "/session":
        _session_menu(state)
        return True

    if text.startswith("/session "):
        _session_command(state, text[len("/session "):].strip())
        return True

    if text == "/new":
        state.select_session(None)
        clear_terminal()
        print(f"{GLYPH['ok']} 已新建会话：{state.session_id}")
        return True

    if text == "/provide":
        updated = configure(state.config, state.settings, persist=False)
        if updated is not None:
            try:
                notes = state.apply_config(updated, persist_secret=True)
            except PartialConfigSaveError as exc:
                print(f"{GLYPH['fail']} {exc}")
                return True
            except Exception as exc:
                print(f"{GLYPH['fail']} 配置未保存：{exc}")
                return True
            print(f"{GLYPH['ok']} 已保存 {SECRET_FILE}；Model: {state.model_ref.display}")
            for note in notes:
                print(f"{GLYPH['dot']} {note}")
        return True

    if text == "/usage" or text.startswith("/usage "):
        _usage_command(state, text[len("/usage"):].strip())
        return True

    if text == "/todos":
        _todos_command(state)
        return True

    if text == "/plugin" or text.startswith("/plugin "):
        _plugin_command(state, text[len("/plugin"):].strip())
        return True

    if text == "/mcp" or text.startswith("/mcp "):
        _mcp_command(state, text[len("/mcp"):].strip())
        return True

    if text == "/skills":
        _skills_command(state)
        return True

    if text == "/panel" or text.startswith("/panel "):
        _panel_command(state, text[len("/panel"):].strip())
        return True

    if text == "/export" or text.startswith("/export "):
        _export_command(state, text[len("/export"):].strip())
        return True

    if text == "/compact":
        try:
            result = state.runnable.compact(session_id=state.session_id)
        except Exception as exc:
            print(f"{GLYPH['fail']} {exc}")
            return True
        record_result_usage(state, result)
        mark = GLYPH["ok"] if getattr(result, "compacted", False) else GLYPH["dot"]
        print(f"{mark} {format_compaction_result(result)}")
        if getattr(result, "compacted", False):
            state.context_tokens = None
        return True

    if text == "/config" or text.startswith("/config "):
        argument = text[len("/config"):].strip()
        _config_command(state, argument)
        return True

    if text == "/permissions" or text.startswith("/permissions "):
        _permissions_command(state, text[len("/permissions"):].strip())
        return True

    if text == "/work" or text.startswith("/work "):
        work_command(state, text[len("/work"):].strip())
        return True

    if text == "/workflow" or text.startswith("/workflow "):
        _workflow_command(state, text[len("/workflow"):].strip())
        return True

    if text == "/default":
        if state.work_mode != "default":
            state.set_work_mode("default")
            print(f"{GLYPH['ok']} 工作模式：default")
        return True

    if text == "/model" or text.startswith("/model "):
        _model_command(state, text[len("/model"):].strip())
        return True

    if text == "/agents" or text.startswith("/agents "):
        agents_view.run(state)
        return True

    if text.split(None, 1)[:1] == ["/knowledge"]:
        _knowledge_command(state, text[len("/knowledge"):].strip())
        return True

    if text.split(None, 1)[:1] == ["/memory"]:
        _memory_command(state, text[len("/memory"):].strip())
        return True

    return False
