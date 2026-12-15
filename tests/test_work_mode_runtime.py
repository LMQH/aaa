"""自定义工作模式运行时调度：after_turn 回调结果写入状态存储。"""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from aaa.cli.work_mode_runtime import advance_work_mode_runtime
from aaa.extensions.protocol import WorkModeDecision, WorkModeRuntime
from aaa.sessions import work_modes as store


class WorkModeRuntimeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.db = Path(self.enterContext(tempfile.TemporaryDirectory())) / "sessions.db"

    def _state(self, runtime):
        return SimpleNamespace(
            work_mode="triage",
            work_mode_spec=lambda mode_id: SimpleNamespace(runtime=runtime),
        )

    def test_after_turn_continue_saves_state_and_returns_prompt(self) -> None:
        runtime = WorkModeRuntime(
            after_turn=lambda ctx: WorkModeDecision(
                "continue", reason="继续排查", prompt="继续检查日志", state_patch={"step": 2},
            ),
        )
        result = advance_work_mode_runtime(
            self._state(runtime), "s1", {"content": "已查第一层", "tool_log": []}, db_file=self.db,
        )
        self.assertEqual(result["next"], "继续检查日志")
        stored = store.load("s1", "triage", self.db)
        self.assertEqual(stored.status, store.STATUS_ACTIVE)
        self.assertEqual(stored.data, {"step": 2})

    def test_pause_and_complete_decisions(self) -> None:
        paused_runtime = WorkModeRuntime(
            after_turn=lambda ctx: WorkModeDecision("pause", reason="等待人工确认"),
        )
        result = advance_work_mode_runtime(
            self._state(paused_runtime), "s2", {"content": "x"}, db_file=self.db,
        )
        self.assertIn("已暂停", result["notice"])
        self.assertEqual(store.load("s2", "triage", self.db).status, store.STATUS_PAUSED)

        done_runtime = WorkModeRuntime(
            after_turn=lambda ctx: WorkModeDecision("complete", reason="全部完成"),
        )
        result = advance_work_mode_runtime(
            self._state(done_runtime), "s3", {"content": "x"}, db_file=self.db,
        )
        self.assertIn("已完成", result["notice"])
        self.assertEqual(store.load("s3", "triage", self.db).status, store.STATUS_COMPLETED)

    def test_callback_exception_pauses_and_non_runtime_modes_ignored(self) -> None:
        def boom(ctx):
            raise RuntimeError("坏回调")

        result = advance_work_mode_runtime(
            self._state(WorkModeRuntime(after_turn=boom)), "s4", {"content": "x"}, db_file=self.db,
        )
        self.assertIn("after_turn 异常", result["notice"])
        self.assertEqual(store.load("s4", "triage", self.db).status, store.STATUS_PAUSED)

        goal_state = SimpleNamespace(work_mode="goal", work_mode_spec=lambda mode_id: None)
        self.assertIsNone(advance_work_mode_runtime(goal_state, "s5", {"content": "x"}, db_file=self.db))


if __name__ == "__main__":
    unittest.main()
