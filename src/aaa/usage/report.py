"""用量报表：从账本聚合「渠道 × 模型」的 token 与金额。

只读账本，不写任何库；金额已在入账时冻结，这里只做求和与排序。
"""

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from itertools import groupby
from pathlib import Path
from typing import List, Optional

from ..config.paths import USAGE_FILE

# `/usage` 的模型类型页签顺序；embedding 两类当前无采集来源，先保留页签结构。
MODEL_TYPES = ("chat", "memory", "tiny", "judge", "knowledge_embed", "memory_embed")

_SELECT = """
SELECT channel, model_id, {bucket} AS bucket,
       SUM(input_tokens), SUM(output_tokens),
       SUM(cache_read_tokens), SUM(cache_write_tokens),
       SUM(cost_total), COUNT(*) - COUNT(cost_total), COUNT(*),
       CASE WHEN COUNT({billable}) = COUNT(*) THEN SUM({billable}) END
FROM {source}
WHERE created_at <= ? {lower_bound} {type_filter}
GROUP BY channel, model_id, bucket
ORDER BY channel, model_id, bucket
"""


def _source_sql(columns, has_aux: bool) -> str:
    """把 Agno run 账本与宿主层辅助账本归一成同一张派生表，带模型类型分组。

    run 账本里的 `memory_model` 归入 memory，其余运行内模型（主对话、压缩/摘要、
    委派子任务等）都归入 chat；辅助账本按记录的 model_type 直接分组。
    """
    billable = "billable_input_tokens" if "billable_input_tokens" in columns else "NULL"
    parent = "parent_session_id" if "parent_session_id" in columns else "NULL"
    run_group = (
        "CASE WHEN substr(model_type, 1, 12) = 'memory_model' THEN 'memory' ELSE 'chat' END"
    )
    parts = [
        "SELECT channel, model_id, created_at, input_tokens, output_tokens,"
        f" cache_read_tokens, cache_write_tokens, cost_total, {billable} AS billable_input_tokens,"
        f" session_id, {parent} AS parent_session_id, {run_group} AS model_group"
        " FROM usage_events"
    ]
    if has_aux:
        parts.append(
            "SELECT channel, model_id, occurred_at AS created_at, input_tokens, output_tokens,"
            " cache_read_tokens, cache_write_tokens, cost_total, billable_input_tokens,"
            " session_id, NULL AS parent_session_id, model_type AS model_group"
            " FROM aux_usage_events"
        )
    return "(" + " UNION ALL ".join(parts) + ")"


@dataclass(frozen=True)
class Row:
    """一个 (渠道, 模型) 的合计；`cost` 为 None 表示这批记录都未定价。"""

    channel: Optional[str]
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    cost: Optional[float] = None
    unpriced: int = 0
    requests: int = 0
    uncached_input: Optional[int] = None

    @property
    def tokens(self) -> int:
        """排序与「合计」用的口径：输入 + 输出。"""
        return self.input_tokens + self.output_tokens


class _RowTotals:
    rows: List[Row]

    @property
    def uncached_input(self) -> Optional[int]:
        total = 0
        for row in self.rows:
            if row.uncached_input is None:
                return None
            total += row.uncached_input
        return total if self.rows else None

    @property
    def tokens(self) -> int:
        return sum(row.tokens for row in self.rows)

    @property
    def input_tokens(self) -> int:
        return sum(row.input_tokens for row in self.rows)

    @property
    def output_tokens(self) -> int:
        return sum(row.output_tokens for row in self.rows)

    @property
    def cache_read_tokens(self) -> int:
        return sum(row.cache_read_tokens for row in self.rows)

    @property
    def cost(self) -> Optional[float]:
        """有价的行之和；全部未定价时为 None。"""
        priced = [row.cost for row in self.rows if row.cost is not None]
        return sum(priced) if priced else None

    @property
    def unpriced(self) -> int:
        return sum(row.unpriced for row in self.rows)

    @property
    def requests(self) -> int:
        return sum(row.requests for row in self.rows)


@dataclass(frozen=True)
class Report(_RowTotals):
    period: str
    start: datetime
    end: datetime
    rows: List[Row] = field(default_factory=list)


PERIODS = ("day", "3d", "week", "month")

BUCKET_SPEC = {
    # 每个粒度的时序桶：桶宽（秒）与桶数。
    "day": (4 * 3600, 6),
    "3d": (12 * 3600, 6),
    "week": (24 * 3600, 7),
    "month": (24 * 3600, 30),
}


def window(period: str, now: Optional[datetime] = None):
    """本地时间的自然日 / 近 3 天 / 近一周 / 近 30 天起点与当前时刻。

    各周期分别覆盖含今天在内的 1 / 3 / 7 / 30 个自然日。`all` 由 summary_all 单独处理。
    """
    now = now or datetime.now()
    start = now.replace(hour=0, minute=0, second=0, microsecond=0, fold=0)
    if period == "3d":
        return start - timedelta(days=2), now
    if period == "week":
        return start - timedelta(days=6), now
    if period == "month":
        return start - timedelta(days=29), now
    if period == "day":
        return start, now
    raise KeyError(f"未知统计周期：{period}")


@contextmanager
def _ledger(path: Path):
    if not path.exists():
        yield None, set(), False
        return
    connection = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=10)
    try:
        # 累计页的明细、日峰值和会话数须来自同一快照；旧账本可能尚未同步补列。
        connection.execute("BEGIN")
        columns = {row[1] for row in connection.execute("PRAGMA table_info(usage_events)")}
        has_aux = bool(connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'aux_usage_events'"
        ).fetchone())
        yield connection if columns else None, columns, has_aux
    finally:
        connection.close()


def _rows(connection, columns, end, start=None, buckets=None, seconds=None,
          model_type: Optional[str] = None, has_aux: bool = False) -> List[Row]:
    if connection is None:
        return []
    params = [end.timestamp()]
    if start is not None:
        params.append(start.timestamp())
    if model_type is not None:
        params.append(model_type)
    bucket = "NULL"
    if buckets is not None:
        # 先转成本地墙钟时间，再按自然日与小时分桶，避免夏令时跳时或重复小时错位。
        def bucket_index(ts):
            local = datetime.fromtimestamp(ts, start.tzinfo)
            return ((local.date() - start.date()).days * 24 + local.hour) // (seconds // 3600)

        connection.create_function("bucket_index", 1, bucket_index)
        bucket = "bucket_index(created_at)"
    sql = _SELECT.format(
        bucket=bucket,
        billable="billable_input_tokens",
        source=_source_sql(columns, has_aux),
        lower_bound="AND created_at >= ?" if start is not None else "",
        type_filter="AND model_group = ?" if model_type is not None else "",
    )
    rows = []
    for (channel, model), parts in groupby(connection.execute(sql, params), key=lambda part: part[:2]):
        inp = out = read = write = unpriced = requests = 0
        uncached = 0
        cost = None
        for _, _, index, i, o, r, w, amount, missing, count, billable in parts:
            if buckets is not None:
                buckets[index].append(BucketEntry(channel, model, i + o, amount, count))
            inp += i
            out += o
            read += r
            write += w
            unpriced += missing
            requests += count
            if amount is not None:
                cost = (cost or 0.0) + amount
            uncached = None if uncached is None or billable is None else uncached + billable
        rows.append(Row(channel, model, inp, out, read, write, cost, unpriced, requests, uncached))
    rows.sort(key=lambda row: row.tokens, reverse=True)
    return rows


def report(
    period: str = "day",
    now: Optional[datetime] = None,
    usage_db: Path = USAGE_FILE,
    *,
    model_type: Optional[str] = None,
) -> Report:
    """按周期聚合账本；账本不存在时返回空报表。`model_type=None` 表示全部类型。"""
    start, end = window(period, now)
    with _ledger(Path(usage_db)) as (connection, columns, has_aux):
        rows = _rows(connection, columns, end, start, model_type=model_type, has_aux=has_aux)
    return Report(period=period, start=start, end=end, rows=rows)


@dataclass(frozen=True)
class BucketEntry:
    """桶内一个 (渠道, 模型) 的聚合，供堆叠柱分段。"""

    channel: Optional[str]
    model: str
    tokens: int = 0
    cost: Optional[float] = None
    requests: int = 0


@dataclass(frozen=True)
class TimeSeries(_RowTotals):
    """一个粒度的时序数据：桶标签、桶内分段与全期渠道明细。"""

    period: str
    start: datetime
    end: datetime
    labels: List[str]
    buckets: List[List[BucketEntry]] = field(default_factory=list)
    rows: List[Row] = field(default_factory=list)

    @property
    def peak(self) -> int:
        return max((sum(entry.tokens for entry in bucket) for bucket in self.buckets), default=0)


def bucket_label(start: datetime, seconds: int, period: str) -> str:
    """桶起点的时间标签：今天页显小时段，3 天页显日期加时段，其余显日期。"""
    if period == "day":
        hour = start.hour
        return f"{hour:02d}-{(hour + seconds // 3600) % 24:02d}"
    if period == "3d":
        return f"{start:%m-%d %H}:00"
    return f"{start:%m-%d}"


def series(
    period: str = "day",
    now: Optional[datetime] = None,
    usage_db: Path = USAGE_FILE,
    *,
    model_type: Optional[str] = None,
) -> TimeSeries:
    """时序桶聚合 + 全期渠道明细；账本不存在时返回空序列。"""
    start, end = window(period, now)
    seconds, count = BUCKET_SPEC[period]
    labels = [
        bucket_label(start + timedelta(seconds=i * seconds), seconds, period)
        for i in range(count)
    ]
    with _ledger(Path(usage_db)) as (connection, columns, has_aux):
        if connection is None:
            return TimeSeries(period=period, start=start, end=end, labels=labels)
        buckets: List[List[BucketEntry]] = [[] for _ in range(count)]
        rows = _rows(connection, columns, end, start, buckets, seconds,
                     model_type=model_type, has_aux=has_aux)
    for bucket in buckets:
        bucket.sort(key=lambda entry: entry.tokens, reverse=True)
    return TimeSeries(period=period, start=start, end=end, labels=labels,
                      buckets=buckets, rows=rows)


_ALL_SUMMARY_SELECT = """
SELECT COUNT(DISTINCT COALESCE(parent_session_id, session_id)), COUNT(DISTINCT channel),
       MIN(created_at), MAX(created_at)
FROM {source}
WHERE created_at <= ? {type_filter}
"""

_DAILY_SELECT = """
SELECT local_day(created_at) AS day, SUM(input_tokens + output_tokens), SUM(cost_total)
FROM {source}
WHERE created_at <= ? {type_filter}
GROUP BY day
ORDER BY day
"""


@dataclass(frozen=True)
class AllSummary:
    """账本内全部可统计的累计信息；空账本时各计数字段为零、时间为 None。"""

    requests: int = 0
    sessions: int = 0
    channels: int = 0
    models: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cost: Optional[float] = None
    first_used: Optional[datetime] = None
    last_used: Optional[datetime] = None
    unpriced: int = 0
    rows: List[Row] = field(default_factory=list)
    active_days: int = 0
    peak_tokens: Optional[tuple[date, int]] = None
    peak_cost: Optional[tuple[date, float]] = None
    uncached_input: Optional[int] = None

    @property
    def tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    @property
    def days_covered(self) -> int:
        if self.first_used is None or self.last_used is None:
            return 0
        return (self.last_used.date() - self.first_used.date()).days + 1


def summary_all(
    usage_db: Path = USAGE_FILE,
    *,
    now: Optional[datetime] = None,
    model_type: Optional[str] = None,
) -> AllSummary:
    """截至当前时刻的累计信息；日峰值并列时取最早一天。"""
    end = now or datetime.now()
    params = [end.timestamp()]
    if model_type is not None:
        params.append(model_type)
    params = tuple(params)
    with _ledger(Path(usage_db)) as (connection, columns, has_aux):
        if connection is None:
            return AllSummary()
        source = _source_sql(columns, has_aux)
        type_filter = "AND model_group = ?" if model_type is not None else ""
        sessions, channels, first, last = connection.execute(
            _ALL_SUMMARY_SELECT.format(source=source, type_filter=type_filter), params
        ).fetchone()
        if first is None:
            return AllSummary()
        first_used = datetime.fromtimestamp(first, end.tzinfo)
        last_used = datetime.fromtimestamp(last, end.tzinfo)
        rows = _rows(connection, columns, end, model_type=model_type, has_aux=has_aux)
        totals = Report("all", first_used, last_used, rows)
        connection.create_function(
            "local_day", 1, lambda ts: datetime.fromtimestamp(ts, end.tzinfo).toordinal()
        )
        active_days = 0
        peak_tokens = peak_cost = None
        for day, tokens, cost in connection.execute(
            _DAILY_SELECT.format(source=source, type_filter=type_filter), params
        ):
            active_days += 1
            if peak_tokens is None or tokens > peak_tokens[1]:
                peak_tokens = (date.fromordinal(day), tokens)
            # SQLite REAL 求和可能把等额的 0.1 + 0.2 排在 0.3 前面。
            if cost is not None and (peak_cost is None or round(cost, 12) > round(peak_cost[1], 12)):
                peak_cost = (date.fromordinal(day), cost)

    return AllSummary(
        requests=totals.requests, sessions=sessions, channels=channels, models=len(rows),
        input_tokens=totals.input_tokens, output_tokens=totals.output_tokens,
        cache_read_tokens=totals.cache_read_tokens, cost=totals.cost,
        first_used=first_used, last_used=last_used, unpriced=totals.unpriced,
        rows=rows, active_days=active_days, peak_tokens=peak_tokens, peak_cost=peak_cost,
        uncached_input=totals.uncached_input,
    )
