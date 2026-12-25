"""辅助调用记账、用量模型类型页签与输入预测/回顾纯逻辑回归。"""

import json
import sqlite3
import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from agno.metrics import MessageMetrics
from agno.models.message import Message
from prompt_toolkit.auto_suggest import AutoSuggest, Suggestion
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.document import Document
from prompt_toolkit.history import InMemoryHistory

from aaa.cli.prediction import (
    NO_PREDICTION,
    PredictionAutoSuggest,
    PredictionStore,
    apply_prediction_suggestion,
    clean_prediction,
    prediction_messages,
)
from aaa.cli.recap import clean_recap, recap_messages
from aaa.config.settings import BY_PATH
from aaa.model.provider import Channel, ChannelModel, Cost
from aaa.runtime.auxiliary import recent_messages, record_response_usage
from aaa.sessions import aux_usage
from aaa.usage import ledger, report

AT = datetime(2026, 12, 10, 12, 0)
CREATED = int(AT.timestamp())


def _price(channel, model):
    return Cost(input=1.0, output=2.0, cache_read=0.1)


def _create_run_tables(path: Path) -> None:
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


def _add_run(path: Path, run_id: str, session_id: str, *, role: str = "model",
             model: str = "chat-main", inp: int = 100, out: int = 20, provider: str = "OpenAI",
             metadata=None) -> None:
    data = {
        "run_id": run_id,
        "model": model,
        "metrics": {"details": {role: [{
            "id": model, "provider": provider, "input_tokens": inp, "output_tokens": out,
            "cache_read_tokens": 0, "total_tokens": inp + out,
        }]}},
        "metadata": metadata or {"channel": "deepseek"},
    }
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT OR REPLACE INTO agno_runs VALUES (?, ?, ?, ?, ?, ?)",
        (run_id, session_id, "COMPLETED", CREATED, CREATED, json.dumps(data)),
    )
    conn.commit()
    conn.close()


class AuxUsageLedgerTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = TemporaryDirectory(prefix="aaa-aux-usage-")
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.sessions = self.dir / "sessions.db"
        self.usage = self.dir / "usage.db"
        _create_run_tables(self.sessions)

    def _record(self, **overrides):
        values = dict(
            session_id="s1",
            cwd="/work",
            model_type="tiny",
            purpose="title",
            channel="deepseek",
            model_id="tiny-model",
            provider="openai",
            usage=(100, 20, 0, 0),
            reasoning_tokens=0,
            occurred_at=CREATED,
            db_file=self.sessions,
        )
        values.update(overrides)
        return aux_usage.record(**values)

    def test_aux_usage_syncs_prices_and_filters_by_model_type(self) -> None:
        self.assertTrue(self._record(model_type="tiny", purpose="title"))
        self.assertTrue(self._record(model_type="judge", purpose="goal_judge", model_id="judge-model"))
        _add_run(self.sessions, "r-chat", "s1", role="model", model="chat-main")
        _add_run(self.sessions, "r-memory", "s1", role="memory_model", model="mem-model")
        self._record(session_id="s1", model_type="tiny", purpose="recap", usage=(50, 10, 0, 0))

        result = ledger.sync(_price, self.sessions, self.usage)
        self.assertEqual(result.added, 2)
        self.assertEqual(result.aux_added, 3)

        totals = ledger.session_totals("s1", self.usage)
        self.assertEqual(totals.usage, (100 + 100 + 50 + 100 + 100, 20 + 20 + 10 + 20 + 20, 0, 0))

        # 每个模型类型页签只看自己的分组：run 的 model/compaction 归 chat，memory_model 归 memory。
        tiny = report.series("day", now=AT, usage_db=self.usage, model_type="tiny")
        self.assertEqual(tiny.tokens, (100 + 20) + (50 + 10))
        judge = report.report("day", now=AT, usage_db=self.usage, model_type="judge")
        self.assertEqual(judge.tokens, 120)
        memory = report.report("day", now=AT, usage_db=self.usage, model_type="memory")
        self.assertEqual(memory.tokens, 120)
        chat = report.report("day", now=AT, usage_db=self.usage, model_type="chat")
        self.assertEqual(chat.tokens, 120)
        embed = report.report("day", now=AT, usage_db=self.usage, model_type="knowledge_embed")
        self.assertEqual(embed.rows, [])
        all_rows = report.report("day", now=AT, usage_db=self.usage)
        self.assertEqual(all_rows.tokens, 540)
        self.assertEqual(report.summary_all(self.usage, now=AT).tokens, 540)
        self.assertEqual(report.summary_all(self.usage, now=AT, model_type="tiny").tokens, 180)

    def test_aux_unpriced_rows_are_backfilled(self) -> None:
        self._record(model_type="tiny", purpose="prediction")
        first = ledger.sync(None, self.sessions, self.usage)
        self.assertEqual(first.aux_added, 1)
        self.assertEqual(report.report("day", now=AT, usage_db=self.usage, model_type="tiny").unpriced, 1)
        second = ledger.sync(_price, self.sessions, self.usage)
        self.assertEqual(second.aux_added, 0)
        self.assertEqual(second.aux_backfilled, 1)
        data = report.report("day", now=AT, usage_db=self.usage, model_type="tiny")
        self.assertEqual(data.unpriced, 0)
        self.assertAlmostEqual(data.cost, (100 + 20 * 2) / 1e6)

    def test_zero_usage_is_not_recorded(self) -> None:
        self.assertFalse(self._record(usage=(0, 0, 0, 0)))
        self.assertEqual(aux_usage.records(self.sessions), [])

    def test_compaction_and_session_summary_roles_use_main_model_channels(self) -> None:
        metadata = {
            "channel": "alpha",
            "role_channels": {"model": "alpha", "memory_model": "beta"},
            "model_channels": {"chat-a": "alpha", "chat-b": "beta"},
        }
        events = ledger._events({
            "metadata": metadata,
            "metrics": {"details": {
                "model": [{"id": "chat-a", "provider": "OpenAI", "input_tokens": 10, "output_tokens": 5}],
                "compaction_model": [{"id": "chat-a", "provider": "OpenAI", "input_tokens": 7, "output_tokens": 3}],
                "session_summary_model": [{"id": "chat-b", "provider": "OpenAI", "input_tokens": 4, "output_tokens": 2}],
            }},
        })
        channels = {event[0]: event[1] for event in events}
        self.assertEqual(channels["compaction_model"], "alpha")
        self.assertEqual(channels["session_summary_model"], "beta")

    def test_backfill_price_error_does_not_abort_other_rows(self) -> None:
        self._record(model_type="tiny", purpose="title", channel="bad", model_id="m1")
        self._record(model_type="judge", purpose="goal_judge", channel="good", model_id="m2")
        ledger.sync(None, self.sessions, self.usage)

        def price(channel, model):
            if channel == "bad":
                raise RuntimeError("price cache broken")
            return _price(channel, model)

        result = ledger.sync(price, self.sessions, self.usage)
        self.assertEqual(result.aux_backfilled, 1)
        bad = report.report("day", now=AT, usage_db=self.usage, model_type="tiny")
        good = report.report("day", now=AT, usage_db=self.usage, model_type="judge")
        self.assertIsNone(bad.cost)
        self.assertIsNotNone(good.cost)

    def test_session_totals_reads_unsynced_old_ledger_without_parent_column(self) -> None:
        conn = sqlite3.connect(self.usage)
        try:
            conn.executescript(
                """
                CREATE TABLE usage_events (
                    run_id TEXT NOT NULL, model_type TEXT NOT NULL, channel TEXT,
                    model_id TEXT NOT NULL, session_id TEXT NOT NULL, cwd TEXT,
                    created_at INTEGER NOT NULL, run_updated_at INTEGER NOT NULL,
                    input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL,
                    cache_read_tokens INTEGER NOT NULL, cache_write_tokens INTEGER NOT NULL,
                    reasoning_tokens INTEGER NOT NULL, cost_total REAL,
                    PRIMARY KEY (run_id, model_type)
                );
                INSERT INTO usage_events VALUES
                    ('old', 'model', 'deepseek', 'm', 's1', NULL, 1, 1, 30, 4, 2, 0, 0, 0.01);
                """
            )
        finally:
            conn.close()
        totals = ledger.session_totals("s1", self.usage)
        self.assertEqual(totals.usage, (30, 4, 2, 0))
        self.assertAlmostEqual(totals.cost, 0.01)

    def test_record_response_usage_extracts_provider_metrics(self) -> None:
        model = ChannelModel(id="tiny-model", context_window=1000)
        channel = Channel(id="deepseek", api="openai", base_url="", api_key="", models=(model,))
        usage = MessageMetrics(
            input_tokens=100, output_tokens=20, cache_read_tokens=30, cache_write_tokens=5,
            reasoning_tokens=7,
        )
        response = SimpleNamespace(response_usage=usage)
        with mock.patch.object(aux_usage, "record", return_value=True) as save:
            self.assertTrue(record_response_usage(
                response, channel=channel, model=model, model_type="judge",
                purpose="goal_judge", session_id="s1", cwd="/work",
            ))
        kwargs = save.call_args.kwargs
        self.assertEqual(kwargs["usage"], (100, 20, 30, 5))
        self.assertEqual(kwargs["reasoning_tokens"], 7)
        self.assertEqual(kwargs["provider"], "openai")
        self.assertEqual((kwargs["channel"], kwargs["model_id"]), ("deepseek", "tiny-model"))
        self.assertFalse(record_response_usage(
            SimpleNamespace(response_usage=None), channel=channel, model=model,
            model_type="tiny", purpose="recap", session_id="s1", cwd=None,
        ))


class RecentMessagesTest(unittest.TestCase):
    def test_recent_messages_filters_roles_and_trims_by_chars(self) -> None:
        messages = [
            Message(role="system", content="sys"),
            Message(role="user", content="a" * 250),
            Message(role="assistant", content="b" * 250),
            Message(role="tool", content="tool result"),
            Message(role="user", content="最新问题"),
            Message(role="assistant", content="最新回答"),
        ]
        session = SimpleNamespace(get_messages=lambda **kwargs: messages)
        runnable = SimpleNamespace(db=SimpleNamespace(get_session=lambda *a, **k: session))
        settings = SimpleNamespace(get=lambda path: {
            "aux.context_messages": 3,
            "aux.context_chars": 10,
        }[path])
        result = recent_messages(runnable, "s1", settings)
        self.assertEqual([m.role for m in result], ["user", "assistant"])
        self.assertEqual([m.content for m in result], ["最新问题", "最新回答"])
        self.assertEqual(len(result), 2)

    def test_long_assistant_reply_keeps_latest_user_and_starts_with_user(self) -> None:
        messages = [
            Message(role="user", content="最新问题"),
            Message(role="assistant", content="回" * 500),
        ]
        session = SimpleNamespace(get_messages=lambda **kwargs: messages)
        runnable = SimpleNamespace(db=SimpleNamespace(get_session=lambda *a, **k: session))
        settings = SimpleNamespace(get=lambda path: {
            "aux.context_messages": 10,
            "aux.context_chars": 200,
        }[path])
        result = recent_messages(runnable, "s1", settings)
        self.assertEqual([m.role for m in result], ["user", "assistant"])
        self.assertEqual(result[0].content, "最新问题")
        self.assertLessEqual(sum(len(m.content) for m in result), 200)


class PredictionLogicTest(unittest.TestCase):
    def test_clean_prediction(self) -> None:
        self.assertEqual(clean_prediction("  - `推送吧`\n"), "推送吧")
        self.assertEqual(clean_prediction("“继续”"), "继续")
        self.assertIsNone(clean_prediction(NO_PREDICTION))
        self.assertIsNone(clean_prediction(""))
        self.assertIsNone(clean_prediction("x" * 501))
        self.assertIsNone(clean_prediction("$$SEC1$$"))
        self.assertIn(NO_PREDICTION, prediction_messages([])[-1].content)

    def test_autosuggest_prefers_prediction_and_matches_prefix(self) -> None:
        store = PredictionStore()
        current = ["s1"]

        class History(AutoSuggest):
            def get_suggestion(self, buffer, document):
                return Suggestion("历史建议")

        auto = PredictionAutoSuggest(
            store, History(), session_id_getter=lambda: current[0],
        )
        buffer = Buffer(history=InMemoryHistory())
        store.set("推送吧", session_id="s1")
        self.assertEqual(
            auto.get_suggestion(buffer, Document("")).text, "推送吧",
        )
        self.assertEqual(
            auto.get_suggestion(buffer, Document("推")).text, "送吧",
        )
        # 不匹配模型预测时回落到历史建议
        self.assertEqual(
            auto.get_suggestion(buffer, Document("其")).text, "历史建议",
        )
        # 会话切换后不再展示旧预测，回落到历史建议
        current[0] = "s2"
        self.assertEqual(auto.get_suggestion(buffer, Document("")).text, "历史建议")

    def test_autosuggest_ignores_non_prefix_and_cursor_not_at_end(self) -> None:
        store = PredictionStore()
        auto = PredictionAutoSuggest(store, session_id_getter=lambda: "s1")
        buffer = Buffer(history=InMemoryHistory())
        store.set("推送吧", session_id="s1")
        self.assertIsNone(auto.get_suggestion(buffer, Document("好")))
        self.assertIsNone(auto.get_suggestion(buffer, Document("推送吧")))
        self.assertIsNone(auto.get_suggestion(buffer, Document("推", cursor_position=0)))

    def test_record_usage_skips_missing_usage(self) -> None:
        self.assertEqual(clean_recap("recap: 已完成整理\n下一步可推送"), "已完成整理 下一步可推送")
        self.assertIsNone(clean_recap("   "))
        msgs = recap_messages([], goal="G", task="T")
        self.assertIn("当前目标：G", msgs[-1].content)
        self.assertIn("待办：T", msgs[-1].content)


class UsageTabsTest(unittest.TestCase):
    def test_prediction_overrides_existing_history_suggestion(self) -> None:
        # 模型预测匹配当前输入前缀时覆盖已有历史建议；不匹配时保留历史建议。
        store = PredictionStore()
        store.set("推送吧", session_id="s1")
        buffer = Buffer(history=InMemoryHistory())
        buffer.suggestion = Suggestion("送吧历史")
        self.assertTrue(apply_prediction_suggestion(buffer, store, session_id="s1"))
        self.assertEqual(buffer.suggestion.text, "推送吧")
        other = Buffer(history=InMemoryHistory(), document=Document("好"))
        other.suggestion = Suggestion("历史建议")
        self.assertFalse(apply_prediction_suggestion(other, store, session_id="s1"))
        self.assertEqual(other.suggestion.text, "历史建议")

    def test_type_tabs_cover_all_six_model_types(self) -> None:
        from aaa.cli.commands import usage as usage_mod

        self.assertEqual(usage_mod.TYPE_ORDER, ("all", *report.MODEL_TYPES))
        self.assertNotIn("subagent", usage_mod.TYPE_ORDER)
        for model_type in usage_mod.TYPE_ORDER:
            row = usage_mod._type_tabs(model_type, 100)
            text = "".join(part for _, part in row)
            self.assertIn("◆", text)
            self.assertTrue(text.endswith("Shift+Tab / Tab"))
            self.assertEqual(sum(usage_mod.display_width(part) for _, part in row), 100)
            # 快捷键提示与未选中页签样式必须区分（不能同深浅同颜色）。
            hint_style, hint_text = row[-1]
            self.assertEqual(hint_style, "class:usage.keyhint")
            self.assertIn("Shift+Tab / Tab", hint_text)
            unselected_styles = {
                style for style, part in row[:-1]
                if part.strip() and "◆" not in part
            }
            self.assertTrue(unselected_styles)
            self.assertNotIn(hint_style, unselected_styles)
            for width in (20, 30, 48):
                compact = usage_mod._type_tabs(model_type, width)
                self.assertLessEqual(sum(usage_mod.display_width(part) for _, part in compact), width)

        # 二级周期页签：选中为亮白加粗（usage.period.selected）+ ▸，右侧 ← → 用 usage.keyhint 右对齐。
        period_row = usage_mod._tabs("day", 100)
        period_text = "".join(part for _, part in period_row)
        self.assertIn("▸ 今天", period_text)
        self.assertTrue(period_text.endswith("← →"))
        self.assertEqual(sum(usage_mod.display_width(part) for _, part in period_row), 100)
        self.assertEqual(period_row[0][0], "class:usage.period.selected")
        self.assertEqual(period_row[-1][0], "class:usage.keyhint")

    def test_grouped_usage_loads_filtered_model_type(self) -> None:
        from aaa.cli.commands import usage as usage_mod

        now = datetime(2026, 11, 18, 12)
        empty = report.TimeSeries(period="day", start=now, end=now, labels=[])
        with mock.patch.object(usage_mod.report, "series", return_value=empty) as series:
            pages = usage_mod._pages("day", now, model_type="tiny")
            pages[0](80, 30)
        series.assert_called_once_with("day", now=now, model_type="tiny")


class TitleInstrumentationTest(unittest.TestCase):
    def test_generate_title_records_tiny_title_usage(self) -> None:
        from aaa.sessions import query as session_query

        model = ChannelModel(id="tiny-model", context_window=1000)
        channel = Channel(id="deepseek", api="openai", base_url="", api_key="", models=(model,))
        with mock.patch.object(
            session_query, "bare_response", return_value=SimpleNamespace(content="TAG: demo"),
        ) as call:
            self.assertEqual(
                session_query.generate_title(
                    channel, model, "hello", 60, session_id="s1", cwd="/work",
                ),
                "TAG: demo",
            )
        kwargs = call.call_args.kwargs
        self.assertEqual((kwargs["session_id"], kwargs["cwd"]), ("s1", "/work"))
        self.assertEqual((kwargs["model_type"], kwargs["purpose"]), ("tiny", "title"))


class AuxConfigKeysTest(unittest.TestCase):
    def test_defaults_and_bounds(self) -> None:
        expected = {
            "recap.enabled": True,
            "recap.idle_seconds": 240,
            "recap.timeout_seconds": 30.0,
            "prediction.enabled": True,
            "prediction.timeout_seconds": 15.0,
            "aux.context_messages": 20,
            "aux.context_chars": 6_000,
        }
        for path, value in expected.items():
            self.assertIn(path, BY_PATH)
            self.assertEqual(BY_PATH[path].default, value)
        self.assertEqual((BY_PATH["recap.idle_seconds"].minimum, BY_PATH["recap.idle_seconds"].maximum), (1, 3600))
        self.assertEqual(BY_PATH["prediction.timeout_seconds"].minimum, 1)
