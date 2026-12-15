"""目标契约的会话级存储：通过工作模式状态存储保存为 `mode_id=goal`。

旧 `aaa_session_goal` 表不再使用；新状态存于 `aaa_session_work_mode`，
按 `(agent_id, session_id, mode_id)` 隔离。保留 `Goal` 与 `goal_store` API
供会话、CLI 与测试使用；一个会话至多一条当前目标记录。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Optional, Tuple

from ..config.paths import DB_FILE
from . import work_modes as work_mode_store

STATUS_ACTIVE = "active"
STATUS_PAUSED = "paused"
STATUS_COMPLETED = "completed"
STATUS_STOPPED = "stopped"
STATUSES = (STATUS_ACTIVE, STATUS_PAUSED, STATUS_COMPLETED, STATUS_STOPPED)

# 暂停原因：needs_user 在用户下一条消息自动恢复；其余需用户显式继续。
PAUSE_NEEDS_USER = "needs_user"
PAUSE_USER = "user"
PAUSE_RESTORE = "restore"
PAUSE_PLAN = "plan"
PAUSE_SWITCH = "switch"
PAUSE_NO_PROGRESS = "no_progress"
PAUSE_JUDGE_ERROR = "judge_error"
PAUSE_FAILURE = "failure"
PAUSE_BLOCKED = "blocked"
PAUSE_LIMIT = "limit"

GOAL_MODE_ID = "goal"

# 同一实例内，工作线程的末次核对与写回不能被 UI 的暂停/停止/解除拆开。
control_lock = work_mode_store.control_lock


@dataclass(frozen=True)
class Goal:
    """一条会话目标：可判定的完成条件、预算与最近一次判定。"""

    condition: str
    token_budget: int
    max_turns: int
    status: str = STATUS_ACTIVE
    tokens_used: int = 0
    elapsed_ms: int = 0
    turns: int = 0
    turns_total: int = 0
    failures: int = 0
    idle_turns: int = 0
    last_verdict: str = ""
    last_reason: str = ""
    stop_reason: str = ""
    pause_kind: str = ""
    evidence: str = ""
    acceptance: Tuple[dict, ...] = ()
    resume_run_id: str = ""
    created_at: float = field(default_factory=time.time)
    updated_at: float = 0.0

    def __post_init__(self) -> None:
        if self.status not in STATUSES:
            raise ValueError(f"非法目标状态：{self.status}")
        if not self.condition.strip():
            raise ValueError("目标条件不能为空")
        if self.token_budget <= 0:
            raise ValueError("token 预算必须为正整数")
        if self.max_turns <= 0:
            raise ValueError("轮次上限必须为正整数")

    @property
    def remaining_tokens(self) -> int:
        return max(0, self.token_budget - self.tokens_used)

    def injection(self) -> str:
        """注入系统提示词的内容；已完成/已停止的目标不再注入。"""
        if self.status not in (STATUS_ACTIVE, STATUS_PAUSED):
            return ""
        return f"<condition>\n{self.condition}\n</condition>"


def _encode(goal: Goal, session_id: str):
    data = {
        "condition": goal.condition,
        "token_budget": goal.token_budget,
        "max_turns": goal.max_turns,
        "tokens_used": goal.tokens_used,
        "turns": goal.turns,
        "turns_total": goal.turns_total,
        "failures": goal.failures,
        "idle_turns": goal.idle_turns,
        "last_verdict": goal.last_verdict,
        "last_reason": goal.last_reason,
        "stop_reason": goal.stop_reason,
        "pause_kind": goal.pause_kind,
        "evidence": goal.evidence,
        "acceptance": list(goal.acceptance),
        "resume_run_id": goal.resume_run_id,
    }
    return work_mode_store.WorkModeState(
        session_id=session_id,
        mode_id=GOAL_MODE_ID,
        status=goal.status,
        data=data,
        elapsed_ms=goal.elapsed_ms,
        run_authorized=goal.status == STATUS_ACTIVE,
        blockers=(),
        pause_reason=goal.pause_kind,
        available=True,
        created_at=goal.created_at,
        updated_at=goal.updated_at,
    )


def _decode(state) -> Goal:
    data = dict(state.data or {})
    return Goal(
        condition=str(data.get("condition") or ""),
        token_budget=int(data.get("token_budget") or 1),
        max_turns=int(data.get("max_turns") or 1),
        status=state.status,
        tokens_used=int(data.get("tokens_used") or 0),
        elapsed_ms=state.elapsed_ms,
        turns=int(data.get("turns") or 0),
        turns_total=int(data.get("turns_total", data.get("turns", 0)) or 0),
        failures=int(data.get("failures") or 0),
        idle_turns=int(data.get("idle_turns") or 0),
        last_verdict=str(data.get("last_verdict") or ""),
        last_reason=str(data.get("last_reason") or ""),
        stop_reason=str(data.get("stop_reason") or ""),
        pause_kind=str(data.get("pause_kind") or state.pause_reason or ""),
        evidence=str(data.get("evidence") or ""),
        acceptance=tuple(
            item for item in (data.get("acceptance") or ()) if isinstance(item, dict)
        ),
        resume_run_id=str(data.get("resume_run_id") or ""),
        created_at=state.created_at,
        updated_at=state.updated_at,
    )


def load(session_id: str, db_file: Path = DB_FILE) -> Optional[Goal]:
    """读取会话当前目标；库或表不存在返回 None。"""
    state = work_mode_store.load(session_id, GOAL_MODE_ID, db_file)
    return _decode(state) if state is not None else None


def save(session_id: str, goal: Goal, db_file: Path = DB_FILE) -> None:
    with control_lock:
        work_mode_store.save(_encode(goal, session_id), db_file)


def delete(session_id: str, db_file: Path = DB_FILE) -> None:
    with control_lock:
        work_mode_store.delete(session_id, GOAL_MODE_ID, db_file)


def pause(session_id: str, kind: str, db_file: Path = DB_FILE) -> Optional[Goal]:
    """把进行中的目标置为暂停并落库；未找到或本就非 active 返回 None。"""
    with control_lock:
        goal = load(session_id, db_file)
        if goal is None or goal.status != STATUS_ACTIVE:
            return None
        paused = replace(goal, status=STATUS_PAUSED, pause_kind=kind)
        save(session_id, paused, db_file)
        return paused


def copy(source_session: str, target_session: str, db_file: Path = DB_FILE) -> Optional[Goal]:
    """分叉时把活动/暂停目标复制到新会话，副本一律暂停，等待用户显式继续。"""
    goal = load(source_session, db_file)
    if goal is None or goal.status not in (STATUS_ACTIVE, STATUS_PAUSED):
        delete(target_session, db_file)
        return None
    copied = replace(goal, status=STATUS_PAUSED, pause_kind=PAUSE_RESTORE, updated_at=time.time())
    save(target_session, copied, db_file)
    return copied
