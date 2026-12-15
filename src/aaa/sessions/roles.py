"""会话创建时的身份角色记录：`aaa_session_role` 与 sessions.db 同库。

会话恢复时保留其创建时的角色；主身份切换与角色修改只影响新建会话或下次启动。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Optional

from ..config.paths import DB_FILE

TIMEOUT_SECONDS = 5

SCHEMA = """
CREATE TABLE IF NOT EXISTS aaa_session_role (
    session_id TEXT PRIMARY KEY,
    role_id TEXT NOT NULL
)
"""


def _connect(db_file: Path) -> sqlite3.Connection:
    return sqlite3.connect(str(db_file), timeout=TIMEOUT_SECONDS)


def load(session_id: str, db_file: Path = DB_FILE) -> Optional[str]:
    if not Path(db_file).exists():
        return None
    conn = _connect(db_file)
    try:
        row = conn.execute(
            "SELECT role_id FROM aaa_session_role WHERE session_id = ?", (session_id,)
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    finally:
        conn.close()
    return str(row[0]) if row and row[0] else None


def save(session_id: str, role_id: str, db_file: Path = DB_FILE) -> None:
    conn = _connect(db_file)
    try:
        conn.execute(SCHEMA)
        conn.execute(
            "INSERT INTO aaa_session_role (session_id, role_id) VALUES (?, ?) "
            "ON CONFLICT(session_id) DO UPDATE SET role_id=excluded.role_id",
            (session_id, role_id),
        )
        conn.commit()
    finally:
        conn.close()


def delete(session_id: str, db_file: Path = DB_FILE) -> None:
    if not Path(db_file).exists():
        return
    conn = _connect(db_file)
    try:
        conn.execute("DELETE FROM aaa_session_role WHERE session_id = ?", (session_id,))
        conn.commit()
    except sqlite3.OperationalError:
        return
    finally:
        conn.close()


def copy(source_session: str, target_session: str, db_file: Path = DB_FILE) -> None:
    role_id = load(source_session, db_file)
    if role_id:
        save(target_session, role_id, db_file)
