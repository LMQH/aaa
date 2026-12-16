"""会话创建时的身份角色记录：`aaa_session_role` 与 sessions.db 同库。

会话恢复时保留其创建时的角色；主身份切换与角色修改只影响新建会话或下次启动。
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from ..config.paths import DB_FILE
from . import store

SCHEMA = """
CREATE TABLE IF NOT EXISTS aaa_session_role (
    session_id TEXT PRIMARY KEY,
    role_id TEXT NOT NULL
)
"""


def load(session_id: str, db_file: Path = DB_FILE) -> Optional[str]:
    def query(conn):
        row = conn.execute(
            "SELECT role_id FROM aaa_session_role WHERE session_id = ?", (session_id,)
        ).fetchone()
        return str(row[0]) if row and row[0] else None

    return store.read(db_file, query)


def save(session_id: str, role_id: str, db_file: Path = DB_FILE) -> None:
    store.write(
        db_file,
        lambda conn: conn.execute(
            "INSERT INTO aaa_session_role (session_id, role_id) VALUES (?, ?) "
            "ON CONFLICT(session_id) DO UPDATE SET role_id=excluded.role_id",
            (session_id, role_id),
        ),
        schema=SCHEMA,
    )


def delete(session_id: str, db_file: Path = DB_FILE) -> None:
    store.write(
        db_file,
        lambda conn: conn.execute("DELETE FROM aaa_session_role WHERE session_id = ?", (session_id,)),
        create=False, ignore_missing=True,
    )


def copy(source_session: str, target_session: str, db_file: Path = DB_FILE) -> None:
    role_id = load(source_session, db_file)
    if role_id:
        save(target_session, role_id, db_file)
