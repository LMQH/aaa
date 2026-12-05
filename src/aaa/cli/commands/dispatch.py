"""斜杠命令分派：把 `/x` 路由到各命令族；路由本身保持薄。"""

from ...boundary.policy import (
    APPROVAL_HITL,
    APPROVAL_NEVER,
    APPROVAL_ON_REQUEST,
    APPROVAL_POLICIES,
    MODES,
)
from ...model.catalog import Ambiguous, NotFound, Resolved
from .. import picker
from ..state import AppState
from ..ui import GLYPH, print_help
from .channel import configure
from .export import _export_command
from .extensions import _mcp_command, _panel_command, _plugin_command, _skills_command
from .insight import _insight_command
from .knowledge import _knowledge_command
from .memory import _memory_command
from .models import _models_command
from .session import _session_command, _session_menu
from .settings import _config_command
from .shared import _menu
from .todos import _todos_command
from .trust import _trust_command
from .usage import _usage_command


def handle_command(state: AppState, text: str) -> bool:
    """处理斜杠命令；返回 True 表示已处理，False 表示这行交给模型。"""
    if text == "/insight":
        _insight_command(state)
        return True
    if text == "/trust" or text.startswith("/trust "):
        _trust_command(state, text[len("/trust"):].strip())
        return True
    if text == "/help":
        print_help(state)
        return True

    if text == "/session":
        _session_menu(state)
        return True

    if text.startswith("/session "):
        _session_command(state, text[len("/session "):].strip())
        return True

    if text == "/new":
        state.select_session(None)
        print(f"{GLYPH['ok']} New session started")
        return True

    if text == "/provide":
        updated = configure(state.config, state.settings)
        if updated is not None:
            state.apply_config(updated)
            print(f"{GLYPH['ok']} Model: {state.model_ref.display}")
        return True

    if text == "/usage" or text.startswith("/usage "):
        _usage_command(state, text[len("/usage"):].strip())
        return True

    if text == "/models" or text.startswith("/models "):
        _models_command(state, text[len("/models"):].strip())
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
        mark = GLYPH["ok"] if getattr(result, "compacted", False) else GLYPH["dot"]
        print(f"{mark} {getattr(result, 'message', result)}")
        if getattr(result, "compacted", False):
            state.context_tokens = None
        return True

    if text == "/config" or text.startswith("/config "):
        argument = text[len("/config"):].strip()
        _config_command(state, argument)
        return True

    if text == "/mode" or text.startswith("/mode "):
        argument = text[len("/mode"):].strip()
        if not argument:
            argument = _menu(
                state, "权限模式",
                [picker.Item(mode, mode) for mode in MODES],
                default=state.mode,
            )
            if argument in (picker.BACK, picker.ABORT):
                return True
        if argument not in MODES:
            print(f"未知模式：{argument}")
            return True
        try:
            state.set_mode(argument)
        except ValueError as exc:
            print(f"{GLYPH['fail']} {exc}")
            return True
        print(f"{GLYPH['ok']} Mode: {state.mode}")
        return True

    if text == "/approval" or text.startswith("/approval "):
        argument = text[len("/approval"):].strip()
        if not argument:
            argument = _menu(
                state, "交互偏好",
                [
                    picker.Item(APPROVAL_HITL, f"{APPROVAL_HITL}（人主导：关键写与命令前均确认）"),
                    picker.Item(APPROVAL_ON_REQUEST, f"{APPROVAL_ON_REQUEST}（默认：边界内静默，越界/危险才问）"),
                    picker.Item(APPROVAL_NEVER, f"{APPROVAL_NEVER}（彻底静默：边界内直跑，越界/危险直接拒）"),
                ],
                default=getattr(state, "approval", APPROVAL_ON_REQUEST),
            )
            if argument in (picker.BACK, picker.ABORT):
                return True
        if argument not in APPROVAL_POLICIES:
            print(f"未知交互偏好：{argument}（可选：{' / '.join(APPROVAL_POLICIES)}）")
            return True
        state.set_approval(argument)
        print(f"{GLYPH['ok']} Approval: {state.approval}")
        return True

    if text == "/default":
        if state.collaboration_mode != "default":
            state.set_collaboration_mode("default")
            print(f"{GLYPH['ok']} 协作模式：default")
        return True

    if text == "/model" or text.startswith("/model "):
        argument = text[len("/model"):].strip()
        scope = state.scope()
        if not scope:
            print("没有可切换的模型：检查 secret.yaml 的 providers 与 enabled_models。")
            return True

        if argument in ("next", "prev"):
            target = state.cycle_model(1 if argument == "next" else -1)
            if target is None:
                print("可切换的模型不足两个。")
                return True
            state.set_model(target.provider, target.model_id)
            print(f"{GLYPH['ok']} Model: {target.display}")
            return True

        if not argument:
            current = state.model_ref.display
            picked = _menu(
                state, "选择模型",
                [picker.Item(ref.display, ref.display) for ref in scope],
                default=current if state.model_ref in scope else None,
            )
            if picked in (picker.BACK, picker.ABORT):
                return True
            argument = picked

        result = state.catalog.resolve(argument, scope)
        if isinstance(result, Ambiguous):
            print(f"多个渠道都有 {argument}，请加渠道前缀：")
            for ref in result.candidates:
                print(f"  {ref.display}")
            return True
        if isinstance(result, NotFound):
            if isinstance(state.catalog.resolve(argument), Resolved):
                print(f"{argument} 不在可切换范围：检查 enabled_models。")
            else:
                print(f"没有匹配的可切换模型：{argument}")
            return True
        state.set_model(result.ref.provider, result.ref.model_id)
        print(f"{GLYPH['ok']} Model: {result.ref.display}")
        return True

    if text.split(None, 1)[:1] == ["/knowledge"]:
        _knowledge_command(state, text[len("/knowledge"):].strip())
        return True

    if text.split(None, 1)[:1] == ["/memory"]:
        _memory_command(state, text[len("/memory"):].strip())
        return True

    return False
