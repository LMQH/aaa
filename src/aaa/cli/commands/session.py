"""`/session`：会话切换、搜索、改名与删除。"""

from pathlib import Path

from agno.db.base import SessionType
from agno.session import AgentSession

from ...config.paths import DB_FILE
from ...sessions import index
from ...sessions.query import find_session, list_sessions, session_label
from .. import picker
from ..render import sanitize
from ..state import AppState
from ..ui import GLYPH
from .shared import _ask_value, _confirm, _menu


def _open_session(state: AppState, session: AgentSession) -> None:
    state.select_session(session)
    print(f"{GLYPH['ok']} Switched to session {state.session_id}")


def _session_menu(state: AppState) -> None:
    """会话操作入口：Esc 逐级返回，Ctrl-C 放弃整个命令。"""
    actions = [
        picker.Item("switch", "切换会话…"),
        picker.Item("search", "搜索会话…"),
        picker.Item("rename", "重命名当前会话…"),
        picker.Item("delete", "删除会话…"),
        picker.Item("results", "查看后台委派结果"),
    ]
    while True:
        action = _menu(state, "会话操作", actions, subtitle="Esc 返回输入")
        if action in (picker.BACK, picker.ABORT):
            return
        if action == "results":
            _show_delegation_results(state, "")
            return
        if action == "switch":
            sessions = list_sessions(state.runnable, limit=int(state.settings.get("sessions.list_limit")))
            if not sessions:
                print("暂无会话。")
                return
            picked = _menu(
                state, "选择会话",
                [picker.Item(s, session_label(s)) for s in sessions],
                subtitle="Esc 返回会话操作",
            )
            if picked is picker.BACK:
                continue
            if picked is picker.ABORT:
                return
            _open_session(state, picked)
            return
        if action == "search":
            keyword = _ask_value(state, "搜索关键字", hint="Enter 搜索 · Esc 返回会话操作")
            if keyword is picker.BACK:
                continue
            if keyword is picker.ABORT or not keyword.strip():
                return
            matches = [
                s for s in list_sessions(
                    state.runnable, limit=int(state.settings.get("sessions.search_limit"))
                )
                if keyword.strip().lower() in (s.session_data or {}).get("session_name", "").lower()
                or keyword.strip().lower() in s.session_id.lower()
            ]
            if not matches:
                print("没有匹配的会话。")
                continue
            picked = _menu(
                state, "选择会话",
                [picker.Item(s, session_label(s)) for s in matches],
                subtitle="Esc 返回会话操作",
            )
            if picked is picker.BACK:
                continue
            if picked is picker.ABORT:
                return
            _open_session(state, picked)
            return
        if action == "rename":
            title = _ask_value(state, "新标题", hint="Enter 确认 · Esc 返回会话操作")
            if title is picker.BACK:
                continue
            if title is picker.ABORT or not title.strip():
                return
            state.runnable.db.rename_session(state.session_id, SessionType.AGENT, title.strip())
            print(f"{GLYPH['ok']} 已改名：{title.strip()}")
            return
        if action == "delete":
            sessions = list_sessions(state.runnable, limit=int(state.settings.get("sessions.list_limit")))
            targets = [s for s in sessions if s.session_id != state.session_id]
            if not targets:
                print("没有可删除的会话（当前会话不能删除；先 /session 切走或 /new）。")
                return
            picked = _menu(
                state, "选择要删除的会话",
                [picker.Item(s, session_label(s)) for s in targets],
                subtitle="Esc 返回会话操作",
            )
            if picked is picker.BACK:
                continue
            if picked is picker.ABORT:
                return
            answer = _confirm(state, f"删除会话 {session_label(picked)}？此操作不可恢复。")
            if answer is not True:
                continue
            state.runnable.db.delete_session(session_id=picked.session_id)
            index.forget(DB_FILE, str(Path.cwd()), picked.session_id)
            print(f"{GLYPH['ok']} 已删除 {picked.session_id}")
            return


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


def _session_command(state: AppState, argument: str) -> None:
    """/session <子命令|id>：切换会话或查看后台结果。"""
    parts = argument.split(None, 1)
    sub = parts[0] if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""
    if sub == "results":
        _show_delegation_results(state, rest)
        return

    if sub == "rename":
        if not rest:
            print("用法：/session rename <新标题>")
            return
        state.runnable.db.rename_session(state.session_id, SessionType.AGENT, rest)
        print(f"{GLYPH['ok']} 已改名：{rest}")
        return

    if sub == "delete":
        target = find_session(state.runnable, rest, state.settings)
        if target is None:
            print(f"会话不存在：{rest}")
            return
        if target.session_id == state.session_id:
            print("当前会话不能删除；先 /session 切走或 /new。")
            return
        if _confirm(state, f"删除会话 {session_label(target)}？此操作不可恢复。") is not True:
            return
        state.runnable.db.delete_session(session_id=target.session_id)
        index.forget(DB_FILE, str(Path.cwd()), target.session_id)
        print(f"{GLYPH['ok']} 已删除 {target.session_id}")
        return

    if sub == "search":
        if not rest:
            print("用法：/session search <关键字>")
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
            state, "选择会话",
            [picker.Item(s, session_label(s)) for s in matches],
            subtitle="Esc 取消",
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
