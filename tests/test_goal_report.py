"""目标结束报告：验收报告与阶段报告的字段和证据截断。"""

import unittest

from aaa.cli.goal_report import format_goal_report, goal_report_lines
from aaa.sessions.goals import STATUS_COMPLETED, STATUS_STOPPED, Goal


def goal(**overrides):
    values = dict(
        condition="pytest 全部通过",
        token_budget=100_000,
        max_turns=250,
        status=STATUS_COMPLETED,
        tokens_used=1234,
        elapsed_ms=3_723_999,
        turns=1,
        turns_total=12,
        last_reason="pytest 输出 3 passed",
        evidence="工具调用记录：pytest → 3 passed",
    )
    values.update(overrides)
    return Goal(**values)


class GoalReportTest(unittest.TestCase):
    def test_completed_report_contains_conclusion_and_stats(self) -> None:
        text = format_goal_report(goal())
        self.assertIn("验收报告：pytest 全部通过", text)
        self.assertIn("结论：目标达成", text)
        self.assertIn("验收理由：pytest 输出 3 passed", text)
        self.assertIn("累计运行轮次：12（当前额度轮次 1/250）", text)
        self.assertIn("累计 token：1234", text)
        self.assertIn("累计运行耗时：1:02:03", text)
        self.assertIn("pytest → 3 passed", text)

    def test_stopped_report_is_phase_report(self) -> None:
        stopped = goal(
            status=STATUS_STOPPED,
            last_reason="",
            stop_reason="用户停止",
            turns=0,
            turns_total=3,
        )
        lines = goal_report_lines(stopped)
        self.assertTrue(lines[0].startswith("阶段报告"))
        self.assertIn("已停止（未达成目标）", "\n".join(lines))
        self.assertIn("用户停止", "\n".join(lines))
        self.assertIn("累计运行耗时：1:02:03", lines)
        self.assertIn("未完成事项", "\n".join(lines))

    def test_acceptance_items_rendered_with_status(self) -> None:
        report = format_goal_report(goal(acceptance=(
            {"text": "修复实现", "status": "verified", "evidence": "pytest 3 passed"},
            {"text": "输出文档", "status": "needs_reverify", "evidence": ""},
        )))
        self.assertIn("逐项验收：", report)
        self.assertIn("1. 修复实现：已验证（证据：pytest 3 passed）", report)
        self.assertIn("2. 输出文档：需复验", report)

    def test_long_evidence_is_truncated_with_marker(self) -> None:
        report = format_goal_report(goal(evidence="旧证据" + "x" * 3000))
        self.assertIn("较早内容已截断", report)
        self.assertLess(len(report), 3000)


if __name__ == "__main__":
    unittest.main()
