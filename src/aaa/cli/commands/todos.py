"""`/todos`：按阶段展示会话任务清单。"""

from typing import Dict, List

from ...todo_contract import normalize
from ..state import AppState
from ..ui import emit


def _todos_command(state: AppState) -> None:
    """按阶段展示完整任务清单；编号沿用全局编号。"""
    try:
        data = state.runnable.get_session_state(session_id=state.session_id)
    except Exception:
        # 新会话尚未产生任何轮次时，Agno 库里还没有该 session 记录，会抛 "Session not found"。
        data = None
    todos = normalize((data or {}).get("todos"))
    if not todos:
        emit(state, "暂无任务清单（会话开始后，模型规划的任务会显示在这里）", "class:picker.description")
        return
    done = sum(1 for item in todos if item.get("status") == "completed")
    emit(state, f"TODO {done}/{len(todos)}", "bold")
    order: List[str] = []
    grouped: Dict[str, List] = {}
    for number, item in enumerate(todos, 1):
        phase = item.get("phase") or "任务"
        if phase not in grouped:
            order.append(phase)
            grouped[phase] = []
        grouped[phase].append((number, item))
    marks = {"completed": "[x]", "in_progress": "[>]"}
    styles = {
        "completed": "class:todo.completed",
        "in_progress": "class:todo.in_progress",
        "pending": "class:todo.pending",
    }
    for phase in order:
        items = grouped[phase]
        count_done = sum(1 for _, item in items if item.get("status") == "completed")
        emit(state, f"  {phase} {count_done}/{len(items)}", "class:table.header")
        for number, item in items:
            status = item.get("status")
            mark = marks.get(status, "[ ]")
            emit(state, f"    {mark} {number}. {item.get('text', '')}", styles.get(status, ""))
