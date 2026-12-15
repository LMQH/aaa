"""自定义工作模式运行时调度：after_turn 回调结果写入状态存储。"""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from aaa.cli.work_mode_runtime import (
    advance_work_mode_runtime,
    notify_work_mode_action,
    notify_work_mode_switch,
    render_work_mode_status,
)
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

    def test_user_message_and_lifecycle_hooks(self) -> None:
        seen = []
        runtime = WorkModeRuntime(
            on_user_message=lambda ctx: WorkModeDecision(
                "continue", reason="收到回复", prompt="按回复继续", state_patch={"answered": ctx.user_text},
            ),
            on_entry=lambda ctx: WorkModeDecision("pause", reason="已初始化", state_patch={"entered": True}),
            on_switch=lambda ctx: WorkModeDecision("pause", reason="切换保存", state_patch={"switched": True}),
            on_pause=lambda ctx: seen.append(("pause", ctx.mode_id)),
            on_resume=lambda ctx: seen.append(("resume", ctx.mode_id)),
            on_finish=lambda ctx: seen.append(("finish", ctx.mode_id)),
            render_status=lambda ctx: [f"步骤 {ctx.state.get('step', 0)}"],
        )
        state = self._state(runtime)
        result = advance_work_mode_runtime(
            state, "s6", {"content": "x", "tool_log": []}, user_text="用 SQLite", db_file=self.db,
        )
        self.assertEqual(result["next"], "按回复继续")
        self.assertEqual(store.load("s6", "triage", self.db).data["answered"], "用 SQLite")
        self.assertEqual(render_work_mode_status(state, "triage", "s6", db_file=self.db), ["步骤 0"])
        notify_work_mode_action(state, "triage", "pause", "s6", db_file=self.db)
        self.assertIn(("pause", "triage"), seen)
        notify_work_mode_switch(state, "triage", "other", "s6", db_file=self.db)
        stored = store.load("s6", "triage", self.db)
        self.assertTrue(stored.data.get("switched"))


if __name__ == "__main__":
    unittest.main()
