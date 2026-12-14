"""`/goal`：用户设定完成条件；无参数打开状态面板（继续 / 暂停 / 解除）。"""

from typing import Optional

from ...sessions.goals import STATUS_ACTIVE, STATUS_PAUSED, Goal
from .. import picker
from ..goal import format_status, parse_goal_argument
from ..render import sanitize
from ..state import AppState
from ..ui import GLYPH
from .shared import _menu


def goal_usage() -> str:
    return "用法：/goal [--budget N] [--turns N] <可判定的完成条件>"


def set_goal_command(state: AppState, argument: str) -> Goal:
    """解析并设定当前会话目标；参数或预算非法时抛 ValueError。"""
    condition, budget, turns = parse_goal_argument(argument, state.settings)
    return state.set_goal(condition, token_budget=budget, max_turns=turns)


def goal_panel(state: AppState) -> Optional[str]:
    """`/goal` 无参数时的状态面板；返回 'resume' 表示用户在面板里继续了目标。"""
    goal = state.goal
    if goal is None:
        print(f"{GLYPH['dot']} 当前没有目标。{goal_usage()}")
        return None
    for line in format_status(goal).splitlines():
        print(sanitize(line))
    choices = []
    if goal.status == STATUS_ACTIVE:
        choices = [picker.Item("pause", "暂停目标"), picker.Item("clear", "解除目标")]
    elif goal.status == STATUS_PAUSED:
        if getattr(state, "collaboration_mode", "default") == "plan":
            choices = [picker.Item("clear", "解除目标")]
        else:
            choices = [picker.Item("resume", "继续目标"), picker.Item("clear", "解除目标")]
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
        elif picked == "clear":
            state.clear_goal()
            print(f"{GLYPH['ok']} 目标已解除")
    except Exception as exc:
        print(f"{GLYPH['fail']} {exc}")
    return None
