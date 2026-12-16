"""会话侧 SQLite 表的共享存储策略：连接超时、控制锁与读/写错误语义。

各表模块（`index` / `roles` / `goal_roles` / `work_modes`）都写在 sessions.db 同一库：
- 写锁竞争等待统一 5 秒（与 Agno 共用同一个库文件）；
- `read` 遇到库不存在、表未建或 SQL OperationalError 时返回调用方给的缺省值；
- `write` 可按 schema 自动建表（或建库），按需跳过不存在的库并吞掉表未建错误；
- `control_lock` 是唯一一把跨表互斥锁：工作线程的末次核对与写回必须和 UI 的暂停/停止/解除互斥。
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import closing
from pathlib import Path
from typing import Callable, Optional, Sequence, Tuple, TypeVar, Union

TIMEOUT_SECONDS = 5
control_lock = threading.RLock()

Schema = Union[str, Sequence[str]]
T = TypeVar("T")


def _statements(schema: Schema) -> Tuple[str, ...]:
    if not schema:
        return ()
    if isinstance(schema, str):
        return (schema,)
    return tuple(schema)


def connect(db_file: Path) -> sqlite3.Connection:
    return sqlite3.connect(str(db_file), timeout=TIMEOUT_SECONDS)


def read(
    db_file: Path,
    query: Callable[[sqlite3.Connection], T],
    default: Optional[T] = None,
) -> Optional[T]:
    """只读查询：库不存在、表未建或 SQL 失败时返回 default，连接必关。"""
    if not Path(db_file).exists():
        return default
    try:
        with closing(connect(db_file)) as conn:
            return query(conn)
    except sqlite3.OperationalError:
        return default


def write(
    db_file: Path,
    change: Callable[[sqlite3.Connection], T],
    *,
    schema: Schema = (),
    create: bool = True,
    ignore_missing: bool = False,
) -> Optional[T]:
    """写入：执行 schema 语句与 change 后提交，连接必关。

    `create=False` 时库文件不存在直接跳过；`ignore_missing=True` 时表未建等
    OperationalError 视为无事发生，否则照原样抛出。
    """
    if not create and not Path(db_file).exists():
        return None
    try:
        with closing(connect(db_file)) as conn:
            for statement in _statements(schema):
                conn.execute(statement)
            result = change(conn)
            conn.commit()
            return result
    except sqlite3.OperationalError:
        if ignore_missing:
            return None
        raise
