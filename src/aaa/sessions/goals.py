"""目标契约的会话级存储：`aaa_session_goal` 与 sessions.db 同库。

一个会话至多一条当前目标记录；目标是否生效、是否持久化与协作模式无关。
状态：active（运行中）、paused（暂停）、completed（判定达成）、stopped（预算/故障停止）。
"""

from __future__ import annotations

import sqlite3
import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Optional

from ..config.paths import DB_FILE

TIMEOUT_SECONDS = 5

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
PAUSE_NO_PROGRESS = "no_progress"
PAUSE_JUDGE_ERROR = "judge_error"
PAUSE_FAILURE = "failure"

SCHEMA = """
CREATE TABLE IF NOT EXISTS aaa_session_goal (
    session_id TEXT PRIMARY KEY,
    condition TEXT NOT NULL,
    status TEXT NOT NULL,
    token_budget INTEGER NOT NULL,
    max_turns INTEGER NOT NULL,
    tokens_used INTEGER NOT NULL DEFAULT 0,
    turns INTEGER NOT NULL DEFAULT 0,
    failures INTEGER NOT NULL DEFAULT 0,
    idle_turns INTEGER NOT NULL DEFAULT 0,
    last_verdict TEXT NOT NULL DEFAULT '',
    last_reason TEXT NOT NULL DEFAULT '',
    stop_reason TEXT NOT NULL DEFAULT '',
    pause_kind TEXT NOT NULL DEFAULT '',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
)
"""


@dataclass(frozen=True)
class Goal:
    """一条会话目标：可判定的完成条件、预算与最近一次判定。"""

    condition: str
    token_budget: int
    max_turns: int
    status: str = STATUS_ACTIVE
    tokens_used: int = 0
    turns: int = 0
    failures: int = 0
    idle_turns: int = 0
    last_verdict: str = ""
    last_reason: str = ""
    stop_reason: str = ""
    pause_kind: str = ""
    created_at: float = 0.0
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


def _connect(db_file: Path) -> sqlite3.Connection:
    return sqlite3.connect(str(db_file), timeout=TIMEOUT_SECONDS)


def _row_to_goal(row: tuple) -> Goal:
    return Goal(
        condition=row[1],
        status=row[2],
        token_budget=row[3],
        max_turns=row[4],
        tokens_used=row[5],
        turns=row[6],
        failures=row[7],
        idle_turns=row[8],
        last_verdict=row[9],
        last_reason=row[10],
        stop_reason=row[11],
        pause_kind=row[12],
        created_at=row[13],
        updated_at=row[14],
    )


def load(session_id: str, db_file: Path = DB_FILE) -> Optional[Goal]:
    """读取会话当前目标；库或表不存在返回 None。"""
    if not Path(db_file).exists():
        return None
    conn = _connect(db_file)
    try:
        row = conn.execute(
            "SELECT session_id, condition, status, token_budget, max_turns, tokens_used, turns, "
            "failures, idle_turns, last_verdict, last_reason, stop_reason, pause_kind, created_at, updated_at "
            "FROM aaa_session_goal WHERE session_id = ?",
            (session_id,),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    finally:
        conn.close()
    return _row_to_goal(row) if row else None


def save(session_id: str, goal: Goal, db_file: Path = DB_FILE) -> None:
    now = time.time()
    if not goal.created_at:
        goal = replace(goal, created_at=now)
    goal = replace(goal, updated_at=now)
    conn = _connect(db_file)
    try:
        conn.execute(SCHEMA)
        conn.execute(
            """
            INSERT INTO aaa_session_goal (
                session_id, condition, status, token_budget, max_turns, tokens_used, turns,
                failures, idle_turns, last_verdict, last_reason, stop_reason, pause_kind,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
                condition=excluded.condition, status=excluded.status,
                token_budget=excluded.token_budget, max_turns=excluded.max_turns,
                tokens_used=excluded.tokens_used, turns=excluded.turns,
                failures=excluded.failures, idle_turns=excluded.idle_turns,
                last_verdict=excluded.last_verdict, last_reason=excluded.last_reason,
                stop_reason=excluded.stop_reason, pause_kind=excluded.pause_kind,
                created_at=excluded.created_at, updated_at=excluded.updated_at
            """,
            (
                session_id, goal.condition, goal.status, goal.token_budget, goal.max_turns,
                goal.tokens_used, goal.turns, goal.failures, goal.idle_turns,
                goal.last_verdict, goal.last_reason, goal.stop_reason, goal.pause_kind,
                goal.created_at or now, goal.updated_at,
            ),
        )
        conn.commit()
    finally:
        conn.close()


def delete(session_id: str, db_file: Path = DB_FILE) -> None:
    if not Path(db_file).exists():
        return
    conn = _connect(db_file)
    try:
        conn.execute("DELETE FROM aaa_session_goal WHERE session_id = ?", (session_id,))
        conn.commit()
    except sqlite3.OperationalError:
        # 表尚未建立：没有目标可删。
        return
    finally:
        conn.close()


def pause(session_id: str, kind: str, db_file: Path = DB_FILE) -> Optional[Goal]:
    """把进行中的目标置为暂停并落库；返回更新后的目标，未找到或本就非 active 返回 None。"""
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
