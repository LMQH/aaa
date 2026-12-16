"""宿主层裸模型调用的用量原始记录：`aaa_aux_usage` 与 sessions.db 同库。

Agno run 账本只覆盖 Agent 运行内的模型请求；标题、回顾、输入预测与判定由宿主直接
调用模型客户端，没有 run metrics。这里把响应自带的真实 token 用量落盘，由
`usage/ledger.py` 同步进 `usage.db` 的独立辅助账本，不修改主 run 账本。
"""

from __future__ import annotations

import time
import uuid
from pathlib import Path
from typing import Optional, Tuple

from ..config.paths import DB_FILE
from . import store

SCHEMA = """
CREATE TABLE IF NOT EXISTS aaa_aux_usage (
    request_id TEXT PRIMARY KEY,
    occurred_at INTEGER NOT NULL,
    session_id TEXT,
    cwd TEXT,
    model_type TEXT NOT NULL,
    purpose TEXT NOT NULL,
    channel TEXT,
    model_id TEXT NOT NULL,
    provider TEXT,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cache_read_tokens INTEGER NOT NULL,
    cache_write_tokens INTEGER NOT NULL,
    reasoning_tokens INTEGER NOT NULL
)
"""

INSERT = """
INSERT INTO aaa_aux_usage (
    request_id, occurred_at, session_id, cwd, model_type, purpose,
    channel, model_id, provider,
    input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, reasoning_tokens
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


def record(
    *,
    session_id: Optional[str],
    cwd: Optional[str],
    model_type: str,
    purpose: str,
    channel: Optional[str],
    model_id: str,
    provider: Optional[str],
    usage: Tuple[int, int, int, int],
    reasoning_tokens: int = 0,
    occurred_at: Optional[int] = None,
    db_file: Path = DB_FILE,
) -> bool:
    """记录一次真实上报用量的辅助调用；没有 token 或没有模型名时返回 False 不记。"""
    if not model_id:
        return False
    inp, out, read, write = (int(value or 0) for value in usage)
    if not any((inp, out, read, write)):
        return False
    when = int(time.time() if occurred_at is None else occurred_at)
    request_id = uuid.uuid4().hex
    store.write(
        db_file,
        lambda conn: conn.execute(
            INSERT,
            (
                request_id, when, session_id, cwd, model_type, purpose,
                channel, model_id, provider,
                inp, out, read, write, int(reasoning_tokens or 0),
            ),
        ),
        schema=SCHEMA,
    )
    return True


def records(db_file: Path = DB_FILE) -> list:
    """按发生时间列出原始辅助用量记录（测试与排查用）。"""
    def query(conn):
        return conn.execute(
            "SELECT request_id, occurred_at, session_id, cwd, model_type, purpose,"
            " channel, model_id, provider, input_tokens, output_tokens,"
            " cache_read_tokens, cache_write_tokens, reasoning_tokens"
            " FROM aaa_aux_usage ORDER BY occurred_at, request_id"
        ).fetchall()

    return list(store.read(db_file, query, []) or [])
