"""`/session`：直达可筛选会话切换，子命令支持重命名、删除与查看后台委派结果。"""

from agno.db.base import SessionType
from agno.session import AgentSession

from ...config.instances import (
    SESSION_BUSY_MESSAGE,
    SessionBusyError,
    acquire_session_writer,
    release_lock,
)
from ...config.paths import DB_FILE, HOME_DIR
from ...sessions import goal_roles, index
from ...sessions import goals as goal_store
from ...sessions import roles as session_roles
from ...sessions.query import find_session, list_sessions, session_label
from .. import picker
from ..render import sanitize
from ..state import AppState
from ..ui import GLYPH, clear_terminal
from .shared import _ask_value, _confirm, _menu


def _open_session(state: AppState, session: AgentSession) -> None:
    state.select_session(session)
    clear_terminal()
    print(f"{GLYPH['ok']} 已切换会话：{state.session_id}")


def _list_limit(state: AppState) -> int:
    settings = getattr(state, "settings", None)
    return int(settings.get("sessions.list_limit")) if settings is not None else 20


def _current_session_name(state: AppState) -> str:
    try:
        sessions = list_sessions(state.runnable, limit=_list_limit(state))
    except Exception:
        return ""
    for session in sessions:
        if session.session_id == state.session_id:
            return str((session.session_data or {}).get("session_name") or "").strip()
    return ""


def _session_menu(state: AppState) -> None:
    """直接进入可筛选会话列表，Enter 一步切换。"""
    sessions = list_sessions(state.runnable, limit=_list_limit(state))
    if not sessions:
        print("暂无历史会话。")
        return
    items = [
        picker.Item(
            s,
            session_label(s),
            "当前会话" if s.session_id == state.session_id else "",
        )
        for s in sessions
    ]
    current = next((s for s in sessions if s.session_id == state.session_id), None)
    picked = _menu(
        state,
        "切换会话",
        items,
        default=current,
        subtitle="子命令：/session rename · /session delete · /session results",
    )
    if picked in (picker.BACK, picker.ABORT):
        return
    if picked.session_id == state.session_id:
        print(f"{GLYPH['dot']} 已在当前会话：{state.session_id}")
        return
    _open_session(state, picked)


def _show_delegation_results(state: AppState, batch_id: str) -> None:
    background = state.background_delegation
    runs = background.results(state.delegation_owner, batch_id or None) if background else []
    if not runs:
        print("本会话没有匹配的后台委派结果。")
        return
    for run in runs:
        metadata = run.metadata
        status = {"COMPLETED": "已完成", "ERROR": "失败", "CANCELLED": "已取消"}
        label = status[getattr(run.status, "value", run.status)]
        print(sanitize(f"{metadata['batch_id']}/{metadata['index'] + 1} {metadata['ref']} · {label}"))
        if batch_id and run.content is not None:
            print(sanitize(str(run.content)))


def _rename_interactive(state: AppState) -> None:
    title = _ask_value(
        state,
        "重命名当前会话",
        default=_current_session_name(state),
        hint="Enter 保存 · Esc 取消",
    )
    if title in (picker.BACK, picker.ABORT) or not str(title or "").strip():
        return
    cleaned = str(title).strip()
    state.runnable.db.rename_session(state.session_id, SessionType.AGENT, cleaned)
    print(f"{GLYPH['ok']} 已改名：{cleaned}")


def _delete_interactive(state: AppState) -> None:
    sessions = list_sessions(state.runnable, limit=_list_limit(state))
    targets = [s for s in sessions if s.session_id != state.session_id]
    if not targets:
        print("没有可删除的会话（当前会话不能删除；先 /session 切走或 /new）。")
        return
    picked = _menu(
        state,
        "选择要删除的会话",
        [picker.Item(s, session_label(s)) for s in targets],
        subtitle="Enter 选择删除目标 · Esc 取消",
    )
    if picked in (picker.BACK, picker.ABORT):
        return
    if _confirm(state, f"删除会话 {session_label(picked)}？此操作不可恢复。") is not True:
        return
    _delete_session(state, picked.session_id)


def _delete_session(state: AppState, session_id: str) -> None:
    handle = acquire_session_writer(HOME_DIR, session_id)
    if handle is None:
        raise SessionBusyError(SESSION_BUSY_MESSAGE)
    try:
        state.runnable.db.delete_session(session_id=session_id)
        index.forget(DB_FILE, None, session_id)
        goal_store.delete(session_id, DB_FILE)
        goal_roles.delete(session_id, DB_FILE)
        session_roles.delete(session_id, DB_FILE)
    finally:
        release_lock(handle)
    print(f"{GLYPH['ok']} 已删除会话：{session_id}")


def _session_command(state: AppState, argument: str) -> None:
    """/session <子命令|id>：切换会话、重命名、删除或查看后台结果。"""
    parts = argument.split(None, 1)
    sub = parts[0] if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""
    if sub == "results":
        _show_delegation_results(state, rest)
        return

    if sub == "rename":
        if not rest:
            _rename_interactive(state)
            return
        state.runnable.db.rename_session(state.session_id, SessionType.AGENT, rest)
        print(f"{GLYPH['ok']} 已改名：{rest}")
        return

    if sub == "delete":
        if not rest:
            _delete_interactive(state)
            return
        target = find_session(state.runnable, rest, state.settings)
        if target is None:
            print(f"会话不存在：{rest}")
            return
        if target.session_id == state.session_id:
            print("当前会话不能删除；先 /session 切走或 /new。")
            return
        if _confirm(state, f"删除会话 {session_label(target)}？此操作不可恢复。") is not True:
            return
        _delete_session(state, target.session_id)
        return

    if sub == "search":
        if not rest:
            _session_menu(state)
            return
        keyword = rest.lower()
        matches = [
            s for s in list_sessions(state.runnable, limit=int(state.settings.get("sessions.search_limit")))
            if keyword in (s.session_data or {}).get("session_name", "").lower()
            or keyword in s.session_id.lower()
        ]
        if not matches:
            print("没有匹配的会话。")
            return
        picked = _menu(
            state,
            "切换会话",
            [picker.Item(s, session_label(s)) for s in matches],
            subtitle="Enter 切换 · Esc 取消",
        )
        if picked not in (picker.BACK, picker.ABORT):
            _open_session(state, picked)
        return

    # 默认：按 id 或前缀打开对话。
    target = find_session(state.runnable, argument, state.settings)
    if target is None:
        print(f"会话不存在：{argument}")
        return
    _open_session(state, target)
