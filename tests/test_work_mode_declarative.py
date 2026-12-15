"""声明式 Markdown 工作模式的运行配置解析。"""

import tempfile
import unittest
from pathlib import Path

from aaa.extensions.protocol import WorkModeContext
from aaa.plugins import _parse_mode_file


class DeclarativeWorkModeTest(unittest.TestCase):
    def test_frontmatter_runtime_fields(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = root / "triage.md"
        path.write_text(
            "---\n"
            "name: 排查\n"
            "order: 30\n"
            "judge_prompt: 判断排查是否完成\n"
            "continuation_prompt: 继续收集日志\n"
            "max_turns: 3\n"
            "require_contract: true\n"
            "no_progress_turns: 2\n"
            "---+ wrong\n",
            encoding="utf-8",
        )
        # 正确分隔符重写
        path.write_text(
            "---\n"
            "name: 排查\n"
            "order: 30\n"
            "judge_prompt: 判断排查是否完成\n"
            "continuation_prompt: 继续收集日志\n"
            "max_turns: 3\n"
            "require_contract: true\n"
            "no_progress_turns: 2\n"
            "---\n"
            "你在排查模式下工作。\n",
            encoding="utf-8",
        )
        spec, warning = _parse_mode_file(path, "user")
        self.assertIsNone(warning)
        self.assertIsNotNone(spec)
        self.assertEqual(spec.order, 30)
        self.assertIsNotNone(spec.runtime)
        self.assertEqual(spec.runtime.judge_prompt, "判断排查是否完成")
        self.assertEqual(spec.runtime.continuation_prompt, "继续收集日志")
        decision = spec.runtime.after_turn(WorkModeContext(
            mode_id="triage", session_id="s1", state={}, transcript="x",
        ))
        self.assertEqual(decision.action, "request_approval")
        self.assertEqual(decision.state_patch["turns"], 1)
        self.assertEqual(spec.runtime.render_status(WorkModeContext(
            mode_id="triage", state={"turns": 2},
        )), ["轮次 2/3"])

    def test_prompt_only_mode_has_no_runtime(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = root / "ask.md"
        path.write_text("---\nname: 问答\n---\n只回答问题。\n", encoding="utf-8")
        spec, warning = _parse_mode_file(path, "user")
        self.assertIsNone(warning)
        self.assertIsNone(spec.runtime)


if __name__ == "__main__":
    unittest.main()
