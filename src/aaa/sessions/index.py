"""按目录记住最近会话：自建索引表，与 Agno 的会话表同库。

`aaa_cwd_session(cwd PK, session_id, seq)`：`seq` 单调递增，用于在 Agno 的
`updated_at` 只有秒级精度时仍能定序。索引在库内，不再有文件系统旁路。
"""

from pathlib import Path
from typing import Optional

from . import store

SCHEMA = """
CREATE TABLE IF NOT EXISTS aaa_cwd_session (
    cwd TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    seq INTEGER NOT NULL
)
"""


def remember(db_file: Path, cwd: str, session_id: str) -> None:
    """记下某目录最近的会话；重复写入同一目录时覆盖并推进 seq。"""
    store.write(
        db_file,
        lambda conn: conn.execute(
            """
            INSERT INTO aaa_cwd_session (cwd, session_id, seq)
            VALUES (?, ?, (SELECT COALESCE(MAX(seq), 0) + 1 FROM aaa_cwd_session))
            ON CONFLICT(cwd) DO UPDATE SET
                session_id = excluded.session_id,
                seq = excluded.seq
            """,
            (cwd, session_id),
        ),
        schema=SCHEMA,
    )


def latest(db_file: Path, cwd: str) -> Optional[str]:
    """该目录最近记录的会话 id；没有记录时返回 None。"""
    def query(conn):
        row = conn.execute(
            "SELECT session_id FROM aaa_cwd_session WHERE cwd = ?", (cwd,)
        ).fetchone()
        return row[0] if row else None

    return store.read(db_file, query)


def forget(db_file: Path, cwd: Optional[str], session_id: str) -> None:
    """删除指向会话的索引。目录为空时移除所有指向该会话的索引。"""
    sql = "DELETE FROM aaa_cwd_session WHERE session_id = ?"
    params = (session_id,)
    if cwd is not None:
        sql += " AND cwd = ?"
        params += (cwd,)
    store.write(
        db_file,
        lambda conn: conn.execute(sql, params),
        create=False,
    )
