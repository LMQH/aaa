"""后台委派终态用量：提取、交付与并入状态条累计的契约。"""

import asyncio
import unittest
from types import SimpleNamespace

from agno.run.base import RunStatus

from aaa.cli.controller import Controller
from aaa.config.settings import Settings
from aaa.runtime.delegation_background import (
    BackgroundDelegation,
    _public,
    _usage_events,
)

EVENT = ("deepseek", "worker-model", 300, 20, 100, 0, "OpenAI")
METADATA = {"batch_id": "b", "index": 0, "aaa_model_channels": {"worker-model": "deepseek"}}
OWNER = ("u", "s1")


def _output(**tokens):
    counts = {"input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0, **tokens}
    return SimpleNamespace(
        run_id="run-1", status=RunStatus.completed, content="done", step_results=None,
        metrics=SimpleNamespace(details={"model": [SimpleNamespace(id="worker-model", provider="OpenAI", **counts)]}),
    )


def _observing(output, settled):
    """绕开真实库：`get_run` 直接回给定的终态 run，交付的结果进 `delivered`。"""
    delivered = []
    background = BackgroundDelegation(Settings())
    background._db = SimpleNamespace(get_run=lambda run_id: output)
    background.notify = lambda owner, result: delivered.append(result)
    background.settled = settled
    return background, delivered


def _observe(background, metadata, finish=lambda output: {"status": "completed"}):
    asyncio.run(background._observe(OWNER, None, "run-1", metadata, finish))


class UsageEventsTest(unittest.TestCase):
    def test_events_carry_the_channel_recorded_at_dispatch_and_the_protocol(self) -> None:
        output = _output(input_tokens=300, output_tokens=20, cache_read_tokens=100)
        self.assertEqual(_usage_events(output, METADATA), [EVENT])
        # 渠道对不上就记 None（未定价），不猜；没有用量的模型不出事件。
        self.assertEqual(_usage_events(output, {}), [(None, "worker-model", 300, 20, 100, 0, "OpenAI")])
        self.assertEqual(_usage_events(_output(), METADATA), [])

    def test_model_facing_rows_drop_internal_keys(self) -> None:
        self.assertEqual(_public({**METADATA, "aaa_parent_session_id": "s1"}), {"batch_id": "b", "index": 0})
        self.assertEqual(_public(None), {})


class ObserveUsageTest(unittest.TestCase):
    def test_terminal_run_is_delivered_before_its_usage(self) -> None:
        seen = []
        background, delivered = _observing(
            _output(input_tokens=300, output_tokens=20, cache_read_tokens=100),
            lambda owner, events: seen.append((owner, events, [row["status"] for row in delivered])),
        )
        _observe(background, METADATA)
        self.assertEqual(seen, [(OWNER, [EVENT], ["completed"])])

    def test_usage_failure_after_delivery_never_redelivers_as_unavailable(self) -> None:
        def broken(owner, events):
            raise RuntimeError("hud gone")

        background, delivered = _observing(_output(input_tokens=1, output_tokens=1), broken)
        _observe(background, METADATA)
        self.assertEqual([row["status"] for row in delivered], ["completed"])

    def test_unavailable_rows_keep_internal_keys_from_the_model(self) -> None:
        def explode(output):
            raise RuntimeError("result unreadable")

        background, delivered = _observing(_output(), None)
        _observe(background, {**METADATA, "aaa_parent_session_id": "s1"}, explode)
        self.assertEqual(delivered, [{"batch_id": "b", "index": 0, "status": "unavailable", "run_id": "run-1"}])


class ReceiveUsageTest(unittest.TestCase):
    def test_only_the_owning_session_merges_child_usage(self) -> None:
        merged = []
        state = SimpleNamespace(delegation_owner=OWNER)
        ctrl = Controller(state, None, None, lambda *a: None, lambda *a: None, lambda: None, usage=merged.append)
        ctrl.receive_usage(("u", "s2"), [EVENT])
        self.assertEqual(merged, [])
        ctrl.receive_usage(OWNER, [EVENT])
        self.assertEqual(merged, [[EVENT]])
        ctrl.shutdown = True
        ctrl.receive_usage(OWNER, [EVENT])
        self.assertEqual(len(merged), 1)

    def test_without_a_sink_and_with_a_failing_sink_nothing_propagates(self) -> None:
        state = SimpleNamespace(delegation_owner=OWNER)
        no_sink = Controller(state, None, None, lambda *a: None, lambda *a: None, lambda: None)
        no_sink.receive_usage(OWNER, [EVENT])
        broken = Controller(state, None, None, lambda *a: None, lambda *a: None, lambda: None,
                            usage=lambda events: 1 / 0)
        with self.assertLogs("aaa.cli.controller", level="ERROR"):
            broken.receive_usage(OWNER, [EVENT])


if __name__ == "__main__":
    unittest.main()
