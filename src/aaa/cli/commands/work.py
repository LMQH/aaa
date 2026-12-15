"""`/work`：统一管理当前实例的工作模式与任务，子命令与 `/goal` 共用控制能力。"""

from dataclasses import replace
from typing import Optional

from ...config.paths import DB_FILE
from ...sessions import work_modes as store
from ...sessions.goals import STATUS_ACTIVE, STATUS_PAUSED
from ...sessions.work_modes import list_for_session
from .. import picker
from ..render import sanitize
from ..state import AppState
from ..ui import GLYPH
from ..work_mode_runtime import (
    notify_work_mode_action,
    render_work_mode_status,
    work_mode_matches,
)
from .goal import format_status, goal_subcommand, goal_usage
from .shared import _menu

WORK_USAGE = "用法：/work [模式名] status|pause|resume|stop|clear"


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


def _available(state, item) -> bool:
    spec = state.work_mode_spec(item.mode_id)
    return bool(item.available and spec and spec.runtime and work_mode_matches(state, item))


def _show_saved(state, item) -> None:
    available = _available(state, item)
    print(f"{GLYPH['dot']} 已保存模式 {item.mode_id}：{item.status}"
          + (" · 模式不可用或定义已变化" if not available else ""))
    if item.pause_reason:
        print(f"  {sanitize(item.pause_reason)}")
    if available:
        for line in render_work_mode_status(state, item.mode_id, state.session_id, db_file=DB_FILE):
            print(f"  {sanitize(line)}")


def _resume_saved(state, item, *, review: bool) -> Optional[str]:
    mode_id = item.mode_id
    if item.status != STATUS_PAUSED or not _available(state, item):
        raise ValueError("只能继续已暂停且可用的模式任务")
    draft = item.data.get("_pending_contract")
    if draft:
        if not review:
            raise ValueError("契约尚未批准，请打开 /work 审阅契约")
        print(sanitize(draft))
        picked = _menu(state, f"{mode_id} 工作契约", [
            picker.Item("approve", "批准并开始"),
            picker.Item("back", "暂不批准"),
        ], subtitle="Esc 保留草案 · 只有显式批准才会开始执行")
        if picked != "approve":
            return None
    elif review:
        raise ValueError("当前没有待批准的契约")
    if item.blockers:
        raise ValueError(f"仍有未解除的阻塞条件：{sanitize(item.blockers[0])}")
    if state.work_mode != mode_id:
        state.set_work_mode(mode_id)
    latest = store.load(state.session_id, mode_id, DB_FILE)
    if (not latest or latest.status != STATUS_PAUSED or not _available(state, latest)
            or latest.data.get("_pending_contract") != draft or latest.created_at != item.created_at):
        raise ValueError("任务或契约已变化，请重新打开 /work")
    if draft:
        data = dict(latest.data)
        data["_approved_contract"] = data.pop("_pending_contract")
        latest = replace(latest, data=data)
    store.resume(latest, DB_FILE)
    result = notify_work_mode_action(state, mode_id, "resume", state.session_id, db_file=DB_FILE)
    if result and result.get("notice"):
        print(sanitize(result["notice"]))
    current = store.load(state.session_id, mode_id, DB_FILE)
    if not current or current.status != STATUS_ACTIVE or not current.run_authorized or current.blockers:
        return None
    prompt = (result or {}).get("next") or state.work_mode_spec(mode_id).runtime.continuation_prompt
    if draft:
        print(f"{GLYPH['ok']} 模式契约已批准：{mode_id}")
        return draft
    print(f"{GLYPH['ok']} 已继续模式任务：{mode_id}")
    return prompt or f"继续按工作模式 {mode_id} 推进当前任务。"


def _control(state, mode_id: str, action: str) -> Optional[str]:
    if mode_id == "goal":
        return goal_subcommand(state, action)
    item = store.load(state.session_id, mode_id, DB_FILE)
    if item is None:
        raise ValueError(f"当前会话没有已保存的工作模式任务：{mode_id}")
    if action == "status":
        _show_saved(state, item)
        return None
    if action in ("resume", "review"):
        return _resume_saved(state, item, review=action == "review")
    if action == "pause":
        if store.pause(item, "user", DB_FILE) is None:
            raise ValueError("只有进行中的任务可以暂停")
    elif action == "stop":
        if item.status not in (STATUS_ACTIVE, STATUS_PAUSED):
            raise ValueError("任务已经结束")
        store.stop(item, "用户停止", DB_FILE)
    if _available(state, item):
        notify_work_mode_action(state, mode_id, action, state.session_id, db_file=DB_FILE)
    if action == "clear":
        store.clear(item, DB_FILE)
    label = {"pause": "暂停", "stop": "停止", "clear": "解除"}[action]
    print(f"{GLYPH['ok']} 已{label}模式任务：{mode_id}")
    return None


def work_command(state: AppState, argument: str) -> Optional[str]:
    """返回目标的 resume 标识或自定义模式的实际续跑指令，均由交互控制器发起。"""
    parts = argument.split()
    try:
        if parts:
            if len(parts) > 2 or parts[-1] not in ("status", "pause", "resume", "stop", "clear"):
                raise ValueError(WORK_USAGE)
            current = state.work_mode_spec(state.work_mode)
            mode_id = parts[0] if len(parts) == 2 else (
                state.work_mode if current and current.runtime else "goal"
            )
            return _control(state, mode_id, parts[-1])
        print(f"{GLYPH['dot']} 当前工作模式：{state.work_mode}")
        choices = _goal_choices(state)
        if state.goal is not None:
            print(sanitize(format_status(state.goal)))
        for item in list_for_session(state.session_id, DB_FILE):
            if item.mode_id == "goal":
                continue
            _show_saved(state, item)
            prefix = f"{item.mode_id}:"
            if item.status == STATUS_ACTIVE:
                choices.append(picker.Item(prefix + "pause", f"暂停模式任务 {item.mode_id}"))
            elif item.status == STATUS_PAUSED and _available(state, item):
                if item.data.get("_pending_contract"):
                    choices.append(picker.Item(prefix + "review", f"审阅契约 {item.mode_id}"))
                else:
                    choices.append(picker.Item(prefix + "resume", f"继续模式任务 {item.mode_id}"))
            if item.status in (STATUS_ACTIVE, STATUS_PAUSED):
                choices.append(picker.Item(prefix + "stop", f"停止模式任务 {item.mode_id}"))
            choices.append(picker.Item(prefix + "clear", f"解除模式任务 {item.mode_id}"))
        if not choices:
            print(f"{GLYPH['dot']} 当前会话没有任务。{WORK_USAGE}；设定目标请用 {goal_usage().split('；')[0]}")
            return None
        picked = _menu(state, "工作", choices, subtitle="Enter 选择 · Esc 返回 · /work status 查看详情")
        if picked in (picker.BACK, picker.ABORT):
            return None
        mode_id, _, action = str(picked).rpartition(":")
        return _control(state, mode_id or "goal", action)
    except ValueError as exc:
        print(f"{GLYPH['fail']} {exc}")
        return None
