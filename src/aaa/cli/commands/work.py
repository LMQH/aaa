"""`/work`：统一管理当前实例的工作模式与任务，子命令与 `/goal` 共用控制能力。"""

from typing import Optional

from ...config.paths import DB_FILE
from ...sessions import work_modes as store
from ...sessions.goals import STATUS_ACTIVE, STATUS_PAUSED
from ...sessions.work_modes import list_for_session
from .. import picker
from ..render import sanitize
from ..state import AppState
from ..ui import GLYPH
from ..work_mode_runtime import notify_work_mode_action, render_work_mode_status
from .goal import format_status, goal_subcommand, goal_usage
from .shared import _menu

WORK_USAGE = "用法：/work [status|pause|resume|stop|clear]"


def _goal_choices(state: AppState):
    goal = state.goal
    if goal is None:
        return []
    items = []
    if goal.status == STATUS_ACTIVE:
        items.append(picker.Item("pause", "暂停任务"))
    elif goal.status == STATUS_PAUSED and getattr(state, "work_mode", "default") != "plan":
        items.append(picker.Item("resume", "继续任务"))
    if goal.status in (STATUS_ACTIVE, STATUS_PAUSED):
        items.append(picker.Item("stop", "停止任务"))
    items.append(picker.Item("clear", "解除任务"))
    return items


def _saved_modes(state: AppState):
    try:
        return [item for item in list_for_session(state.session_id, DB_FILE) if item.mode_id != "goal"]
    except Exception:
        return []


def _print_saved_modes(state: AppState) -> None:
    try:
        saved = [item for item in list_for_session(state.session_id, DB_FILE) if item.mode_id != "goal"]
    except Exception:
        saved = []
    for item in saved:
        elapsed = f"{item.elapsed_ms / 1000:.1f}s" if item.elapsed_ms else "0s"
        print(f"{GLYPH['dot']} 已保存模式 {item.mode_id}：{item.status} · {elapsed}"
              + (" · 模式不可用" if not item.available else ""))
        for line in render_work_mode_status(state, item.mode_id, state.session_id):
            print(f"  {sanitize(line)}")


def _control_saved_mode(state: AppState, mode_id: str, action: str) -> None:
    item = store.load(state.session_id, mode_id, DB_FILE)
    if item is None:
        raise ValueError(f"当前会话没有已保存的工作模式任务：{mode_id}")
    try:
        if action == "pause":
            if store.pause(item, "user", DB_FILE) is None:
                raise ValueError("只有进行中的任务可以暂停")
            notify_work_mode_action(state, mode_id, "pause", state.session_id)
            print(f"{GLYPH['ok']} 已暂停模式任务：{mode_id}")
        elif action == "resume":
            store.resume(item, DB_FILE)
            notify_work_mode_action(state, mode_id, "resume", state.session_id)
            print(f"{GLYPH['ok']} 已继续模式任务：{mode_id}")
        elif action == "stop":
            store.stop(item, "用户停止", DB_FILE)
            notify_work_mode_action(state, mode_id, "stop", state.session_id)
            print(f"{GLYPH['ok']} 已停止模式任务：{mode_id}")
        elif action == "clear":
            notify_work_mode_action(state, mode_id, "clear", state.session_id)
            store.clear(item, DB_FILE)
            print(f"{GLYPH['ok']} 已解除模式任务：{mode_id}")
    except ValueError as exc:
        print(f"{GLYPH['fail']} {exc}")


def work_command(state: AppState, argument: str) -> Optional[str]:
    """执行 `/work`；`resume` 返回 'resume' 供外层发起续跑轮，其余返回 None。"""
    argument = str(argument or "").strip()
    if argument:
        parts = argument.split()
        if len(parts) == 2 and parts[1] in ("pause", "resume", "stop", "clear"):
            _control_saved_mode(state, parts[0], parts[1])
            return None
        try:
            return goal_subcommand(state, parts[0])
        except ValueError as exc:
            print(f"{GLYPH['fail']} {exc}")
            return None
    print(f"{GLYPH['dot']} 当前工作模式：{getattr(state, 'work_mode', 'default')}")
    saved = _saved_modes(state)
    _print_saved_modes(state)
    if state.goal is not None:
        for line in format_status(state.goal).splitlines():
            print(sanitize(line))
    else:
        print(f"{GLYPH['dot']} 当前会话没有任务。{WORK_USAGE}；设定目标请用 {goal_usage().split('；')[0]}")
    choices = _goal_choices(state)
    for item in saved:
        prefix = f"{item.mode_id}:"
        if item.status == store.STATUS_ACTIVE:
            choices.append(picker.Item(prefix + "pause", f"暂停模式任务 {item.mode_id}"))
        elif item.status == store.STATUS_PAUSED:
            choices.append(picker.Item(prefix + "resume", f"继续模式任务 {item.mode_id}"))
        if item.status in (store.STATUS_ACTIVE, store.STATUS_PAUSED):
            choices.append(picker.Item(prefix + "stop", f"停止模式任务 {item.mode_id}"))
        choices.append(picker.Item(prefix + "clear", f"解除模式任务 {item.mode_id}"))
    if not choices:
        return None
    picked = _menu(
        state, "工作", choices,
        subtitle="Enter 选择 · Esc 返回 · /work status 查看详情",
    )
    if picked in (picker.BACK, picker.ABORT):
        return None
    picked = str(picked)
    try:
        if ":" in picked:
            mode_id, action = picked.split(":", 1)
            _control_saved_mode(state, mode_id, action)
            return None
        return goal_subcommand(state, picked)
    except ValueError as exc:
        print(f"{GLYPH['fail']} {exc}")
        return None
