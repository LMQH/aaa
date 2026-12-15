"""自定义模式经过发送前、轮末和显式控制三条宿主路径。"""

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from aaa.cli.work_mode_runtime import (
    advance_work_mode_runtime,
    notify_work_mode_action,
    notify_work_mode_switch,
    prepare_work_mode_turn,
    render_work_mode_status,
)
from aaa.extensions.protocol import WorkModeDecision, WorkModeRuntime
from aaa.sessions import work_modes as store


class WorkModeRuntimeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.db = Path(self.enterContext(tempfile.TemporaryDirectory())) / "sessions.db"
        self.state = SimpleNamespace(
            work_mode="triage", resolved_judge_target=Mock(),
            work_mode_spec=lambda mode_id: SimpleNamespace(runtime=self.runtime),
        )

    def prepare(self, user_text=""):
        return prepare_work_mode_turn(self.state, "s", user_text, db_file=self.db)

    def advance(self, user_text="", **summary):
        return advance_work_mode_runtime(self.state, "s", {"content": "回复", **summary}, user_text, db_file=self.db)

    def load(self):
        return store.load("s", "triage", self.db)

    def action(self, action):
        return notify_work_mode_action(self.state, "triage", action, "s", db_file=self.db)

    def test_real_message_before_model_then_independent_after_turn_and_auto(self):
        seen = []

        def message(ctx):
            seen.append(("user", ctx.user_text))
            return WorkModeDecision("continue", prompt="按回复继续", state_patch={"db": ctx.user_text})

        def before(ctx):
            seen.append(("before", ctx.user_text, ctx.state["db"]))
            return WorkModeDecision("continue", prompt="检查日志")

        def after(ctx):
            seen.append(("after", ctx.user_text, ctx.assistant_text))
            return WorkModeDecision("continue", prompt="查第二层", state_patch={"step": 2})

        self.runtime = WorkModeRuntime(
            on_user_message=message, before_turn=before, after_turn=after,
            render_status=lambda ctx: [f"步骤 {ctx.state['step']}"],
        )
        self.assertEqual(self.prepare("SQLite")["next"], "按回复继续\n检查日志")
        self.assertEqual(self.advance("SQLite")["next"], "查第二层")
        self.assertEqual(self.prepare()["next"], "检查日志")
        self.assertEqual(render_work_mode_status(self.state, "triage", "s", db_file=self.db), ["步骤 2"])
        self.assertEqual(seen, [("user", "SQLite"), ("before", "SQLite", "SQLite"),
                                ("after", "SQLite", "回复"), ("before", "", "SQLite")])

    def test_blockers_are_explicitly_resolved_without_granting_authority(self):
        def message(ctx):
            if ctx.user_text == "选择":
                return WorkModeDecision("needs_user", blockers=("地区", "日期"))
            if ctx.user_text == "上海":
                return WorkModeDecision("continue", blockers=("日期",))
            if ctx.user_text == "明天":
                return WorkModeDecision("continue", prompt="查天气")
            return None

        before = Mock(return_value=None)
        self.runtime = WorkModeRuntime(on_user_message=message, before_turn=before)
        self.assertEqual(self.prepare("选择")["state"].blockers, ("地区", "日期"))
        self.assertEqual(self.prepare("为什么")["state"].blockers, ("地区", "日期"))
        self.assertEqual(self.prepare("上海")["state"].blockers, ("日期",))
        self.assertTrue(self.load().run_authorized)
        with self.assertRaises(ValueError):
            store.resume(self.load(), self.db)
        notify_work_mode_switch(self.state, "triage", "default", "s", db_file=self.db)
        notify_work_mode_switch(self.state, "default", "triage", "s", db_file=self.db)
        self.assertIsNone(self.prepare("明天")["next"])
        self.assertFalse(self.load().run_authorized)
        self.assertEqual(self.load().blockers, ())
        before.assert_not_called()
        store.resume(self.load(), self.db)
        resumed = self.action("resume")
        self.assertIn("明天", resumed["next"])
        self.assertIn("查天气", resumed["next"])

    def test_authorized_reply_can_clear_needs_user(self):
        self.runtime = WorkModeRuntime(
            on_user_message=lambda ctx: WorkModeDecision("continue") if ctx.blockers else None,
            after_turn=lambda ctx: WorkModeDecision("needs_user", reason="选一个数据库"),
        )
        self.prepare("建表")
        self.assertIsNone(self.advance()["next"])
        self.assertEqual(self.prepare()["state"].status, store.STATUS_PAUSED)
        self.assertEqual(self.prepare("SQLite")["state"].status, store.STATUS_ACTIVE)
        self.assertFalse(self.load().blockers)

    def test_switch_and_resume_cannot_bypass_user_control(self):
        entry = Mock(return_value=WorkModeDecision("continue", prompt="初始化"))
        resume = Mock(side_effect=[WorkModeDecision("pause", reason="条件不足"),
                                   WorkModeDecision("continue", prompt="从断点继续")])
        self.runtime = WorkModeRuntime(
            on_entry=entry, on_resume=resume,
            on_switch=lambda ctx: WorkModeDecision("continue", state_patch={"switched": True}),
            on_pause=lambda ctx: WorkModeDecision("continue", state_patch={"saved": True}),
        )
        notify_work_mode_switch(self.state, "default", "triage", "s", db_file=self.db)
        self.assertEqual(self.prepare("任务")["next"], "初始化")
        notify_work_mode_switch(self.state, "triage", "default", "s", db_file=self.db)
        notify_work_mode_switch(self.state, "default", "triage", "s", db_file=self.db)
        self.assertTrue(self.load().data["switched"])
        self.assertFalse(self.prepare("继续")["state"].run_authorized)
        self.assertIsNone(self.action("resume")["next"])
        resume.assert_not_called()
        entry.assert_called_once()
        store.resume(self.load(), self.db)
        self.assertIn("条件不足", self.action("resume")["notice"])
        self.assertTrue(self.load().data["saved"])
        store.resume(self.load(), self.db)
        self.assertEqual(self.action("resume")["next"], "从断点继续")
        store.stop(self.load(), db_file=self.db)
        self.assertEqual(self.prepare("继续")["state"].status, store.STATUS_STOPPED)

    def test_no_runtime_and_builtin_ignored(self):
        self.runtime = None
        self.assertIsNone(self.prepare("普通模式"))
        self.state.work_mode = "goal"
        self.runtime = WorkModeRuntime()
        self.assertIsNone(self.prepare("内置模式"))
        self.assertIsNone(self.advance())

    def test_error_or_interruption_never_advances_or_calls_judge(self):
        after = Mock(return_value=WorkModeDecision("continue"))
        self.runtime = WorkModeRuntime(after_turn=after, judge_prompt="是否完成")
        with patch("aaa.cli.goal.judge_goal") as judge:
            for flag in ("cancelled", "interrupted", "error"):
                with self.subTest(flag=flag):
                    self.prepare("任务")
                    result = self.advance(**{flag: True})
                    self.assertFalse(result["state"].run_authorized)
                    self.assertIsNone(result["next"])
                    self.assertEqual(self.load().status, store.STATUS_PAUSED)
                    store.clear(self.load(), self.db)
            after.assert_not_called()
            judge.assert_not_called()

    def test_judge_may_not_override_non_continue_or_forged_approval(self):
        forged = {"_pending_contract": "伪造", "_approved_contract": "伪造", "turns": 0}

        def passive(ctx):
            return WorkModeDecision("continue", state_patch=forged)

        with patch("aaa.cli.goal.judge_goal") as judge:
            for action in ("request_approval", "request_stage", "pause", "blocked", "needs_user", "complete"):
                with self.subTest(action=action):
                    self.runtime = WorkModeRuntime(
                        judge_prompt="判定", before_turn=passive, on_pause=passive, on_finish=passive,
                        after_turn=lambda ctx: WorkModeDecision(action, prompt="草案", state_patch=forged),
                    )
                    self.prepare("任务")
                    result = self.advance()
                    self.assertIsNone(result["next"])
                    item = self.load()
                    self.assertEqual(item.status, store.STATUS_COMPLETED if action == "complete" else store.STATUS_PAUSED)
                    self.assertNotIn("_approved_contract", item.data)
                    self.assertEqual(item.data.get("_pending_contract"), "草案" if action == "request_approval" else None)
                    self.assertEqual(item.data["turns"], 1)
                    store.clear(item, self.db)
            judge.assert_not_called()

    def test_after_turn_exception_pauses_and_can_be_resumed(self):
        self.runtime = WorkModeRuntime(after_turn=Mock(side_effect=RuntimeError("坏回调")))
        self.prepare("任务")
        self.assertIn("after_turn 异常", self.advance()["notice"])
        self.assertEqual(self.load().status, store.STATUS_PAUSED)
        store.resume(self.load(), self.db)
        self.assertTrue(self.action("resume")["next"])

    def test_user_pause_or_clear_during_judge_invalidates_late_result(self):
        self.runtime = WorkModeRuntime(judge_prompt="判定")
        for action in ("pause", "clear"):
            with self.subTest(action=action):
                def control(*args):
                    if action == "pause":
                        store.pause(self.load(), "Esc", self.db)
                    else:
                        store.clear(self.load(), self.db)
                    return SimpleNamespace(verdict="continue", reason="再跑一轮")

                self.prepare("任务")
                with patch("aaa.cli.goal.judge_goal", side_effect=control):
                    self.assertIsNone(self.advance()["next"])
                if action == "pause":
                    self.assertEqual(self.load().pause_reason, "Esc")
                    store.clear(self.load(), self.db)
                self.assertIsNone(self.advance())
                self.assertFalse(self.prepare()["state"].run_authorized)
                self.assertIsNone(self.load())

    def test_revoked_or_unavailable_record_never_invokes_before_turn(self):
        before = Mock(return_value=None)
        self.runtime = WorkModeRuntime(before_turn=before)
        notify_work_mode_switch(self.state, "default", "triage", "s", db_file=self.db)
        item = self.load()
        for key in ("run_authorized", "available"):
            store.save(replace(item, **{key: False}), self.db)
            result = self.prepare("继续")
            self.assertFalse(result["state"].run_authorized and result["state"].available)
        before.assert_not_called()


if __name__ == "__main__":
    unittest.main()
