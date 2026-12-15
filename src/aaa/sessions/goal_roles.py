"""目标契约批准时的角色快照：用于恢复暂停目标时检查职责是否兼容。

目标在当前角色职责范围内获批；角色主身份或共享角色定义发生变化后，恢复暂停目标
若快照不匹配则保持暂停、不自动继续，等待用户处理。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Optional, Tuple

from ..config.paths import DB_FILE

TIMEOUT_SECONDS = 5

SCHEMA = """
CREATE TABLE IF NOT EXISTS aaa_goal_role (
    session_id TEXT PRIMARY KEY,
    role_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL
)
"""


def _connect(db_file: Path) -> sqlite3.Connection:
    return sqlite3.connect(str(db_file), timeout=TIMEOUT_SECONDS)


def load(session_id: str, db_file: Path = DB_FILE) -> Optional[Tuple[str, str]]:
    if not Path(db_file).exists():
        return None
    conn = _connect(db_file)
    try:
        row = conn.execute(
            "SELECT role_id, fingerprint FROM aaa_goal_role WHERE session_id = ?", (session_id,)
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    finally:
        conn.close()
    return (str(row[0]), str(row[1])) if row else None


def save(session_id: str, role_id: str, fingerprint: str, db_file: Path = DB_FILE) -> None:
    conn = _connect(db_file)
    try:
        conn.execute(SCHEMA)
        conn.execute(
            "INSERT INTO aaa_goal_role (session_id, role_id, fingerprint) VALUES (?, ?, ?) "
            "ON CONFLICT(session_id) DO UPDATE SET role_id=excluded.role_id, fingerprint=excluded.fingerprint",
            (session_id, role_id, fingerprint),
        )
        conn.commit()
    finally:
        conn.close()


def delete(session_id: str, db_file: Path = DB_FILE) -> None:
    if not Path(db_file).exists():
        return
    conn = _connect(db_file)
    try:
        conn.execute("DELETE FROM aaa_goal_role WHERE session_id = ?", (session_id,))
        conn.commit()
    except sqlite3.OperationalError:
        return
    finally:
        conn.close()


def copy(source_session: str, target_session: str, db_file: Path = DB_FILE) -> None:
    snapshot = load(source_session, db_file)
    if snapshot is not None:
        save(target_session, snapshot[0], snapshot[1], db_file)
    else:
        delete(target_session, db_file)
