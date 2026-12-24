"""上下文自动压缩、handoff 与生成提示文案回归。"""

import asyncio
import sqlite3
import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from agno.compaction.types import CompactionRecord, CompactionResult, CompactionStatus
from agno.metrics import ModelMetrics, RunMetrics

from aaa.cli.compaction import (
    ACTIVITY_LABELS,
    COMPACTION_LABEL,
    STAGE_LABELS,
    TOOL_FALLBACK_LABEL,
    format_compacted_detail,
    format_compaction_result,
    record_result_usage,
    should_auto_compact,
)
from aaa.cli.controller import Controller
from aaa.config.settings import APPLY_IMMEDIATE, BY_PATH, Settings
from aaa.usage import ledger, report


def _result(status, *, record=None, message=""):
    return CompactionResult(status=status, message=message, record=record)


class CompactionFormattingTest(unittest.TestCase):
    def test_every_status_has_chinese_conclusion(self) -> None:
        expected = {
            CompactionStatus.NOT_ENABLED: "当前未启用压缩",
            CompactionStatus.NO_HISTORY: "当前会话没有可压缩的历史",
            CompactionStatus.NOTHING_TO_FOLD: "没有需要压缩的历史（全部位于保留尾轮内）",
            CompactionStatus.ALREADY_COMPACTED: "当前历史已压缩，无需重复压缩",
            CompactionStatus.NOT_WORTH_IT: "无需压缩：摘要成本高于可回收的上下文",
            CompactionStatus.SUMMARY_FAILED: "压缩未完成：摘要模型未返回内容（原因见日志）",
        }
        for status, text in expected.items():
            self.assertEqual(format_compaction_result(_result(status, message="English raw")), text)

    def test_compacted_result_reports_detail_and_never_raw_english(self) -> None:
        record = CompactionRecord(
            messages_compacted=10, summary="s", tokens_before=80000, tokens_after=12000,
        )
        text = format_compaction_result(_result(
            CompactionStatus.COMPACTED, record=record,
            message="Compacted 10 messages (80000 -> 12000 tokens).",
        ))
        self.assertEqual(text, "已压缩上下文 · 10 条消息 · 80k → 12k tokens")
        self.assertEqual(format_compacted_detail(5, 50000, 8000), "已压缩上下文 · 5 条消息 · 50k → 8.0k tokens")
        self.assertNotIn("Compacted", text)
        self.assertEqual(
            format_compaction_result(_result(CompactionStatus.COMPACTED)),
            "已压缩上下文",
        )

    def test_unknown_status_falls_back_to_generic_chinese(self) -> None:
        result = SimpleNamespace(status="future_status", message="raw")
        self.assertEqual(format_compaction_result(result), "压缩未完成（详见日志）")

    def test_stage_and_activity_copy_mapping(self) -> None:
        self.assertEqual(STAGE_LABELS, {
            "starting": "正在准备…",
            "prefill": "模型预填充…",
            "thinking": "思考中…",
            "streaming": "正在输出…",
            "wrapping": "正在收尾…",
        })
        self.assertEqual(TOOL_FALLBACK_LABEL, "正在执行工具…")
        self.assertEqual(COMPACTION_LABEL, "正在压缩上下文…")
        self.assertEqual(ACTIVITY_LABELS, {
            "compaction": "正在压缩上下文…",
            "memory": "正在整理记忆…",
            "compression": "正在压缩工具结果…",
            "session_summary": "正在生成会话摘要…",
        })

    def test_auto_compact_switch_and_threshold(self) -> None:
        settings = Settings()
        threshold = int(128_000 - max(128_000 * 0.15, 16_384))
        self.assertTrue(should_auto_compact(threshold, 128_000, settings))
        self.assertFalse(should_auto_compact(threshold - 1, 128_000, settings))
        self.assertFalse(should_auto_compact(None, 128_000, settings))

        settings.set("context.auto_compact", False)
        self.assertFalse(should_auto_compact(threshold, 128_000, settings))
        self.assertFalse(settings.get("context.auto_compact"))


class CompactionConfigTest(unittest.TestCase):
    def test_auto_compact_key_defaults_immediate_and_visible_in_settings_view(self) -> None:
        from aaa.cli import settings_view as sv

        key = BY_PATH["context.auto_compact"]
        self.assertIs(key.default, True)
        self.assertEqual(key.apply, APPLY_IMMEDIATE)
        self.assertIn("context.auto_compact", sv.COMMON_KEYS["model"])
        self.assertEqual(sv.SHORT_LABELS["context.auto_compact"], "自动压缩上下文")
        common, advanced = sv._tab_keys(Settings(), "model")
        self.assertIn("context.auto_compact", [k.path for k in (*common, *advanced)])


class CompactionUsageTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = TemporaryDirectory(prefix="aaa-compaction-usage-")
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.sessions = self.dir / "sessions.db"
        self.usage = self.dir / "usage.db"
        conn = sqlite3.connect(self.sessions)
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

    def test_manual_compaction_usage_is_recorded_and_visible_in_usage_report(self) -> None:
        metrics = RunMetrics()
        metrics.details = {
            "compaction_model": [
                ModelMetrics(
                    id="chat-main", provider="OpenAI",
                    input_tokens=100, output_tokens=20,
                    cache_read_tokens=10, cache_write_tokens=5,
                    reasoning_tokens=7, total_tokens=120,
                )
            ]
        }
        result = _result(CompactionStatus.COMPACTED, record=CompactionRecord(
            messages_compacted=1, summary="s", tokens_before=10, tokens_after=5,
        ))
        result.metrics = metrics

        channel = SimpleNamespace(id="alpha", api_for=lambda _model: "openai")
        model = SimpleNamespace(id="chat-main")
        state = SimpleNamespace(
            session_id="s1",
            runnable=SimpleNamespace(db=SimpleNamespace(db_file=str(self.sessions))),
            selection=lambda: (channel, model),
        )
        record_result_usage(state, result)

        from aaa.sessions import aux_usage
        rows = aux_usage.records(self.sessions)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][4], "chat")
        self.assertEqual(rows[0][6], "alpha")
        self.assertEqual(rows[0][7], "chat-main")

        from datetime import datetime

        from aaa.model.provider import Cost

        ledger.sync(
            lambda channel, model: Cost(input=1.0, output=2.0, cache_read=0.1),
            self.sessions, self.usage,
        )
        totals = ledger.session_totals("s1", self.usage)
        self.assertEqual(totals.usage[:2], (100, 20))
        chat = report.report("day", now=datetime.now(), usage_db=self.usage, model_type="chat")
        self.assertEqual(chat.tokens, 120)

    def test_latest_session_request_reads_latest_main_model_row(self) -> None:
        conn = sqlite3.connect(self.usage)
        conn.executescript(ledger.SCHEMA)
        conn.executemany(
            ledger.INSERT,
            [
                ("r1", "model", "alpha", "chat-a", "s1", "/w", 100, 100, 500, 10, 0, 0, 0, None, None, None),
                ("r1", "compaction_model", "alpha", "chat-a", "s1", "/w", 100, 100, 700, 10, 0, 0, 0, None, None, None),
                ("r2", "model", "alpha", "chat-b", "s1", "/w", 200, 200, 900, 10, 0, 0, 0, None, None, None),
                ("r3", "model", "alpha", "chat-c", "s2", "/w", 300, 300, 999, 10, 0, 0, 0, None, None, None),
            ],
        )
        conn.commit()
        conn.close()
        self.assertEqual(ledger.latest_session_request("s1", self.usage), (900, "chat-b"))
        self.assertEqual(ledger.latest_session_request("missing", self.usage), (None, None))
        self.assertEqual(
            ledger.latest_session_request("s1", self.dir / "absent.db"), (None, None),
        )


class ControllerCompactionTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.changed = asyncio.Event()
        self.state = SimpleNamespace(session_id="s1", background_delegation=None,
                                     runnable=SimpleNamespace(cancel_run=lambda **kw: None))
        self.dispatched = []
        self.controller = Controller(
            self.state, asyncio.get_running_loop(), lambda summary: None,
            lambda text, queued: self.dispatched.append((text, queued)), self.changed.set,
        )

    async def test_compaction_is_busy_queues_input_and_dispatches_queue_after_done(self) -> None:
        release = threading.Event()
        done_calls = []
        self.assertTrue(self.controller.start_compaction(
            lambda: (release.wait(2), "result")[1],
            lambda result, error: done_calls.append((result, error)),
        ))
        self.assertTrue(self.controller.busy)
        self.assertTrue(self.controller.compacting)
        self.assertFalse(self.controller.done.is_set())
        self.assertFalse(self.controller.start_compaction(lambda: None, lambda *_: None))

        # 压缩不可取消且期间输入排队。
        self.controller.cancel()
        self.assertTrue(self.controller.compacting)
        self.assertTrue(self.controller.stop_and_send("queued message"))
        self.assertEqual([text for text, _ in self.controller.queue], ["queued message"])

        release.set()
        await asyncio.wait_for(self.controller.done.wait(), 2)
        self.assertEqual(done_calls, [("result", None)])
        self.assertEqual(self.dispatched, [("queued message", True)])
        self.assertFalse(self.controller.busy)
        self.assertEqual(self.controller.phase, "idle")

    async def test_shutdown_during_compaction_skips_callback_and_queue(self) -> None:
        release = threading.Event()
        done_calls = []
        self.controller.start_compaction(
            lambda: (release.wait(2), "result")[1],
            lambda result, error: done_calls.append((result, error)),
        )
        self.controller.enqueue("keep")
        self.controller.request_exit()
        release.set()
        await asyncio.wait_for(self.controller.done.wait(), 2)
        self.assertEqual(done_calls, [])
        self.assertEqual(self.dispatched, [])
        self.assertEqual(list(self.controller.queue), [("keep", "s1")])

    async def test_worker_error_is_passed_to_callback_and_does_not_crash(self) -> None:
        errors = []

        def boom():
            raise RuntimeError("summary failed")

        with self.assertLogs("aaa.cli.controller", level="ERROR"):
            self.assertTrue(self.controller.start_compaction(
                boom, lambda result, error: errors.append((result, error)),
            ))
            await asyncio.wait_for(self.controller.done.wait(), 2)
        self.assertEqual(len(errors), 1)
        self.assertIsNone(errors[0][0])
        self.assertIsInstance(errors[0][1], RuntimeError)
        self.assertFalse(self.controller.busy)


if __name__ == "__main__":
    unittest.main()
