"""`/goal`：用户设定完成条件；无参数打开状态面板（继续 / 暂停 / 解除）。"""

from typing import Optional

from ...sessions.goals import STATUS_ACTIVE, STATUS_PAUSED, Goal
from .. import picker
from ..goal import format_status, parse_goal_argument
from ..goal_contract import contract_card_lines
from ..goal_report import format_goal_report
from ..render import sanitize
from ..state import AppState
from ..ui import GLYPH
from .shared import _menu


def goal_usage() -> str:
    return "用法：/goal [--budget N] [--turns N] <可判定的完成条件>；/goal pause|resume|stop|clear|status"


def set_goal_command(state: AppState, argument: str) -> Goal:
    """解析并设定当前会话目标；参数或预算非法时抛 ValueError。"""
    condition, budget, turns = parse_goal_argument(argument, state.settings)
    return state.set_goal(condition, token_budget=budget, max_turns=turns)


def begin_goal_clarification_command(state: AppState, argument: str) -> str:
    """解析 `/goal <初始目标>` 并进入澄清草案阶段，返回初始条件。"""
    condition, budget, turns = parse_goal_argument(argument, state.settings)
    return state.begin_goal_clarification(condition, token_budget=budget, max_turns=turns)


def goal_panel(state: AppState) -> Optional[str]:
    """`/goal` 无参数时的状态面板；返回 'resume'/'start' 供外层触发续跑或首轮。"""
    draft = getattr(state, "goal_contract_draft", None)
    if getattr(state, "goal_clarifying", False) and draft is not None:
        for line in contract_card_lines(draft):
            print(sanitize(line))
        picked = _menu(
            state, "目标契约", [
                picker.Item("approve", "批准并开始"),
                picker.Item("continue", "继续修改"),
                picker.Item("cancel", "取消"),
            ],
            subtitle="Enter 选择 · Esc 继续修改 · 只有显式批准才会开始执行",
        )
        if picked in (picker.BACK, picker.ABORT) or picked == "continue":
            return None
        if picked == "cancel":
            state.cancel_goal_clarification()
            print(f"{GLYPH['ok']} 已取消目标草案")
            return None
        if picked == "approve":
            try:
                state.approve_goal_contract()
            except Exception as exc:
                print(f"{GLYPH['fail']} {exc}")
                return None
            print(f"{GLYPH['ok']} 目标契约已批准")
            return "start"
        return None
    goal = state.goal
    if goal is None:
        print(f"{GLYPH['dot']} 当前没有目标。{goal_usage()}")
        return None
    for line in format_status(goal).splitlines():
        print(sanitize(line))
    choices = []
    if goal.status == STATUS_ACTIVE:
        choices = [
            picker.Item("pause", "暂停目标"),
            picker.Item("stop", "停止目标"),
            picker.Item("clear", "解除目标"),
        ]
    elif goal.status == STATUS_PAUSED:
        if getattr(state, "work_mode", "default") == "plan":
            choices = [picker.Item("stop", "停止目标"), picker.Item("clear", "解除目标")]
        else:
            choices = [
                picker.Item("resume", "继续目标"),
                picker.Item("stop", "停止目标"),
                picker.Item("clear", "解除目标"),
            ]
    else:
        choices = [picker.Item("clear", "解除目标")]
    picked = _menu(
        state, "目标", choices,
        subtitle="Enter 选择 · Esc 返回 · 再次 /goal <条件> 可替换目标",
    )
    if picked in (picker.BACK, picker.ABORT):
        return None
    try:
        if picked == "pause":
            state.pause_goal("user")
            print(f"{GLYPH['ok']} 目标已暂停")
        elif picked == "resume":
            state.resume_goal()
            print(f"{GLYPH['ok']} 目标已继续")
            return "resume"
        elif picked == "stop":
            state.stop_goal("用户停止")
            print(f"{GLYPH['ok']} 目标已停止")
            for line in format_goal_report(state.goal, phase=True).splitlines():
                print(sanitize(line))
        elif picked == "clear":
            state.clear_goal()
            print(f"{GLYPH['ok']} 目标已解除")
    except Exception as exc:
        print(f"{GLYPH['fail']} {exc}")
    return None


def goal_subcommand(state: AppState, name: str) -> Optional[str]:
    """执行 `/goal`/`/work` 共用的控制子命令；resume 返回 'resume' 供外层发起续跑轮。"""
    action = str(name or "").strip().lower()
    if action == "status":
        if state.goal is None:
            print(f"{GLYPH['dot']} 当前没有目标。{goal_usage()}")
        else:
            for line in format_status(state.goal).splitlines():
                print(sanitize(line))
        return None
    if action == "pause":
        if state.goal is None:
            raise ValueError("当前会话没有目标")
        state.pause_goal("user")
        print(f"{GLYPH['ok']} 目标已暂停")
        return None
    if action == "resume":
        if state.goal is None:
            raise ValueError("当前会话没有目标")
        state.resume_goal()
        print(f"{GLYPH['ok']} 目标已继续")
        return "resume"
    if action == "stop":
        state.stop_goal("用户停止")
        print(f"{GLYPH['ok']} 目标已停止")
        for line in format_goal_report(state.goal, phase=True).splitlines():
            print(sanitize(line))
        return None
    if action == "clear":
        state.clear_goal()
        print(f"{GLYPH['ok']} 目标已解除")
        return None
    if action == "approve":
        state.approve_goal_contract()
        print(f"{GLYPH['ok']} 目标契约已批准")
        return "start"
    if action == "cancel":
        state.cancel_goal_clarification()
        print(f"{GLYPH['ok']} 已取消目标草案")
        return None
    raise ValueError(goal_usage())
