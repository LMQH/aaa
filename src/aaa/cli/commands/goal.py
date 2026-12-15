"""`/goal`：用户设定完成条件；无参数打开状态面板（继续 / 暂停 / 解除）。"""

from typing import Optional

from ...sessions.goals import STATUS_ACTIVE, STATUS_PAUSED, Goal
from .. import picker
from ..goal import format_status, parse_goal_argument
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
    raise ValueError(goal_usage())
