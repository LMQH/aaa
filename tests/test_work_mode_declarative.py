"""声明式工作模式的宿主审批、判定和轮次控制。"""

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from aaa.cli.work_mode_runtime import (
    advance_work_mode_runtime,
    notify_work_mode_action,
    prepare_work_mode_turn,
    render_work_mode_status,
    work_mode_matches,
)
from aaa.extensions.protocol import WorkModeRuntime
from aaa.plugins import _parse_mode_file
from aaa.sessions import work_modes as store


class DeclarativeWorkModeTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = root / "triage.md"
        self.db = root / "sessions.db"
        self.state = SimpleNamespace(
            work_mode="triage", work_mode_spec=lambda mode_id: self.spec,
            resolved_judge_target=Mock(), settings={"goal.max_turns": 2},
        )

    def parse(self, header, body="按日志定位故障。"):
        self.path.write_text(f"---\nname: 排查\norder: 30\n{header}\n---\n{body}\n", encoding="utf-8")
        self.spec, warning = _parse_mode_file(self.path, "user")
        return warning

    def prepare(self, text=""):
        return prepare_work_mode_turn(self.state, "s", text, db_file=self.db)

    def advance(self, content, user_text="", tool_log=()):
        return advance_work_mode_runtime(self.state, "s", {"content": content, "tool_log": tool_log},
                                         user_text, db_file=self.db)

    def load(self):
        return store.load("s", "triage", self.db)

    def approve(self):
        item = self.load()
        data = dict(item.data)
        data["_approved_contract"] = data.pop("_pending_contract")
        store.resume(replace(item, data=data), self.db)

    def resume(self):
        store.resume(self.load(), self.db)
        return notify_work_mode_action(self.state, "triage", "resume", "s", db_file=self.db)

    def test_contract_precedes_model_and_judge_and_survives_until_explicit_approval(self):
        warning = self.parse("judge_prompt: 判断排查是否完成\ncontinuation_prompt: 继续收集日志\n"
                             "max_turns: 3\nrequire_contract: true\ncontract_fields: 提交原因与修复建议\n"
                             "no_progress_turns: 2\ncompletion_marker: 排查完毕")
        self.assertIsNone(warning)
        self.assertEqual(self.spec.order, 30)
        with patch("aaa.cli.goal.judge_goal", return_value=SimpleNamespace(
            verdict="continue", reason="继续排查",
        )) as judge:
            first = self.prepare("检查订单超时")
            self.assertEqual(first["state"].status, store.STATUS_PAUSED)
            self.assertFalse(first["state"].run_authorized)
            self.assertIsNone(first["next"])
            draft = self.load().data["_pending_contract"]
            for value in ("检查订单超时", "按日志定位故障", "判断排查是否完成", "继续收集日志", "3 轮",
                          "提交原因与修复建议", "排查完毕", "2 轮"):
                self.assertIn(value, draft)
            self.assertIn("批准", self.prepare("批准")["notice"])
            self.assertIsNone(self.resume()["next"])
            self.assertIsNone(self.advance("排查完毕")["next"])
            self.assertEqual(self.load().data["_pending_contract"], draft)
            self.assertNotIn("_approved_contract", self.load().data)
            self.assertEqual(self.load().data.get("turns", 0), 0)
            judge.assert_not_called()
            self.approve()
            self.assertEqual(self.prepare()["state"].status, store.STATUS_ACTIVE)
            self.assertEqual(self.advance("第一层日志")["next"], "继续收集日志")
            self.assertIn(draft, judge.call_args.args[1].condition)
            self.assertEqual(self.load().data["_approved_contract"], draft)
            self.assertEqual(render_work_mode_status(self.state, "triage", "s", db_file=self.db), ["轮次 1/3"])
            idle = self.advance("仍缺日志")
            self.assertIn("没有工具调用", idle["notice"])
            self.assertIsNone(idle["next"])
            judge.assert_called_once()

    def test_same_id_changed_configuration_invalidates_pending_and_approved_contract(self):
        self.parse("require_contract: true\nmax_turns: 3")
        old = self.prepare("排查旧日志")["state"]
        self.assertTrue(work_mode_matches(self.state, old))
        self.parse("require_contract: true\nmax_turns: 1")
        self.assertFalse(work_mode_matches(self.state, old))
        fresh = self.prepare("排查新日志")["state"]
        self.assertNotEqual(fresh.data["_pending_contract"], old.data["_pending_contract"])
        self.approve()
        self.parse("require_contract: true\nmax_turns: 1", body="改为检查网络。")
        self.assertFalse(work_mode_matches(self.state, self.load()))
        self.assertEqual(self.prepare()["state"].status, store.STATUS_PAUSED)
        new = self.prepare("定位网络问题")["state"]
        self.assertNotIn("_approved_contract", new.data)
        self.assertIn("改为检查网络", new.data["_pending_contract"])
        self.assertFalse(new.run_authorized)

    def test_completion_marker_ignores_user_and_tools_and_wins_at_limit(self):
        self.parse("completion_marker: DONE\nmax_turns: 2")
        self.prepare("标记为 DONE")
        first = self.advance("处理中", "标记为 DONE", [{"tool": "read_file", "result": "DONE"}])
        self.assertTrue(first["next"])
        self.assertEqual(self.prepare()["state"].status, store.STATUS_ACTIVE)
        final = self.advance("已完成 DONE")
        self.assertEqual(final["state"].status, store.STATUS_COMPLETED)
        self.assertIsNone(final["next"])

    def test_finite_default_and_explicit_quota_renewal_keep_total(self):
        self.parse("continuation_prompt: 下一轮")
        self.prepare("排查")
        self.assertEqual(self.advance("第一轮")["next"], "下一轮")
        store.pause(self.load(), "用户暂停", self.db)
        self.assertEqual(self.resume()["state"].data["turns"], 1)
        self.prepare()
        second = self.advance("第二轮")
        self.assertIsNone(second["next"])
        self.assertIn("轮次上限", second["notice"])
        self.assertFalse(self.prepare("再试一次")["state"].run_authorized)
        resumed = self.resume()
        self.assertEqual(resumed["next"], "下一轮")
        self.assertEqual(resumed["state"].data["turns"], 0)
        self.assertEqual(resumed["state"].data["turns_total"], 2)

    def test_judged_blocker_needs_clearance_and_blocked_needs_manual_resume(self):
        self.parse("judge_prompt: 检查回答")
        for verdict in ("blocked", "needs_user"):
            with self.subTest(verdict=verdict):
                self.prepare("开始")
                with patch("aaa.cli.goal.judge_goal", return_value=SimpleNamespace(
                    verdict=verdict, reason="需要网络",
                )):
                    self.assertIsNone(self.advance("网络不可用")["next"])
                with patch("aaa.cli.goal.judge_blocker_clearance", side_effect=[False, True]):
                    self.assertEqual(self.prepare("为什么")["state"].blockers, ("需要网络",))
                    cleared = self.prepare("网络已恢复")["state"]
                self.assertFalse(cleared.blockers)
                if verdict == "blocked":
                    self.assertFalse(cleared.run_authorized)
                    self.assertIn("网络已恢复", self.resume()["next"])
                else:
                    self.assertEqual(cleared.status, store.STATUS_ACTIVE)
                store.clear(self.load(), self.db)

    def test_prompt_only_and_invalid_runtime_declarations(self):
        self.assertIsNone(self.parse("description: 排查问题"))
        self.assertIsNone(self.spec.runtime)
        self.assertIsNone(self.prepare("普通问答"))
        for invalid in ("max_turns: 0", "max_turns: -1", "max_turns: 无限", "require_contract: maybe"):
            self.assertIn("已跳过", self.parse(invalid))
            self.assertIsNone(self.spec)
        with self.assertRaises(ValueError):
            WorkModeRuntime(max_turns=0)


if __name__ == "__main__":
    unittest.main()
