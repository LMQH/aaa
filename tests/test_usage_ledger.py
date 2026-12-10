"""账本对「会话累计用量」的支撑：委派归属、分叉继承、缓存读只收一次、旧库迁移、增量同步。"""

import json
import sqlite3
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from aaa.model.provider import Cost
from aaa.usage import ledger, report
from aaa.usage.cost import billable_input

AT = datetime(2026, 12, 10, 12, 0)
CREATED = int(AT.timestamp())

# 升级前的账本形状：没有 `parent_session_id` 与 `billable_input_tokens`。
LEDGER_BEFORE_UPGRADE = """
CREATE TABLE usage_events (
    run_id TEXT NOT NULL, model_type TEXT NOT NULL, channel TEXT, model_id TEXT NOT NULL,
    session_id TEXT NOT NULL, cwd TEXT, created_at INTEGER NOT NULL, run_updated_at INTEGER NOT NULL,
    input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL, cache_read_tokens INTEGER NOT NULL,
    cache_write_tokens INTEGER NOT NULL, reasoning_tokens INTEGER NOT NULL, cost_total REAL,
    PRIMARY KEY (run_id, model_type)
);
"""


def _create_runs_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE agno_runs (
            run_id TEXT PRIMARY KEY, session_id TEXT, status TEXT,
            created_at INTEGER, updated_at INTEGER, run_data JSON
        );
        """
    )
    conn.commit()
    conn.close()


def _add_run(path, run_id, session_id, *, inp=1000, out=500, read=0, model="deepseek-flash", role="model",
             provider="OpenAI", metadata=None):
    """往临时的 `agno_runs` 写一条带用量的终态 run；`provider` 是 Agno 记的协议名。"""
    data = {
        "run_id": run_id, "model": model,
        "metrics": {"details": {role: [{
            "id": model, "provider": provider, "input_tokens": inp, "output_tokens": out,
            "cache_read_tokens": read, "total_tokens": inp + out,
        }]}},
        "metadata": metadata or {},
    }
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT OR REPLACE INTO agno_runs VALUES (?, ?, ?, ?, ?, ?)",
        (run_id, session_id, "COMPLETED", CREATED, CREATED, json.dumps(data)),
    )
    conn.commit()
    conn.close()


def _touch(path, run_id):
    """让账本认为这个 run 更新过，下次同步会重读它。"""
    conn = sqlite3.connect(path)
    try:
        conn.execute("UPDATE agno_runs SET updated_at = updated_at + 5 WHERE run_id = ?", (run_id,))
        conn.commit()
    finally:
        conn.close()


def _price(channel, model):
    return Cost(input=1.0, output=2.0, cache_read=0.1)


def _rows(usage_db):
    conn = sqlite3.connect(usage_db)
    try:
        return conn.execute(
            "SELECT run_id, input_tokens, cache_read_tokens, billable_input_tokens, cost_total"
            " FROM usage_events ORDER BY run_id"
        ).fetchall()
    finally:
        conn.close()


def _legacy_row(run_id, tokens, cost):
    """升级前入账的一行：`(输入, 输出, 缓存读)` 与按旧算法算好的金额（可以为空）。"""
    inp, out, read = tokens
    return (
        "INSERT INTO usage_events VALUES (?, 'model', 'deepseek', 'deepseek-flash', 's1', NULL,"
        " ?, ?, ?, ?, ?, 0, 0, ?)", (run_id, CREATED, CREATED, inp, out, read, cost),
    )


class LedgerSourceTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory(prefix="aaa-usage-ledger-")
        self.addCleanup(directory.cleanup)
        self.dir = Path(directory.name)
        self.main = self.dir / "sessions.db"
        self.delegated = self.dir / "delegation-runs.db"
        self.usage = self.dir / "usage.db"
        for path in (self.main, self.delegated):
            _create_runs_db(path)

    def _ledger_before_upgrade(self, *rows) -> None:
        conn = sqlite3.connect(self.usage)
        conn.executescript(LEDGER_BEFORE_UPGRADE)
        for row in rows:
            conn.execute(*row)
        conn.commit()
        conn.close()

    def test_delegated_runs_roll_up_to_the_parent_session(self) -> None:
        _add_run(self.main, "main-1", "s1", metadata={"channel": "deepseek"})
        _add_run(
            self.delegated, "child-1", "random-child-session", inp=300, out=20, read=100, model="worker-model",
            metadata={"aaa_parent_session_id": "s1", "aaa_model_channels": {"worker-model": "deepseek"}},
        )
        # Team 子任务的 metrics 按成员分组：没有角色表，照样按模型归因。
        _add_run(
            self.delegated, "team-1", "random-team-session", inp=100, out=10, model="member-model", role="reviewer",
            metadata={"aaa_parent_session_id": "s1", "aaa_model_channels": {"member-model": "deepseek"}},
        )

        # 委派库由调用方显式传入，不传就只入账主库。
        self.assertEqual(ledger.sync(_price, self.main, self.usage).added, 1)
        self.assertEqual(ledger.session_totals("s1", self.usage).usage, (1000, 500, 0, 0))

        self.assertEqual(ledger.sync(_price, self.main, self.usage, self.delegated).added, 2)
        totals = ledger.session_totals("s1", self.usage)
        self.assertEqual(totals.usage, (1400, 530, 100, 0))
        # 子任务的 100 个缓存读已含在 300 个输入里：输入单价只收剩下的 200 个。
        self.assertAlmostEqual(totals.cost, (1000 + 500 * 2 + 200 + 20 * 2 + 100 * 0.1 + 100 + 10 * 2) / 1e6)
        self.assertEqual(ledger.sync(_price, self.main, self.usage, self.delegated).touched, 0)

    def test_cache_reads_are_billed_once(self) -> None:
        _add_run(self.main, "inclusive", "s1", read=400, metadata={"channel": "deepseek"})
        _add_run(self.main, "exclusive", "s1", read=400, provider="Anthropic", metadata={"channel": "deepseek"})
        ledger.sync(_price, self.main, self.usage)
        # token 照原样入账；只有计费用的输入按协议扣掉缓存读。
        self.assertEqual([row[:4] for row in _rows(self.usage)], [
            ("exclusive", 1000, 400, 1000),
            ("inclusive", 1000, 400, 600),
        ])
        self.assertAlmostEqual(_rows(self.usage)[0][4], (1000 + 500 * 2 + 400 * 0.1) / 1e6)
        self.assertAlmostEqual(_rows(self.usage)[1][4], (600 + 500 * 2 + 400 * 0.1) / 1e6)

    def test_new_unpriced_rows_are_backfilled_with_billable_input(self) -> None:
        _add_run(self.main, "r1", "s1", read=400, metadata={"channel": "deepseek"})
        ledger.sync(None, self.main, self.usage)
        self.assertIsNone(_rows(self.usage)[0][4])
        result = ledger.sync(_price, self.main, self.usage)
        self.assertEqual(result.backfilled, 1)
        self.assertAlmostEqual(_rows(self.usage)[0][4], (600 + 500 * 2 + 400 * 0.1) / 1e6)

    def test_ledger_from_before_the_columns_keeps_its_history(self) -> None:
        self._ledger_before_upgrade(
            _legacy_row("old-priced", (1000, 500, 400), 0.5),
            _legacy_row("old-unpriced", (7, 3, 0), None),
        )
        _add_run(self.main, "main-1", "s2", read=400, metadata={"channel": "deepseek"})

        ledger.sync(_price, self.main, self.usage, self.delegated)

        conn = sqlite3.connect(self.usage)
        try:
            columns = {row[1] for row in conn.execute("PRAGMA table_info(usage_events)")}
        finally:
            conn.close()
        self.assertLessEqual({"parent_session_id", "billable_input_tokens"}, columns)
        self.assertEqual(ledger.session_totals("s1", self.usage).usage, (1007, 503, 400, 0))
        # 历史不动：已有金额原样保留；旧的未定价行补价时沿用旧算法，不回头改口径。
        rows = _rows(self.usage)
        self.assertEqual([row[:4] for row in rows], [
            ("main-1", 1000, 400, 600),
            ("old-priced", 1000, 400, None),
            ("old-unpriced", 7, 0, None),
        ])
        self.assertAlmostEqual(rows[0][4], (600 + 500 * 2 + 400 * 0.1) / 1e6)
        self.assertEqual(rows[1][4], 0.5)
        self.assertAlmostEqual(rows[2][4], (7 + 3 * 2) / 1e6)
        self.assertEqual(ledger.session_totals("never-seen", self.usage).cost, None)

    def test_rows_from_before_the_upgrade_keep_the_old_formula_when_reread(self) -> None:
        _add_run(self.main, "r1", "s1", inp=1000, out=500, read=900, metadata={"channel": "deepseek"})
        old_formula = (1000 + 500 * 2 + 900 * 0.1) / 1e6
        self._ledger_before_upgrade(_legacy_row("r1", (1000, 500, 900), old_formula))

        # run 被重读（例如 /redo 改了它的更新时间）：仍是旧算法、计费输入继续留空；重读几次都一样。
        for _ in range(2):
            _touch(self.main, "r1")
            result = ledger.sync(_price, self.main, self.usage)
            self.assertEqual((result.added, result.updated), (0, 1))
            row = _rows(self.usage)[0]
            self.assertEqual(row[:4], ("r1", 1000, 900, None))
            self.assertAlmostEqual(row[4], old_formula)

        # 升级后入账的行重读时照常按新算法重算。
        _add_run(self.main, "r2", "s2", inp=1000, out=500, read=900, metadata={"channel": "deepseek"})
        ledger.sync(_price, self.main, self.usage)
        _touch(self.main, "r2")
        ledger.sync(_price, self.main, self.usage)
        self.assertEqual(_rows(self.usage)[1][:4], ("r2", 1000, 900, 100))
        self.assertAlmostEqual(_rows(self.usage)[1][4], (100 + 500 * 2 + 900 * 0.1) / 1e6)

    def test_sync_rereads_only_runs_that_changed(self) -> None:
        _add_run(self.main, "r1", "s1")
        _add_run(self.main, "r2", "s2")
        ledger.sync(_price, self.main, self.usage)

        def damage(event: str) -> None:
            conn = sqlite3.connect(self.main)
            conn.execute(f"UPDATE agno_runs SET {event} WHERE run_id = 'r1'")
            conn.commit()
            conn.close()

        # 已入账且没更新的 run 不再读 run_data：坏数据碰不到，整库历史也不必每次重新解析。
        damage("run_data = 'not json'")
        with self.assertNoLogs("aaa.usage.ledger", level="WARNING"):
            self.assertEqual(ledger.sync(_price, self.main, self.usage).touched, 0)

        # 同一 run 更新过才重读，这时坏数据要被看见，不能静默沿用旧账。
        damage("updated_at = updated_at + 5")
        with self.assertLogs("aaa.usage.ledger", level="WARNING"):
            ledger.sync(_price, self.main, self.usage)

    def test_session_totals_without_ledger_are_zero(self) -> None:
        self.assertEqual(ledger.session_totals("s1", self.dir / "missing.db"), ledger.SessionTotals())

    def test_fork_inheritance_is_recorded_once_and_added_on_backfill(self) -> None:
        ledger.record_base("forked", (1000, 500, 100, 0), 0.0025, self.usage)
        ledger.record_base("unpriced", (5, 1, 0, 0), None, self.usage)
        # 还没有自己跑过的 run：回填出来的就是继承值。
        self.assertEqual(
            ledger.session_totals("forked", self.usage), ledger.SessionTotals((1000, 500, 100, 0), 0.0025))
        self.assertIsNone(ledger.session_totals("unpriced", self.usage).cost)

        _add_run(self.main, "fork-1", "forked", inp=300, out=20, read=100, metadata={"channel": "deepseek"})
        ledger.sync(_price, self.main, self.usage, self.delegated)
        totals = ledger.session_totals("forked", self.usage)
        self.assertEqual(totals.usage, (1300, 520, 200, 0))
        self.assertAlmostEqual(totals.cost, 0.0025 + (200 + 20 * 2 + 100 * 0.1) / 1e6)
        # 继承来的不是新花的钱：周期报表只算它自己的 run。
        data = report.report("day", now=AT, usage_db=self.usage)
        self.assertEqual(len(data.rows), 1)
        self.assertAlmostEqual(data.cost, (200 + 20 * 2 + 100 * 0.1) / 1e6)


class BillableInputTest(unittest.TestCase):
    def test_inclusive_protocols_drop_cache_reads_and_exclusive_keep_input(self) -> None:
        self.assertEqual(billable_input(1000, 400, "OpenAI"), 600)
        self.assertEqual(billable_input(1000, 400, "anthropic"), 1000)
        self.assertEqual(billable_input(1000, 0, None), 1000)
        self.assertEqual(billable_input(100, 400, "OpenAI"), 0)  # 缓存读比输入还多时不出负数


class CostEventsTest(unittest.TestCase):
    def test_priced_models_are_summed_and_all_unpriced_is_none(self) -> None:
        events = [("deepseek", "a", 1_000_000, 0, 0, 0, "OpenAI"), (None, "unknown", 500, 500, 0, 0, "OpenAI")]
        self.assertAlmostEqual(ledger.cost_events(events, _price, AT), 1.0)
        self.assertIsNone(ledger.cost_events(events[1:], _price, AT))
        self.assertIsNone(ledger.cost_events(events, None, AT))

    def test_cache_reads_are_not_charged_at_the_input_price(self) -> None:
        cached = [("deepseek", "a", 1_000_000, 0, 400_000, 0, "OpenAI")]
        self.assertAlmostEqual(ledger.cost_events(cached, _price, AT), 0.6 + 0.04)
        # 输入本身不含缓存读的协议不扣。
        exclusive = [("deepseek", "a", 1_000_000, 0, 400_000, 0, "Anthropic")]
        self.assertAlmostEqual(ledger.cost_events(exclusive, _price, AT), 1.0 + 0.04)
