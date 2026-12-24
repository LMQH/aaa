"""用量账本：把 Agno 的 run metrics 增量同步到独立的 `usage.db`。

为什么独立：账本是派生数据，删掉能重建；它写自己的文件，不碰 Agno 的表，也不
在运行期争 `sessions.db` 的写锁。

成本在**写入时**按当时价目算好并冻结（改价不影响历史）。唯一的例外是未定价的
行：下次同步时若已配出价，会补算一次；已有金额永不被改写。
"""

import json
import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional, Tuple

from ..config.paths import DB_FILE, USAGE_FILE
from ..model.provider import Cost
from .cost import billable_input, cost_of

logger = logging.getLogger(__name__)

# 只有终态 run 入账：PAUSED/RUNNING/PENDING 的 metrics 还在长。
TERMINAL_STATUSES = ("COMPLETED", "CANCELLED", "ERROR", "REGENERATED")

# 取价：`(渠道, 模型) -> 价目 | None`。由调用方注入，本模块不认识 Catalog。
PriceSource = Callable[[Optional[str], str], Optional[Cost]]

SCHEMA = """
CREATE TABLE IF NOT EXISTS usage_events (
    run_id             TEXT NOT NULL,
    model_type         TEXT NOT NULL,
    channel            TEXT,
    model_id           TEXT NOT NULL,
    session_id         TEXT NOT NULL,
    cwd                TEXT,
    created_at         INTEGER NOT NULL,
    run_updated_at     INTEGER NOT NULL,
    input_tokens       INTEGER NOT NULL,
    output_tokens      INTEGER NOT NULL,
    cache_read_tokens  INTEGER NOT NULL,
    cache_write_tokens INTEGER NOT NULL,
    reasoning_tokens   INTEGER NOT NULL,
    billable_input_tokens INTEGER,
    cost_total         REAL,
    parent_session_id  TEXT,
    PRIMARY KEY (run_id, model_type)
);
CREATE INDEX IF NOT EXISTS idx_usage_created ON usage_events(created_at);
CREATE INDEX IF NOT EXISTS idx_usage_channel ON usage_events(channel, model_id);
CREATE TABLE IF NOT EXISTS usage_bases (
    session_id         TEXT PRIMARY KEY,
    input_tokens       INTEGER NOT NULL,
    output_tokens      INTEGER NOT NULL,
    cache_read_tokens  INTEGER NOT NULL,
    cache_write_tokens INTEGER NOT NULL,
    cost_total         REAL
);
CREATE TABLE IF NOT EXISTS aux_usage_events (
    request_id         TEXT PRIMARY KEY,
    occurred_at        INTEGER NOT NULL,
    session_id         TEXT,
    cwd                TEXT,
    model_type         TEXT NOT NULL,
    purpose            TEXT NOT NULL,
    channel            TEXT,
    model_id           TEXT NOT NULL,
    input_tokens       INTEGER NOT NULL,
    output_tokens      INTEGER NOT NULL,
    cache_read_tokens  INTEGER NOT NULL,
    cache_write_tokens INTEGER NOT NULL,
    reasoning_tokens   INTEGER NOT NULL,
    billable_input_tokens INTEGER,
    cost_total         REAL
);
CREATE INDEX IF NOT EXISTS idx_aux_created ON aux_usage_events(occurred_at);
CREATE INDEX IF NOT EXISTS idx_aux_channel ON aux_usage_events(channel, model_id);
CREATE INDEX IF NOT EXISTS idx_aux_session ON aux_usage_events(session_id);
"""

INSERT = """
INSERT INTO usage_events (
    run_id, model_type, channel, model_id, session_id, cwd, created_at, run_updated_at,
    input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, reasoning_tokens,
    cost_total, parent_session_id, billable_input_tokens
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

# 只按原生 run 入账，不重复读取会话级汇总。
SELECT_RUN_IDS = """
SELECT run_id, session_id, created_at, updated_at
FROM agno_runs
WHERE status IN ({})
""".format(",".join("?" for _ in TERMINAL_STATUSES))

SELECT_RUN_DATA = "SELECT run_data FROM agno_runs WHERE run_id = ?"

# 一个会话的用量 = 它自己的 run + 它派出的子任务 run。
SESSION_TOTALS = """
SELECT SUM(input_tokens), SUM(output_tokens), SUM(cache_read_tokens),
       SUM(cache_write_tokens), SUM(cost_total)
FROM usage_events
WHERE session_id = ? OR parent_session_id = ?
"""

SELECT_BASE = """
SELECT input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, cost_total
FROM usage_bases
WHERE session_id = ?
"""

SELECT_LATEST_SESSION_REQUEST = """
SELECT input_tokens, model_id
FROM usage_events
WHERE session_id = ? AND (model_type = 'model' OR model_type LIKE 'model:%')
ORDER BY created_at DESC, run_updated_at DESC
LIMIT 1
"""

AUX_SELECT = """
SELECT request_id, occurred_at, session_id, cwd, model_type, purpose,
       channel, model_id, provider, input_tokens, output_tokens,
       cache_read_tokens, cache_write_tokens, reasoning_tokens
FROM aaa_aux_usage
ORDER BY occurred_at, request_id
"""

AUX_INSERT = """
INSERT OR IGNORE INTO aux_usage_events (
    request_id, occurred_at, session_id, cwd, model_type, purpose,
    channel, model_id, input_tokens, output_tokens,
    cache_read_tokens, cache_write_tokens, reasoning_tokens,
    billable_input_tokens, cost_total
) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

INSERT_BASE = """
INSERT OR REPLACE INTO usage_bases (
    session_id, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, cost_total
) VALUES (?, ?, ?, ?, ?, ?)
"""


@dataclass(frozen=True)
class SyncResult:
    """一次同步的结果：新增/更新几个 run 与辅助记录，补算了几行未定价记录。"""

    added: int = 0
    updated: int = 0
    backfilled: int = 0
    aux_added: int = 0
    aux_backfilled: int = 0

    @property
    def touched(self) -> int:
        return self.added + self.updated


@dataclass(frozen=True)
class SessionTotals:
    """一个会话连同它派出子任务的累计用量；`usage` 顺序同计费，`cost` 为 None 表示都未定价。"""

    usage: Tuple[int, int, int, int] = (0, 0, 0, 0)
    cost: Optional[float] = None


def record_base(session_id: str, usage: Tuple[int, int, int, int], cost: Optional[float],
                usage_db: Path = USAGE_FILE) -> None:
    """记下分叉会话继承自父会话的累计（分叉那一刻状态条上的值）；回填时与它自己的用量相加。"""
    usage_db = Path(usage_db)
    usage_db.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(str(usage_db), timeout=10)
    try:
        connection.executescript(SCHEMA)
        connection.execute(INSERT_BASE, (session_id, *usage, cost))
        connection.commit()
    finally:
        connection.close()


def latest_session_request(
    session_id: str, usage_db: Optional[Path] = None,
) -> Tuple[Optional[int], Optional[str]]:
    """该会话账本里最近一次主模型请求的 `(input_tokens, model_id)`；只读。

    只用于宿主切换会话时的压缩阈值判断；账本缺失、表未建或无记录一律返回 `(None, None)`，
    不触发猜测。
    """
    path = Path(usage_db) if usage_db is not None else Path(USAGE_FILE)
    if not path.exists():
        return None, None
    connection = None
    try:
        connection = _open_readonly(path)
        row = connection.execute(SELECT_LATEST_SESSION_REQUEST, (session_id,)).fetchone()
        if row is None:
            return None, None
        return int(row[0] or 0), (str(row[1]) if row[1] else None)
    except (sqlite3.Error, OSError, TypeError, ValueError):
        return None, None
    finally:
        if connection is not None:
            connection.close()


def session_totals(session_id: str, usage_db: Path = USAGE_FILE) -> SessionTotals:
    """账本里该会话及其子任务和辅助调用的用量合计，加上分叉时继承的累计；账本或记录不存在时全是零。"""
    if not Path(usage_db).exists():
        return SessionTotals()
    connection = sqlite3.connect(str(usage_db), timeout=10)
    try:
        tables = {
            row[0] for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        columns = (
            {row[1] for row in connection.execute("PRAGMA table_info(usage_events)")}
            if "usage_events" in tables else set()
        )
        if columns:
            if "parent_session_id" in columns:
                own = connection.execute(SESSION_TOTALS, (session_id, session_id)).fetchone()
            else:
                own = connection.execute(
                    "SELECT SUM(input_tokens), SUM(output_tokens), SUM(cache_read_tokens),"
                    " SUM(cache_write_tokens), SUM(cost_total) FROM usage_events"
                    " WHERE session_id = ?",
                    (session_id,),
                ).fetchone()
        else:
            own = (0, 0, 0, 0, None)
        base = (
            connection.execute(SELECT_BASE, (session_id,)).fetchone()
            if "usage_bases" in tables else None
        )
        aux = (0, 0, 0, 0, None)
        if "aux_usage_events" in tables:
            aux = connection.execute(
                "SELECT SUM(input_tokens), SUM(output_tokens), SUM(cache_read_tokens),"
                " SUM(cache_write_tokens), SUM(cost_total)"
                " FROM aux_usage_events WHERE session_id = ?",
                (session_id,),
            ).fetchone()
    except sqlite3.OperationalError:  # 表还没建出来
        return SessionTotals()
    finally:
        connection.close()
    own = own or (0, 0, 0, 0, None)
    aux = aux or (0, 0, 0, 0, None)
    inherited = base or (0, 0, 0, 0, None)
    tokens = tuple(int(own[index] or 0) + int(aux[index] or 0) + inherited[index] for index in range(4))
    costs = [value for value in (own[4], aux[4], inherited[4]) if value is not None]
    return SessionTotals(usage=tokens, cost=sum(costs) if costs else None)


def cost_events(events: Iterable[Tuple], price: Optional[PriceSource], at: datetime) -> Optional[float]:
    """逐条 `(渠道, 模型, 输入, 输出, 缓存读, 缓存写, 协议)` 按给定时刻计价求和；全部未定价返回 None。"""
    total, priced = 0.0, False
    for channel, model_id, input_tokens, output_tokens, cache_read, cache_write, provider in events:
        amount = _cost(price, channel, model_id, int(at.timestamp()),
                       billable_input(input_tokens, cache_read, provider), output_tokens, cache_read, cache_write)
        if amount is not None:
            total, priced = total + amount, True
    return total if priced else None


def sync(
    price: Optional[PriceSource] = None,
    sessions_db: Path = DB_FILE,
    usage_db: Path = USAGE_FILE,
    delegation_db: Optional[Path] = None,
    workflow_db: Optional[Path] = None,
) -> SyncResult:
    """把新出现或更新过的终态 run 写进账本，并补算未定价的行。

    `delegation_db` / `workflow_db` 分别是委派子任务与独立 Workflow 运行的独立库，由调用方显式传入。
    它们记在自己的随机会话下，靠 run metadata 的 `aaa_parent_session_id` 归到发起它的主会话。
    """
    sources = [Path(sessions_db)]
    if delegation_db:
        sources.append(Path(delegation_db))
    if workflow_db:
        sources.append(Path(workflow_db))
    if not any(path.exists() for path in sources):
        return SyncResult()
    usage_db = Path(usage_db)
    usage_db.parent.mkdir(parents=True, exist_ok=True)

    ledger = sqlite3.connect(str(usage_db), timeout=10)
    try:
        ledger.executescript(SCHEMA)
        _add_missing_columns(ledger)
        known = dict(ledger.execute("SELECT run_id, run_updated_at FROM usage_events"))
        pending: List[Tuple] = []
        cwds: Dict[str, str] = {}
        for path in sources:
            if not path.exists():
                continue
            source = _open_readonly(path)
            try:
                pending.extend(_runs(source, known))
                cwds.update(_cwd_map(source))
            finally:
                source.close()

        added = updated = 0
        for run_id, session_id, created_at, updated_at, run_data, parent in pending:
            events = _events(run_data)
            if not events:
                continue
            cwd = cwds.get(session_id)
            # 升级前入账的行没有计费输入，空本身就是标记：之后无论被重读几次都按旧算法
            #（计费输入等于输入）计价并继续留空，不让历史换口径。
            legacy = {row[0] for row in ledger.execute(
                "SELECT model_type FROM usage_events WHERE run_id = ? AND billable_input_tokens IS NULL",
                (run_id,),
            )}
            ledger.execute("DELETE FROM usage_events WHERE run_id = ?", (run_id,))

            def priced(event):
                model_type, channel, model_id, raw_input, output_tokens, cache_read, cache_write, reasoning, billable = event
                return (run_id, model_type, channel, model_id, session_id, cwd,
                        created_at, updated_at, raw_input, output_tokens,
                        cache_read, cache_write, reasoning,
                        _cost(price, channel, model_id, created_at,
                              raw_input if model_type in legacy else billable,
                              output_tokens, cache_read, cache_write),
                        parent, None if model_type in legacy else billable)

            ledger.executemany(INSERT, [priced(event) for event in events])
            if run_id in known:
                updated += 1
            else:
                added += 1
        ledger.commit()

        aux_added = _sync_aux(ledger, price, Path(sessions_db))
        backfilled = _backfill(ledger, price)
        aux_backfilled = _backfill_aux(ledger, price)
        ledger.commit()
        return SyncResult(
            added=added, updated=updated, backfilled=backfilled,
            aux_added=aux_added, aux_backfilled=aux_backfilled,
        )
    finally:
        ledger.close()


def _sync_aux(ledger: sqlite3.Connection, price: Optional[PriceSource], sessions_db: Path) -> int:
    """把宿主层裸调用原始记录同步进辅助账本；主 run 账本表完全不动。"""
    if not sessions_db.exists():
        return 0
    source = _open_readonly(sessions_db)
    try:
        try:
            rows = source.execute(AUX_SELECT).fetchall()
        except sqlite3.OperationalError:  # 还没记录过辅助调用
            return 0
    finally:
        source.close()
    known = {row[0] for row in ledger.execute("SELECT request_id FROM aux_usage_events")}
    added = 0
    for (request_id, occurred_at, session_id, cwd, model_type, purpose,
         channel, model_id, provider, input_tokens, output_tokens,
         cache_read, cache_write, reasoning) in rows:
        if request_id in known:
            continue
        billable = billable_input(int(input_tokens or 0), int(cache_read or 0), provider)
        cost = _cost(
            price, channel, model_id, int(occurred_at),
            billable, int(output_tokens or 0), int(cache_read or 0), int(cache_write or 0),
        )
        ledger.execute(
            AUX_INSERT,
            (
                request_id, int(occurred_at), session_id, cwd, model_type, purpose,
                channel, model_id, int(input_tokens or 0), int(output_tokens or 0),
                int(cache_read or 0), int(cache_write or 0), int(reasoning or 0),
                billable, cost,
            ),
        )
        added += 1
    return added


def _open_readonly(path: Path) -> sqlite3.Connection:
    uri = Path(path).as_uri() + "?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=10)


def _add_missing_columns(ledger: sqlite3.Connection) -> None:
    """旧账本补上后来加的列（都可空）；`CREATE TABLE IF NOT EXISTS` 不会改已存在的表。"""
    columns = {row[1] for row in ledger.execute("PRAGMA table_info(usage_events)")}
    for name, kind in (("parent_session_id", "TEXT"), ("billable_input_tokens", "INTEGER")):
        if name not in columns:
            ledger.execute(f"ALTER TABLE usage_events ADD COLUMN {name} {kind}")


def _runs(source: sqlite3.Connection, known: Dict[str, float]) -> Iterable[Tuple]:
    """账本里没有、或入库后又更新过的终态 run；坏行跳过，不让一条脏数据卡住整个账本。

    先只读轻量列筛出待入账的 run，再逐个取 `run_data`，账本越积越多时不必每次解析整库历史。
    """
    try:
        rows = source.execute(SELECT_RUN_IDS, TERMINAL_STATUSES).fetchall()
    except sqlite3.OperationalError as exc:  # 库还没有 Agno 的表
        logger.debug("读取 agno_runs 失败：%s", exc)
        return
    for run_id, session_id, created_at, updated_at in rows:
        if run_id in known and updated_at <= known[run_id]:
            continue
        try:
            raw = source.execute(SELECT_RUN_DATA, (run_id,)).fetchone()
            data = json.loads(raw[0] or "{}")
        except (TypeError, ValueError):
            logger.warning("跳过无法解析的 run_data：%s", run_id)
            continue
        copied_from = data.get("forked_from_session_id")
        if copied_from and copied_from != session_id:
            # 会话分叉复制来的轮次：用量已在原会话入账，不重复计。
            continue
        metadata = data.get("metadata")
        parent = metadata.get("aaa_parent_session_id") if isinstance(metadata, dict) else None
        yield (run_id, session_id, created_at, updated_at, data, parent)


def _cwd_map(source: sqlite3.Connection) -> Dict[str, str]:
    """session_id → cwd；索引表不存在时返回空（旧库/未使用时）。"""
    try:
        rows = source.execute(
            "SELECT session_id, cwd FROM aaa_cwd_session ORDER BY seq"
        ).fetchall()
    except sqlite3.OperationalError:
        return {}
    return {session_id: cwd for session_id, cwd in rows}


def _resolve_event_channel(
    metadata: Dict,
    model_type: str,
    model_id: str,
) -> Optional[str]:
    """按「未知不猜」原则解析单条 metrics 的真实渠道。

    - 非主对话独立角色（如 `memory_model`）优先按 `role_channels[base_type]` 归因；
    - 主对话（`model` / `model:2` 等）按 `model_channels[model_id]` 归因，若该值显式为
      `None`（跨渠道同名歧义）或缺失则记 `None`（未定价），绝不回落主渠道猜测；
    - 未携带新归因字段的旧 run 仍兼容读取单值 `metadata["channel"]`。
    - 委派子任务（带 `aaa_model_channels`）没有角色表：不分角色，一律按
      `aaa_model_channels[model_id]` 归因；这个键带 `aaa_` 前缀，只留在 run metadata 里，
      不进返回给模型的行。
    """
    delegated = metadata.get("aaa_model_channels")
    if isinstance(delegated, dict):
        channel = delegated.get(model_id)
        return channel if isinstance(channel, str) and channel else None

    role_channels = metadata.get("role_channels")
    model_channels = metadata.get("model_channels")
    has_new_attribution = isinstance(role_channels, dict) or isinstance(model_channels, dict)
    base_type = model_type.split(":", 1)[0]

    if base_type != "model":
        if base_type in ("compaction_model", "session_summary_model"):
            # 这两个内部角色复用主 Agent 的模型与 fallback 表，按 model_channels 归因。
            if isinstance(model_channels, dict):
                val = model_channels.get(model_id)
                return val if isinstance(val, str) and val else None
            fallback = metadata.get("channel")
            return fallback if isinstance(fallback, str) and fallback else None
        if isinstance(role_channels, dict) and base_type in role_channels:
            val = role_channels[base_type]
            return val if isinstance(val, str) and val else None
        if has_new_attribution:
            return None
        fallback = metadata.get("channel")
        return fallback if isinstance(fallback, str) and fallback else None

    if isinstance(model_channels, dict):
        if model_id in model_channels:
            val = model_channels[model_id]
            return val if isinstance(val, str) and val else None
        return None

    fallback = metadata.get("channel")
    return fallback if isinstance(fallback, str) and fallback else None


def _detail_events(metadata: Dict, metrics: Dict, slot_prefix: str = "") -> List[Tuple]:
    """把 RunMetrics.details（按模型类型分槽）展开为账本事件。"""
    details = metrics.get("details") or {}
    events: List[Tuple] = []
    if not isinstance(details, dict) or not details:
        return events
    for model_type, entries in details.items():
        for index, entry in enumerate(entries or []):
            # A native role can list multiple models (e.g. after fallback). Keep
            # the first role key unchanged and put additional models in distinct
            # slots of the existing (run_id, model_type) primary key.
            slot = str(model_type) if not index else f"{model_type}:{index + 1}"
            if slot_prefix:
                slot = f"{slot_prefix}:{slot}"
            model_id = str(entry.get("id") or "")
            channel = _resolve_event_channel(metadata, slot, model_id)
            event = _event(slot, channel, model_id, entry)
            if event:
                events.append(event)
    return events


def _events(run_data: Dict) -> List[Tuple]:
    """一次 run 拆成「每个模型角色一行（含独立渠道归因）」；没有用量时返回空列表。"""
    if not isinstance(run_data, dict):
        return []
    raw_metadata = run_data.get("metadata")
    metadata = raw_metadata if isinstance(raw_metadata, dict) else {}

    metrics = run_data.get("metrics") or {}
    events = _detail_events(metadata, metrics)
    if not events and isinstance(metrics.get("steps"), dict):
        # Workflow run 的 metrics 是 WorkflowMetrics：真正用量在每步的 StepMetrics.metrics.details。
        for step_name, step_data in metrics["steps"].items():
            if not isinstance(step_data, dict):
                continue
            step_metrics = step_data.get("metrics")
            if not isinstance(step_metrics, dict):
                continue
            events.extend(_detail_events(metadata, step_metrics, str(step_name)))
            if isinstance(step_metrics.get("details"), dict) and step_metrics.get("details"):
                continue
            model_id = str(step_metrics.get("id") or "")
            if model_id:
                slot = f"{step_name}:model"
                channel = _resolve_event_channel(metadata, slot, model_id)
                event = _event(slot, channel, model_id, step_metrics)
                if event:
                    events.append(event)
    if not events:
        model_id = str(run_data.get("model") or "")
        channel = _resolve_event_channel(metadata, "model", model_id)
        event = _event("model", channel, model_id, metrics)
        if event:
            events.append(event)
    return events


def _event(model_type: str, channel: Optional[str], model_id: str, metrics: Dict) -> Optional[Tuple]:
    tokens = (
        int(metrics.get("input_tokens") or 0),
        int(metrics.get("output_tokens") or 0),
        int(metrics.get("cache_read_tokens") or 0),
        int(metrics.get("cache_write_tokens") or 0),
    )
    if not any(tokens) or not model_id:
        return None
    return (model_type, channel, model_id, *tokens, int(metrics.get("reasoning_tokens") or 0),
            billable_input(tokens[0], tokens[2], metrics.get("provider")))


def _cost(
    price: Optional[PriceSource],
    channel: Optional[str],
    model_id: str,
    created_at: int,
    billable_input_tokens: int,
    output_tokens: int,
    cache_read: int,
    cache_write: int,
) -> Optional[float]:
    """`billable_input_tokens` 是扣掉已含缓存读之后的计费输入，缓存读只按缓存读单价收一次。"""
    if price is None or not channel:
        return None
    try:
        cost = price(channel, model_id)
    except Exception:  # 取价失败不该阻断入账
        logger.exception("取价失败：%s/%s", channel, model_id)
        return None
    return cost_of(cost, billable_input_tokens, output_tokens, cache_read, cache_write,
                   datetime.fromtimestamp(created_at))


def _backfill(ledger: sqlite3.Connection, price: Optional[PriceSource]) -> int:
    """只补空：未定价且现在有价的行，按各自发生时刻的峰谷重算；升级前入账的行没有计费输入，沿用旧算法。"""
    if price is None:
        return 0
    rows = ledger.execute(
        "SELECT run_id, model_type, channel, model_id, created_at,"
        " COALESCE(billable_input_tokens, input_tokens), output_tokens, cache_read_tokens, cache_write_tokens"
        " FROM usage_events WHERE cost_total IS NULL AND channel IS NOT NULL"
    ).fetchall()
    filled = 0
    for run_id, model_type, channel, model_id, created_at, inp, out, read, write in rows:
        try:
            cost = price(channel, model_id)
        except Exception:
            logger.exception("取价失败：%s/%s", channel, model_id)
            continue
        if cost is None:
            continue
        value = cost_of(cost, inp, out, read, write, datetime.fromtimestamp(created_at))
        if value is None:
            continue
        ledger.execute(
            "UPDATE usage_events SET cost_total = ? WHERE run_id = ? AND model_type = ?",
            (value, run_id, model_type),
        )
        filled += 1
    return filled


def _backfill_aux(ledger: sqlite3.Connection, price: Optional[PriceSource]) -> int:
    """辅助账本同样只补未定价空值。"""
    if price is None:
        return 0
    rows = ledger.execute(
        "SELECT request_id, channel, model_id, occurred_at,"
        " COALESCE(billable_input_tokens, input_tokens), output_tokens, cache_read_tokens, cache_write_tokens"
        " FROM aux_usage_events WHERE cost_total IS NULL AND channel IS NOT NULL"
    ).fetchall()
    filled = 0
    for request_id, channel, model_id, occurred_at, inp, out, read, write in rows:
        try:
            cost = price(channel, model_id)
        except Exception:
            logger.exception("取价失败：%s/%s", channel, model_id)
            continue
        if cost is None:
            continue
        value = cost_of(cost, inp, out, read, write, datetime.fromtimestamp(occurred_at))
        if value is None:
            continue
        ledger.execute(
            "UPDATE aux_usage_events SET cost_total = ? WHERE request_id = ?",
            (value, request_id),
        )
        filled += 1
    return filled
