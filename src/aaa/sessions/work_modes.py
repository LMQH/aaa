"""工作模式运行状态存储：与 Agno 会话同库，按 `(agent_id, session_id, mode_id)` 隔离。

每个实例由独立进程承载；同一实例的一个会话可为多个带状态工作模式各保留一份
暂停/完成记录，同一时刻只有一个模式运行由控制器保证。运行授权与任务阻塞分开保存：
`pause`/切走等撤销运行授权，`needs_user` 等只添加阻塞；只有授权有效、模式可用且
无未解除阻塞时才允许恢复。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from ..config.paths import DB_FILE

TIMEOUT_SECONDS = 5
DEFAULT_AGENT_ID = "main"
# 工作线程的末次核对与写回必须和 UI 的暂停/停止/解除互斥。
control_lock = threading.RLock()

STATUS_ACTIVE = "active"
STATUS_PAUSED = "paused"
STATUS_COMPLETED = "completed"
STATUS_STOPPED = "stopped"
STATUSES = (STATUS_ACTIVE, STATUS_PAUSED, STATUS_COMPLETED, STATUS_STOPPED)

SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS aaa_session_work_mode (
        agent_id TEXT NOT NULL,
        session_id TEXT NOT NULL,
        mode_id TEXT NOT NULL,
        status TEXT NOT NULL,
        state_json TEXT NOT NULL,
        elapsed_ms INTEGER NOT NULL DEFAULT 0,
        run_authorized INTEGER NOT NULL DEFAULT 1,
        blockers_json TEXT NOT NULL DEFAULT '[]',
        pause_reason TEXT NOT NULL DEFAULT '',
        available INTEGER NOT NULL DEFAULT 1,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        PRIMARY KEY (agent_id, session_id, mode_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS aaa_session_work_mode_current (
        agent_id TEXT NOT NULL,
        session_id TEXT NOT NULL,
        mode_id TEXT NOT NULL,
        updated_at REAL NOT NULL,
        PRIMARY KEY (agent_id, session_id)
    )
    """,
)


@dataclass(frozen=True)
class WorkModeState:
    """一个会话中某个带状态工作模式的记录。"""

    session_id: str
    mode_id: str
    agent_id: str = DEFAULT_AGENT_ID
    status: str = STATUS_ACTIVE
    data: Dict[str, Any] = field(default_factory=dict)
    elapsed_ms: int = 0
    run_authorized: bool = True
    blockers: Tuple[str, ...] = ()
    pause_reason: str = ""
    available: bool = True
    created_at: float = 0.0
    updated_at: float = 0.0

    def __post_init__(self) -> None:
        if self.status not in STATUSES:
            raise ValueError(f"非法工作模式状态：{self.status}")
        if not str(self.agent_id or "").strip():
            raise ValueError("agent_id 不能为空")
        if not str(self.session_id or "").strip():
            raise ValueError("session_id 不能为空")
        if not str(self.mode_id or "").strip():
            raise ValueError("mode_id 不能为空")
        if int(self.elapsed_ms) < 0:
            raise ValueError("elapsed_ms 不能为负")
        object.__setattr__(self, "blockers", tuple(str(item) for item in self.blockers))

    @property
    def can_run(self) -> bool:
        """是否满足恢复运行的控制条件（不检查轮次护栏与模式可用性）。"""
        return (
            self.status == STATUS_PAUSED
            and self.run_authorized
            and not self.blockers
            and self.available
        )


def _connect(db_file: Path) -> sqlite3.Connection:
    return sqlite3.connect(str(db_file), timeout=TIMEOUT_SECONDS)


def _ensure_schema(conn: sqlite3.Connection) -> None:
    for statement in SCHEMA:
        conn.execute(statement)
    # 内测阶段不迁移旧目标表：新结构建立后直接丢弃旧数据。
    conn.execute("DROP TABLE IF EXISTS aaa_session_goal")


def _row_to_state(row: tuple) -> WorkModeState:
    try:
        data = json.loads(row[4] or "{}")
        blockers = json.loads(row[7] or "[]")
    except (TypeError, ValueError) as exc:
        raise ValueError("工作模式状态 JSON 损坏") from exc
    if not isinstance(data, dict):
        raise ValueError("工作模式状态必须是 JSON 对象")
    if not isinstance(blockers, list):
        raise ValueError("阻塞条件必须是 JSON 数组")
    return WorkModeState(
        agent_id=row[0],
        session_id=row[1],
        mode_id=row[2],
        status=row[3],
        data=data,
        elapsed_ms=row[5],
        run_authorized=bool(row[6]),
        blockers=tuple(blockers),
        pause_reason=row[8],
        available=bool(row[9]),
        created_at=row[10],
        updated_at=row[11],
    )


def _select_columns() -> str:
    return (
        "agent_id, session_id, mode_id, status, state_json, elapsed_ms, "
        "run_authorized, blockers_json, pause_reason, available, created_at, updated_at"
    )


def _locked(fn):
    def wrapper(*args, **kwargs):
        with control_lock:
            return fn(*args, **kwargs)

    wrapper.__name__ = fn.__name__
    return wrapper


def load(
    session_id: str,
    mode_id: str,
    db_file: Path = DB_FILE,
    *,
    agent_id: str = DEFAULT_AGENT_ID,
) -> Optional[WorkModeState]:
    """读取一个模式记录；库、表或行不存在返回 None。"""
    if not Path(db_file).exists():
        return None
    conn = _connect(db_file)
    try:
        row = conn.execute(
            f"SELECT {_select_columns()} FROM aaa_session_work_mode "
            "WHERE agent_id = ? AND session_id = ? AND mode_id = ?",
            (agent_id, session_id, mode_id),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    finally:
        conn.close()
    return _row_to_state(row) if row else None


@_locked
def save(state: WorkModeState, db_file: Path = DB_FILE) -> WorkModeState:
    """写入或替换一条模式状态；返回补齐时间戳后的新对象。"""
    now = time.time()
    if not state.created_at:
        state = replace(state, created_at=now)
    state = replace(state, updated_at=now)
    payload = json.dumps(state.data, ensure_ascii=False, separators=(",", ":"))
    blockers = json.dumps(list(state.blockers), ensure_ascii=False)
    conn = _connect(db_file)
    try:
        _ensure_schema(conn)
        conn.execute(
            """
            INSERT INTO aaa_session_work_mode (
                agent_id, session_id, mode_id, status, state_json, elapsed_ms,
                run_authorized, blockers_json, pause_reason, available, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(agent_id, session_id, mode_id) DO UPDATE SET
                status=excluded.status, state_json=excluded.state_json,
                elapsed_ms=excluded.elapsed_ms, run_authorized=excluded.run_authorized,
                blockers_json=excluded.blockers_json, pause_reason=excluded.pause_reason,
                available=excluded.available, created_at=excluded.created_at,
                updated_at=excluded.updated_at
            """,
            (
                state.agent_id, state.session_id, state.mode_id, state.status,
                payload, int(state.elapsed_ms), int(state.run_authorized), blockers,
                state.pause_reason, int(state.available), state.created_at, state.updated_at,
            ),
        )
        conn.commit()
    finally:
        conn.close()
    return state


def list_for_session(
    session_id: str,
    db_file: Path = DB_FILE,
    *,
    agent_id: str = DEFAULT_AGENT_ID,
) -> List[WorkModeState]:
    """列出某实例某会话保存的全部带状态模式记录。"""
    if not Path(db_file).exists():
        return []
    conn = _connect(db_file)
    try:
        rows = conn.execute(
            f"SELECT {_select_columns()} FROM aaa_session_work_mode "
            "WHERE agent_id = ? AND session_id = ? ORDER BY mode_id",
            (agent_id, session_id),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        conn.close()
    return [_row_to_state(row) for row in rows]


@_locked
def delete(
    session_id: str,
    mode_id: str,
    db_file: Path = DB_FILE,
    *,
    agent_id: str = DEFAULT_AGENT_ID,
) -> None:
    if not Path(db_file).exists():
        return
    conn = _connect(db_file)
    try:
        conn.execute(
            "DELETE FROM aaa_session_work_mode WHERE agent_id = ? AND session_id = ? AND mode_id = ?",
            (agent_id, session_id, mode_id),
        )
        conn.execute(
            "DELETE FROM aaa_session_work_mode_current "
            "WHERE agent_id = ? AND session_id = ? AND mode_id = ?",
            (agent_id, session_id, mode_id),
        )
        conn.commit()
    except sqlite3.OperationalError:
        return
    finally:
        conn.close()


def set_current(
    session_id: str,
    mode_id: str,
    db_file: Path = DB_FILE,
    *,
    agent_id: str = DEFAULT_AGENT_ID,
) -> None:
    """记录当前带状态模式；调用方应在切入带状态模式或恢复时更新。"""
    conn = _connect(db_file)
    try:
        _ensure_schema(conn)
        conn.execute(
            """
            INSERT INTO aaa_session_work_mode_current (agent_id, session_id, mode_id, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(agent_id, session_id) DO UPDATE SET
                mode_id=excluded.mode_id, updated_at=excluded.updated_at
            """,
            (agent_id, session_id, mode_id, time.time()),
        )
        conn.commit()
    finally:
        conn.close()


def current(
    session_id: str,
    db_file: Path = DB_FILE,
    *,
    agent_id: str = DEFAULT_AGENT_ID,
) -> Optional[str]:
    if not Path(db_file).exists():
        return None
    conn = _connect(db_file)
    try:
        row = conn.execute(
            "SELECT mode_id FROM aaa_session_work_mode_current WHERE agent_id = ? AND session_id = ?",
            (agent_id, session_id),
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    finally:
        conn.close()
    return str(row[0]) if row else None


def clear_current(
    session_id: str,
    db_file: Path = DB_FILE,
    *,
    agent_id: str = DEFAULT_AGENT_ID,
) -> None:
    if not Path(db_file).exists():
        return
    conn = _connect(db_file)
    try:
        conn.execute(
            "DELETE FROM aaa_session_work_mode_current WHERE agent_id = ? AND session_id = ?",
            (agent_id, session_id),
        )
        conn.commit()
    except sqlite3.OperationalError:
        return
    finally:
        conn.close()


@_locked
def pause(state: WorkModeState, reason: str = "user", db_file: Path = DB_FILE) -> Optional[WorkModeState]:
    """暂停 active 状态：撤销运行授权并落库；非 active 返回 None。"""
    if state.status != STATUS_ACTIVE:
        return None
    paused = replace(
        state, status=STATUS_PAUSED, run_authorized=False, pause_reason=str(reason or ""),
    )
    return save(paused, db_file)


def add_blocker(state: WorkModeState, blocker: str) -> WorkModeState:
    text = str(blocker or "").strip()
    if not text:
        raise ValueError("阻塞原因不能为空")
    if text in state.blockers:
        return state
    return replace(state, blockers=(*state.blockers, text))


def remove_blocker(state: WorkModeState, blocker: str) -> WorkModeState:
    return replace(state, blockers=tuple(item for item in state.blockers if item != blocker))


def set_blockers(state: WorkModeState, blockers: Iterable[str]) -> WorkModeState:
    return replace(state, blockers=tuple(str(item) for item in blockers if str(item).strip()))


@_locked
def resume(
    state: WorkModeState,
    db_file: Path = DB_FILE,
    *,
    grant_authorization: bool = True,
) -> WorkModeState:
    """用户显式继续：授予运行授权，但不清除未解除阻塞，也不允许恢复 stopped。"""
    if state.status == STATUS_STOPPED:
        raise ValueError("工作模式任务已停止，不能继续；请重新设定")
    if state.status not in (STATUS_PAUSED, STATUS_ACTIVE):
        raise ValueError("只有已暂停的任务可以继续")
    candidate = replace(
        state,
        status=STATUS_ACTIVE,
        run_authorized=bool(state.run_authorized or grant_authorization),
        pause_reason="",
    )
    if not candidate.available:
        raise ValueError("对应工作模式当前不可用，不能继续")
    if candidate.blockers:
        raise ValueError(f"仍有未解除的阻塞条件：{candidate.blockers[0]}")
    if not candidate.run_authorized:
        raise ValueError("运行授权已撤销，请显式继续")
    return save(candidate, db_file)


@_locked
def stop(state: WorkModeState, reason: str = "", db_file: Path = DB_FILE) -> Optional[WorkModeState]:
    """正式终止：保留记录与统计，撤销运行授权，不能直接恢复。"""
    if state.status == STATUS_STOPPED:
        return state
    stopped = replace(
        state, status=STATUS_STOPPED, run_authorized=False,
        pause_reason=str(reason or state.pause_reason or ""),
    )
    return save(stopped, db_file)


@_locked
def clear(state: WorkModeState, db_file: Path = DB_FILE) -> None:
    delete(state.session_id, state.mode_id, db_file, agent_id=state.agent_id)


def copy_session(
    source_session: str,
    target_session: str,
    db_file: Path = DB_FILE,
    *,
    source_agent: str = DEFAULT_AGENT_ID,
    target_agent: Optional[str] = None,
) -> List[WorkModeState]:
    """分叉会话：复制全部带状态模式；进行中/暂停副本一律转暂停且撤销授权。"""
    target_agent = target_agent or source_agent
    copied: List[WorkModeState] = []
    for state in list_for_session(source_session, db_file, agent_id=source_agent):
        if state.status in (STATUS_ACTIVE, STATUS_PAUSED):
            new_state = replace(
                state, agent_id=target_agent, session_id=target_session,
                status=STATUS_PAUSED, run_authorized=False, pause_reason="restore",
            )
        else:
            new_state = replace(state, agent_id=target_agent, session_id=target_session)
        copied.append(save(new_state, db_file))
    source_current = current(source_session, db_file, agent_id=source_agent)
    if source_current:
        set_current(target_session, source_current, db_file, agent_id=target_agent)
    return copied


def delete_session(
    session_id: str,
    db_file: Path = DB_FILE,
    *,
    agent_id: str = DEFAULT_AGENT_ID,
) -> None:
    if not Path(db_file).exists():
        return
    conn = _connect(db_file)
    try:
        conn.execute(
            "DELETE FROM aaa_session_work_mode WHERE agent_id = ? AND session_id = ?",
            (agent_id, session_id),
        )
        conn.execute(
            "DELETE FROM aaa_session_work_mode_current WHERE agent_id = ? AND session_id = ?",
            (agent_id, session_id),
        )
        conn.commit()
    except sqlite3.OperationalError:
        return
    finally:
        conn.close()
