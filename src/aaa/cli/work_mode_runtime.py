"""自定义工作模式运行时调度：在固定生命周期调用 WorkModeRuntime 并应用宿主决策。"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Dict, Optional

from ..config.paths import DB_FILE
from ..extensions.protocol import WorkModeContext, WorkModeDecision, WorkModeRuntime
from ..sessions import work_modes as store
from ..sessions.work_modes import WorkModeState
from .goal import format_turn_transcript


def _runtime(state, mode_id: str) -> Optional[WorkModeRuntime]:
    getter = getattr(state, "work_mode_spec", None)
    spec = getter(mode_id) if callable(getter) else None
    runtime = getattr(spec, "runtime", None) if spec is not None else None
    return runtime if isinstance(runtime, WorkModeRuntime) else None


def _state(session_id: str, mode_id: str, db_file: Path) -> WorkModeState:
    existing = store.load(session_id, mode_id, db_file)
    if existing is not None:
        return existing
    return WorkModeState(session_id=session_id, mode_id=mode_id, status=store.STATUS_ACTIVE)


def _context(
    mode_id: str, session_id: str, item: WorkModeState, *,
    user_text: str = "", transcript: str = "", summary: Optional[Dict] = None,
) -> WorkModeContext:
    log = tuple((summary or {}).get("tool_log") or ())
    return WorkModeContext(
        mode_id=mode_id,
        session_id=session_id,
        user_text=user_text,
        transcript=transcript,
        state=dict(item.data),
        tool_log=log,
    )


def _invoke(runtime: Optional[WorkModeRuntime], hook: str, context: WorkModeContext):
    if runtime is None:
        return None, None
    callback = getattr(runtime, hook, None)
    if callback is None:
        return None, None
    try:
        return callback(context), None
    except Exception as exc:  # 模式回调异常不能打断主流程，按暂停处理
        return None, f"{hook} 异常：{exc}"


def _persist_decision(
    existing: WorkModeState, decision: Optional[WorkModeDecision], mode_id: str, db_file: Path,
    *, hook_error: Optional[str] = None, default_notice: Optional[str] = None,
) -> Optional[Dict]:
    if hook_error:
        updated = replace(
            existing, status=store.STATUS_PAUSED, run_authorized=False,
            pause_reason=hook_error, blockers=(hook_error,),
        )
        store.save(updated, db_file)
        return {"state": updated, "notice": f"工作模式 {mode_id} 已暂停：{hook_error}", "next": None}
    if decision is None:
        return None
    if not isinstance(decision, WorkModeDecision):
        decision = WorkModeDecision("pause", reason="生命周期回调返回类型非法")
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
        return {"state": updated, "notice": default_notice, "next": prompt}
    if action in ("needs_user", "blocked", "pause", "request_approval", "request_stage"):
        blockers = tuple(decision.blockers) or (
            (decision.reason or action,) if action in ("needs_user", "blocked") else ()
        )
        updated = replace(
            existing, status=store.STATUS_PAUSED, data=data, run_authorized=False,
            blockers=blockers, pause_reason=decision.reason or action,
        )
        store.save(updated, db_file)
        return {
            "state": updated,
            "notice": default_notice or f"工作模式 {mode_id} 已暂停：{decision.reason or action}",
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
            "notice": default_notice or f"工作模式 {mode_id} 已完成：{decision.reason or '任务完成'}",
            "next": None,
        }
    return None


def advance_work_mode_runtime(
    state, session_id: str, summary: Dict, user_text: str = "", *,
    db_file: Path = DB_FILE,
) -> Optional[Dict]:
    """对当前自定义带状态模式按回合末生命周期调用运行时回调。"""
    mode_id = str(getattr(state, "work_mode", "default") or "default")
    runtime = _runtime(state, mode_id)
    if mode_id in ("default", "plan", "goal") or runtime is None:
        return None
    existing = _state(session_id, mode_id, db_file)
    if existing.status != store.STATUS_ACTIVE:
        return {"state": existing, "notice": None, "next": None}
    transcript = format_turn_transcript(summary, user_text)
    context = _context(mode_id, session_id, existing, user_text=user_text,
                       transcript=transcript, summary=summary)
    decision, error = None, None
    hook_used = "after_turn"
    if user_text and runtime.on_user_message is not None:
        hook_used = "on_user_message"
        decision, error = _invoke(runtime, hook_used, context)
        if decision is None and error is None and runtime.after_turn is not None:
            hook_used = "after_turn"
            decision, error = _invoke(runtime, hook_used, context)
    else:
        decision, error = _invoke(runtime, "after_turn", context)
    if error is None and runtime.judge_prompt:
        judged = _declarative_judge(state, runtime, transcript)
        if judged is not None:
            if decision is not None and decision.state_patch:
                judged = replace(judged, state_patch={**decision.state_patch, **judged.state_patch})
            decision = judged
    result = _persist_decision(existing, decision, mode_id, db_file, hook_error=error)
    if result is None:
        return None
    # 完成/暂停的收尾回调：读取最新状态，仍由宿主落库。
    latest = result["state"]
    if latest.status == store.STATUS_COMPLETED and runtime.on_finish is not None:
        finish, finish_error = _invoke(runtime, "on_finish", _context(
            mode_id, session_id, latest, user_text=user_text, transcript=transcript,
        ))
        if finish is not None and not finish_error and finish.state_patch:
            updated = replace(latest, data={**latest.data, **finish.state_patch})
            store.save(updated, db_file)
            result["state"] = updated
    elif latest.status == store.STATUS_PAUSED and runtime.on_pause is not None:
        _invoke(runtime, "on_pause", _context(
            mode_id, session_id, latest, user_text=user_text, transcript=transcript,
        ))
    return result


def _declarative_judge(state, runtime: WorkModeRuntime, transcript: str):
    """声明式模式的判定提示词交给宿主 judge 模型执行。"""
    if not callable(getattr(state, "resolved_judge_target", None)):
        return WorkModeDecision("pause", reason="声明式判定需要配置 judge 模型类型")
    try:
        from ..sessions.goals import Goal
        from .goal import judge_goal

        probe = Goal(condition=runtime.judge_prompt, token_budget=1, max_turns=1)
        verdict, reason = judge_goal(state, probe, transcript)
    except Exception as exc:
        return WorkModeDecision("pause", reason=f"声明式判定失败：{exc}")
    prompt = runtime.continuation_prompt or "继续推进当前工作模式任务。"
    if verdict == "met":
        return WorkModeDecision("complete", reason=reason or "目标达成")
    if verdict == "continue":
        return WorkModeDecision("continue", reason=reason or "继续推进", prompt=prompt)
    if verdict == "needs_user":
        return WorkModeDecision("needs_user", reason=reason or "需要用户输入")
    if verdict == "blocked":
        return WorkModeDecision("blocked", reason=reason or "当前条件无法继续")
    return WorkModeDecision("pause", reason=reason or "判定器不可用")


def notify_work_mode_switch(
    state, previous: str, target: str, session_id: str, *, db_file: Path = DB_FILE,
) -> None:
    """模式切换时依次触发旧模式 on_switch 与新模式 on_entry。"""
    prev_runtime = _runtime(state, previous)
    if prev_runtime is not None and previous not in ("default", "plan", "goal"):
        existing = store.load(session_id, previous, db_file)
        if existing is not None:
            decision, error = _invoke(prev_runtime, "on_switch",
                                      _context(previous, session_id, existing))
            if error is None and decision is not None and decision.state_patch:
                store.save(replace(existing, data={**existing.data, **decision.state_patch}), db_file)
            elif error is not None:
                store.save(replace(existing, pause_reason=error), db_file)
    target_runtime = _runtime(state, target)
    if target_runtime is not None and target not in ("default", "plan", "goal"):
        existing = _state(session_id, target, db_file)
        decision, error = _invoke(target_runtime, "on_entry", _context(target, session_id, existing))
        if decision is not None or error is not None:
            _persist_decision(existing, decision, target, db_file, hook_error=error)
        else:
            store.save(existing, db_file)


def notify_work_mode_action(
    state, mode_id: str, action: str, session_id: str, *, db_file: Path = DB_FILE,
) -> None:
    """暂停/恢复等工作模式控制动作触发对应生命周期回调。"""
    hook = {"pause": "on_pause", "resume": "on_resume", "stop": "on_finish", "clear": "on_finish"}.get(action)
    runtime = _runtime(state, mode_id)
    if hook is None or runtime is None or mode_id in ("default", "plan", "goal"):
        return
    existing = store.load(session_id, mode_id, db_file)
    if existing is None:
        return
    decision, error = _invoke(runtime, hook, _context(mode_id, session_id, existing))
    if error is not None:
        store.save(replace(existing, pause_reason=error), db_file)
    elif decision is not None and decision.state_patch:
        store.save(replace(existing, data={**existing.data, **decision.state_patch}), db_file)


def render_work_mode_status(state, mode_id: str, session_id: str, *, db_file: Path = DB_FILE):
    """调用模式声明的状态展示回调。"""
    runtime = _runtime(state, mode_id)
    if runtime is None or runtime.render_status is None:
        return []
    existing = store.load(session_id, mode_id, db_file)
    if existing is None:
        return []
    try:
        lines = runtime.render_status(_context(mode_id, session_id, existing))
        return [str(line) for line in (lines or [])]
    except Exception:
        return []
