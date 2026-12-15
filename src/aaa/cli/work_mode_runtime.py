"""自定义工作模式运行时调度：在回合结束后调用 WorkModeRuntime 并应用宿主决策。"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Dict, Optional

from ..config.paths import DB_FILE
from ..extensions.protocol import WorkModeContext, WorkModeDecision, WorkModeRuntime
from ..sessions import work_modes as store
from ..sessions.work_modes import WorkModeState
from .goal import format_turn_transcript


def advance_work_mode_runtime(
    state, session_id: str, summary: Dict, user_text: str = "", *,
    db_file: Path = DB_FILE,
) -> Optional[Dict]:
    """对当前自定义带状态模式调用 after_turn 回调；返回结果供 UI 线程展示。"""
    mode_id = str(getattr(state, "work_mode", "default") or "default")
    if mode_id in ("default", "plan", "goal"):
        return None
    spec = state.work_mode_spec(mode_id) if hasattr(state, "work_mode_spec") else None
    runtime = getattr(spec, "runtime", None) if spec is not None else None
    if not isinstance(runtime, WorkModeRuntime):
        return None
    existing = store.load(session_id, mode_id, db_file)
    if existing is None:
        existing = WorkModeState(session_id=session_id, mode_id=mode_id, status=store.STATUS_ACTIVE)
    if existing.status != store.STATUS_ACTIVE:
        return {"state": existing, "notice": None, "next": None}
    context = WorkModeContext(
        mode_id=mode_id,
        session_id=session_id,
        user_text=user_text,
        transcript=format_turn_transcript(summary, user_text),
        state=dict(existing.data),
        tool_log=tuple(summary.get("tool_log") or ()),
    )
    try:
        decision = runtime.after_turn(context) if runtime.after_turn is not None else None
    except Exception as exc:
        decision = WorkModeDecision("pause", reason=f"after_turn 异常：{exc}")
    if decision is None:
        return None
    if not isinstance(decision, WorkModeDecision):
        decision = WorkModeDecision("pause", reason="after_turn 返回类型非法")
    data = {**existing.data, **(decision.state_patch or {})}
    action = decision.action
    if action == "continue" and decision.blockers:
        action = "needs_user"
    if action == "continue":
        prompt = decision.prompt or (
            f"继续按工作模式 {mode_id} 推进当前任务。\n"
            f"原因：{decision.reason or '模式要求继续'}"
        )
        updated = replace(
            existing, status=store.STATUS_ACTIVE, data=data, run_authorized=True,
            blockers=tuple(decision.blockers), pause_reason="",
        )
        store.save(updated, db_file)
        return {"state": updated, "notice": None, "next": prompt}
    if action in ("needs_user", "blocked", "pause", "request_approval", "request_stage"):
        blockers = tuple(decision.blockers) or ((decision.reason or action,) if action in ("needs_user", "blocked") else ())
        updated = replace(
            existing, status=store.STATUS_PAUSED, data=data, run_authorized=False,
            blockers=blockers, pause_reason=decision.reason or action,
        )
        store.save(updated, db_file)
        return {
            "state": updated,
            "notice": f"工作模式 {mode_id} 已暂停：{decision.reason or action}",
            "next": None,
        }
    if action == "complete":
        updated = replace(
            existing, status=store.STATUS_COMPLETED, data=data, run_authorized=False,
            blockers=(), pause_reason="",
        )
        store.save(updated, db_file)
        return {
            "state": updated,
            "notice": f"工作模式 {mode_id} 已完成：{decision.reason or '任务完成'}",
            "next": None,
        }
    return None
