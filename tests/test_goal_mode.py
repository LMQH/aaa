"""goal 模式：内置注册、三个标签的解析与识别条件、已批准目标的注入、重建与生命周期。

契约见 `docs/plans/goal-mode-spec.md`；批准面板与验收对照卡片的交互闭环在
`tests/pty_cases.py` 的 goal_case 用真实终端走通。
"""

import contextlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fixtures import FakeModel, text

from aaa import plugins
from aaa import trust as trust_mod
from aaa.boundary.policy import APPROVAL_HITL, APPROVAL_NEVER, APPROVAL_ON_REQUEST
from aaa.cli.goal import (
    GoalProposal,
    GoalReview,
    last_tag,
    parse_goal_proposal,
    review_goal_turn,
)
from aaa.cli.run import GOAL_GATE_NOTE, GOAL_GATE_REJECTED
from aaa.config.settings import Settings
from aaa.extensions import ExtensionRegistry
from aaa.extensions.protocol import ExtensionContext
from aaa.runtime import prompt as prompt_mod

GOAL = GoalProposal(
    goal="给命令清单加搜索",
    deliverables="- 改 src/ui.py 的 COMMANDS",
    acceptance="- 输入 /se 能筛出 /session",
)
OTHER = GoalProposal(goal="补文档", deliverables="- 新增 docs/search.md", acceptance="- 文档里有搜索一节")


def _proposal(**overrides) -> str:
    """按 GOAL 的三行拼一段 `<goal_proposal>`；传入同名关键字可替换或删掉某一节（值为 None）。"""
    fields = {"goal": GOAL.goal, "deliverables": GOAL.deliverables, "acceptance": GOAL.acceptance}
    fields.update(overrides)
    parts = "".join(f"<{name}>\n{body}\n</{name}>\n" for name, body in fields.items() if body is not None)
    return f"<goal_proposal>\n{parts}</goal_proposal>"


class GoalModeRegistrationTest(unittest.TestCase):
    """goal 是排在 plan 之后的内置协作模式，id 对文件声明与扩展注册都是保留名。"""

    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        patcher = mock.patch.object(plugins, "MODES_DIR", self.tmp / "modes")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_builtin_goal_registered_after_plan(self) -> None:
        modes, warnings = plugins.discover_modes()
        self.assertEqual([(m.id, m.order, m.badge, m.name) for m in modes[:3]],
                         [("default", 0, "", "default"), ("plan", 10, "PLAN", "plan"), ("goal", 15, "GOAL", "goal")])
        self.assertEqual(warnings, [])
        goal = modes[2]
        self.assertEqual(goal.source, "builtin")
        self.assertIn("goal 模式", goal.instructions)
        self.assertIn("<goal_proposal>", goal.instructions)
        self.assertIn("目标模式", goal.description)

    def test_goal_reserved_for_files_and_extensions(self) -> None:
        (self.tmp / "modes").mkdir()
        (self.tmp / "modes" / "goal.md").write_text("冒名顶替", encoding="utf-8")
        modes, warnings = plugins.discover_modes()
        self.assertEqual([m.id for m in modes].count("goal"), 1)
        self.assertTrue(any("goal" in warning and "内置保留名" in warning for warning in warnings))
        create_plugin_fn, _ = plugins.make_create_tools()
        self.assertIn("内置保留名", create_plugin_fn.entrypoint("mode", "goal", "正文"))
        with self.assertRaises(ValueError):
            ExtensionContext(ExtensionRegistry(), None, "ext").register_collaboration_mode(
                "goal", instructions="正文")


class ParseGoalTest(unittest.TestCase):
    """`<goal_proposal>` 的有效性与容错；三节缺一不可。"""

    def test_valid_proposal_keeps_three_sections(self) -> None:
        result = parse_goal_proposal("先看一下现状\n" + _proposal() + "\n以上请批准")
        self.assertEqual(result, parse_goal_proposal(_proposal()))
        self.assertEqual(result.proposal, GOAL)
        self.assertEqual((result.unclosed, result.missing), (False, ()))

    def test_missing_or_empty_section_is_invalid(self) -> None:
        result = parse_goal_proposal(_proposal(acceptance=None))
        self.assertIsNone(result.proposal)
        self.assertEqual(result.missing, ("acceptance",))
        result = parse_goal_proposal(_proposal(deliverables="  \n "))
        self.assertEqual(result.missing, ("deliverables",))
        result = parse_goal_proposal("<goal_proposal>\n目标：随便写写\n</goal_proposal>")
        self.assertEqual(result.missing, ("goal", "deliverables", "acceptance"))

    def test_section_order_free_and_duplicates_take_last(self) -> None:
        text_body = ("<goal_proposal>\n<acceptance>\n- 先验收\n</acceptance>\n<goal>\n旧目标</goal>\n"
                     "<deliverables>\n- 交付\n</deliverables>\n<goal>\n新目标</goal>\n</goal_proposal>")
        result = parse_goal_proposal(text_body)
        self.assertEqual(result.missing, ())
        self.assertEqual(result.proposal, GoalProposal("新目标", "- 交付", "- 先验收"))

    def test_unclosed_empty_multiple_and_case(self) -> None:
        self.assertTrue(parse_goal_proposal(_proposal() + "\n<goal_proposal>\n没写完").unclosed)
        unclosed_section = parse_goal_proposal(
            "<goal_proposal>\n<goal>没闭合\n<deliverables>\n- 交付\n</deliverables>\n"
            "<acceptance>\n- 验收\n</acceptance>\n</goal_proposal>")
        self.assertEqual((unclosed_section.unclosed, unclosed_section.missing, unclosed_section.proposal),
                         (False, ("goal",), None))
        self.assertEqual(parse_goal_proposal("<goal_proposal>   </goal_proposal>"), parse_goal_proposal("没有标签"))
        self.assertEqual(parse_goal_proposal(_proposal(goal="旧") + "\n" + _proposal()).proposal, GOAL)
        self.assertIsNone(parse_goal_proposal(_proposal().replace("goal_proposal", "GOAL_PROPOSAL")).proposal)

    def test_sections_and_fresh_session_message(self) -> None:
        sections = GOAL.sections()
        for tag, body in (("goal", GOAL.goal), ("deliverables", GOAL.deliverables), ("acceptance", GOAL.acceptance)):
            self.assertIn(f"<{tag}>\n{body}\n</{tag}>", sections)
        message = GOAL.as_message()
        self.assertTrue(message.startswith("已批准的目标："))
        for body in (GOAL.goal, GOAL.deliverables, GOAL.acceptance, "请按上述已批准的目标开始执行。"):
            self.assertIn(body, message)

    def test_last_tag(self) -> None:
        self.assertEqual(last_tag("<goal_check>第一次</goal_check>\n<goal_check>\n- 第二次\n</goal_check>", "goal_check"),
                         ("- 第二次", False))
        self.assertEqual(last_tag("没有块", "goal_check"), (None, False))
        self.assertEqual(last_tag("<goal_check>\n写了一半", "goal_check"), (None, True))


class GoalReviewTest(unittest.TestCase):
    """回合末识别：处于 goal 模式或当前会话有已批准的目标才认三个标签。"""

    def test_tags_ignored_outside_goal_context(self) -> None:
        content = _proposal() + "\n<goal_check>\n- 做完了\n</goal_check>\n<goal_close>"
        self.assertEqual(review_goal_turn(content, in_goal_mode=False, has_goal=False), GoalReview())

    def test_proposal_in_goal_mode_and_during_execution(self) -> None:
        self.assertEqual(review_goal_turn(_proposal(), in_goal_mode=True, has_goal=False),
                         GoalReview(proposal=GOAL))
        self.assertEqual(review_goal_turn(_proposal(), in_goal_mode=False, has_goal=True),
                         GoalReview(proposal=GOAL))

    def test_invalid_proposal_only_notices(self) -> None:
        review = review_goal_turn(_proposal(acceptance=None), in_goal_mode=True, has_goal=False)
        self.assertIsNone(review.proposal)
        self.assertIn("验收", review.notice)
        review = review_goal_turn(_proposal() + "\n<goal_proposal>\n没写完", in_goal_mode=True, has_goal=False)
        self.assertIn("未闭合", review.notice)
        self.assertFalse(review.close)

    def test_close_requires_approved_goal(self) -> None:
        self.assertFalse(review_goal_turn("<goal_close>", in_goal_mode=True, has_goal=False).close)
        self.assertTrue(review_goal_turn("<goal_close>", in_goal_mode=False, has_goal=True).close)
        self.assertFalse(review_goal_turn("目标已经解除了", in_goal_mode=False, has_goal=True).close)
        # 须独占一行：正文里顺带提到不算解除。
        self.assertFalse(review_goal_turn("同意后我会输出 <goal_close>。", in_goal_mode=False, has_goal=True).close)
        self.assertTrue(review_goal_turn("已解除。\n<goal_close>", in_goal_mode=False, has_goal=True).close)
        self.assertTrue(review_goal_turn("  <goal_close></goal_close>  ", in_goal_mode=False, has_goal=True).close)

    def test_check_card_and_close_in_same_turn(self) -> None:
        content = "做完了\n<goal_check>\n- 输入 /se 能筛出 /session：已验证\n</goal_check>\n<goal_close>"
        review = review_goal_turn(content, in_goal_mode=False, has_goal=True)
        self.assertEqual((review.check, review.close), ("- 输入 /se 能筛出 /session：已验证", True))
        review = review_goal_turn("做完了\n<goal_check>\n- 写了一半", in_goal_mode=False, has_goal=True)
        self.assertIsNone(review.check)
        self.assertIn("未闭合", review.notice)


class GoalPromptTest(unittest.TestCase):
    """已批准的目标以 `<active_goal>` 块注入，位置在协作模式之后。"""

    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(prompt_mod, "SYSTEM_PROMPT_FILE", self.tmp / "SYSTEM.md"))
        self.enterContext(mock.patch.object(prompt_mod, "APPEND_SYSTEM_PROMPT_FILE", self.tmp / "APPEND.md"))

    def test_block_after_collaboration_block(self) -> None:
        result = prompt_mod.instructions_for(
            "read-only", set(), collaboration_mode="plan", collaboration_prompt="先规划",
            active_goal=GOAL.sections(),
        )
        self.assertTrue(result.endswith("</active_goal>"))
        self.assertGreater(result.index("<active_goal>"), result.index("</collaboration_mode>"))
        self.assertIn(GOAL.deliverables, result)
        for tag in ("<goal_proposal>", "<goal_check>", "<goal_close>"):
            self.assertIn(tag, result)

    def test_no_goal_injects_nothing(self) -> None:
        base = prompt_mod.instructions_for("read-only", set())
        same = prompt_mod.instructions_for("read-only", set(), active_goal="  \n")
        self.assertNotIn("<active_goal>", base)
        self.assertEqual(base, same)


class GoalStateTest(unittest.TestCase):
    """AppState 上的批准、替换、解除、会话生命周期与非交互固定态。"""

    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / ".git").mkdir()
        catalog = SimpleNamespace(
            require=lambda *_: (None, SimpleNamespace(context_window=100_000)),
            scope=lambda _: [], build=lambda *_: FakeModel([text("ok")]), fallbacks=lambda *_: [],
        )
        patches = [
            mock.patch.object(trust_mod, "TRUST_FILE", self.root / "repos.json"),
            mock.patch("aaa.cli.state.from_config", return_value=catalog),
            mock.patch("aaa.cli.state.plugins.discover_mcp", return_value=[]),
            mock.patch("aaa.runtime.agent.DATA_DIR", self.root),
            mock.patch("aaa.runtime.agent.DB_FILE", self.root / "sessions.db"),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.enterContext(contextlib.chdir(self.root))
        from aaa.cli.state import AppState
        self.AppState = AppState

    def _start(self, **kwargs):
        state = self.AppState.start(
            {"default": {"provider": "p", "model": "m"}}, Settings(),
            trusted=frozenset({"modes"}), **kwargs)
        self.addCleanup(state.runnable.db.db_engine.dispose)
        self.addCleanup(state.close_memory)
        return state

    def test_approve_injects_and_leaves_goal_mode_with_one_rebuild(self) -> None:
        state = self._start(interactive=True)
        state.set_collaboration_mode("goal")
        before = state.runnable
        tools = sorted(getattr(fn, "name", "") for fn in before.tools)
        with mock.patch.object(state, "rebuild_runnable", wraps=state.rebuild_runnable) as rebuild:
            state.approve_goal(GOAL)
        self.assertEqual(rebuild.call_count, 1)
        self.assertEqual(state.collaboration_mode, "default")
        self.assertIsNot(state.runnable, before)
        self.assertIn(GOAL.deliverables, state.runnable.instructions)
        self.assertEqual(sorted(getattr(fn, "name", "") for fn in state.runnable.tools), tools)
        self.assertIn("/goal", dict(state.completer.extra_commands))

    def test_replace_and_clear(self) -> None:
        state = self._start(interactive=True)
        state.approve_goal(GOAL)
        with mock.patch.object(state, "rebuild_runnable", wraps=state.rebuild_runnable) as rebuild:
            state.approve_goal(OTHER)
        self.assertEqual(rebuild.call_count, 1)
        self.assertEqual(state.active_goal, OTHER)
        self.assertIn(OTHER.deliverables, state.runnable.instructions)
        self.assertNotIn(GOAL.deliverables, state.runnable.instructions)
        state.clear_goal()
        self.assertIsNone(state.active_goal)
        self.assertNotIn("<active_goal>", state.runnable.instructions)
        with mock.patch.object(state, "rebuild_runnable", side_effect=RuntimeError("boom")) as rebuild:
            state.clear_goal()
        rebuild.assert_not_called()

    def test_failed_rebuild_keeps_goal_unchanged(self) -> None:
        state = self._start(interactive=True)
        state.set_collaboration_mode("goal")
        with mock.patch.object(state, "rebuild_runnable", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                state.approve_goal(GOAL)
        self.assertEqual(state.collaboration_mode, "goal")
        self.assertIsNone(state.active_goal)
        state.approve_goal(GOAL)
        with mock.patch.object(state, "rebuild_runnable", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                state.approve_goal(OTHER)
            with self.assertRaises(RuntimeError):
                state.clear_goal()
        self.assertEqual(state.active_goal, GOAL)
        self.assertIn(GOAL.goal, state.runnable.instructions)

    def test_failed_rebuild_on_session_switch_changes_nothing(self) -> None:
        state = self._start(interactive=True)
        home = state.session_id
        state.approve_goal(GOAL)
        before = state.runnable
        other = "session-with-other-goal"
        state.goals[other] = OTHER
        with mock.patch.object(state, "rebuild_runnable", side_effect=RuntimeError("boom")):
            for target in (None, SimpleNamespace(session_id=other)):
                with self.assertRaises(RuntimeError):
                    state.select_session(target)
        self.assertEqual(state.session_id, home)
        self.assertEqual(state.goals, {home: GOAL, other: OTHER})
        self.assertEqual(state.active_goal, GOAL)
        self.assertIs(state.runnable, before)

    def test_gate_note_only_in_goal_mode_with_on_request(self) -> None:
        from aaa.cli.app import _goal_gate

        state = self._start(interactive=True)
        self.assertIsNone(_goal_gate(state))
        state.set_collaboration_mode("goal")
        self.assertTrue(_goal_gate(state))
        for policy in (APPROVAL_NEVER, APPROVAL_HITL):
            state.approval = policy
            self.assertIsNone(_goal_gate(state))
        state.approval = APPROVAL_ON_REQUEST
        state.set_collaboration_mode("default")
        self.assertIsNone(_goal_gate(state))

    def test_mode_switch_keeps_goal(self) -> None:
        state = self._start(interactive=True)
        state.approve_goal(GOAL)
        state.set_collaboration_mode("plan")
        self.assertIn('<collaboration_mode name="plan">', state.runnable.instructions)
        self.assertLess(state.runnable.instructions.index("</collaboration_mode>"),
                        state.runnable.instructions.index("<active_goal>"))
        self.assertEqual(state.active_goal, GOAL)

    def test_goal_follows_its_session(self) -> None:
        state = self._start(interactive=True)
        home = state.session_id
        state.approve_goal(GOAL)
        state.select_session(None)
        self.assertNotEqual(state.session_id, home)
        self.assertIsNone(state.active_goal)
        self.assertNotIn("<active_goal>", state.runnable.instructions)
        state.select_session(SimpleNamespace(session_id=home))
        self.assertEqual(state.active_goal, GOAL)
        self.assertIn(GOAL.goal, state.runnable.instructions)

    def test_fork_carries_goal_and_original_keeps_its_own(self) -> None:
        state = self._start(interactive=True)
        home = state.session_id
        state.approve_goal(GOAL)
        with mock.patch.object(state, "rebuild_runnable", wraps=state.rebuild_runnable) as rebuild:
            state.select_session(None, keep_collaboration=True)
        self.assertNotEqual(state.session_id, home)
        self.assertEqual((state.active_goal, state.goals[home]), (GOAL, GOAL))
        rebuild.assert_not_called()

    def test_non_interactive_start_has_no_goal(self) -> None:
        state = self._start()
        self.assertEqual(state.goals, {})
        self.assertIsNone(state.active_goal)
        self.assertNotIn("<active_goal>", state.runnable.instructions)


class _GateReq:
    """审批要求的最小替身：只带工具名与参数，以及确认、拒绝的落点。"""

    def __init__(self, name: str, args: dict) -> None:
        self.tool_execution = SimpleNamespace(tool_name=name, tool_args=args)
        self.confirmed = None
        self.rejected = None

    def confirm(self) -> None:
        self.confirmed = True

    def reject(self, note: str = "") -> None:
        self.rejected = note


class _GateEmitter:
    def __init__(self, allow: bool) -> None:
        self.allow = allow
        self.asks: list = []
        self.rejected_events: list = []

    def ask_approval(self, name, args, **kwargs):
        self.asks.append((name, kwargs.get("description")))
        return self.allow

    def event(self, kind, **data):
        if kind == "rejected":
            self.rejected_events.append(data.get("message"))


class GoalGateTest(unittest.TestCase):
    """授权门：goal 模式下目标获批前，`on-request` 偏好改为逐次询问；`never` 不问、照常运行。"""

    def setUp(self) -> None:
        self.ws = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.ws / "calc.py").write_text("x = 1\n", encoding="utf-8")
        self.enterContext(contextlib.chdir(self.ws))

    def _approve(self, requirements, emitter, **kwargs) -> None:
        from aaa.cli.run import approve_requirements

        approve_requirements(requirements, set(), emitter, judge_base=self.ws, judge_mode="workspace-write", **kwargs)

    @staticmethod
    def _edit() -> "_GateReq":
        return _GateReq("edit_file", {"path": "calc.py", "old_str": "x = 1", "new_str": "x = 2"})

    def test_without_gate_on_request_runs_silently(self) -> None:
        req, emitter = self._edit(), _GateEmitter(allow=False)
        self._approve([req], emitter, approval=APPROVAL_ON_REQUEST)
        self.assertEqual((emitter.asks, req.confirmed, req.rejected), ([], True, None))

    def test_gate_asks_and_rejection_tells_model_to_propose(self) -> None:
        req, emitter = self._edit(), _GateEmitter(allow=False)
        self._approve([req], emitter, approval=APPROVAL_ON_REQUEST, gate_note=GOAL_GATE_NOTE)
        self.assertEqual(emitter.asks, [("edit_file", f"edit_file：{GOAL_GATE_NOTE}")])
        self.assertEqual((req.confirmed, req.rejected), (None, GOAL_GATE_REJECTED))
        self.assertEqual(emitter.rejected_events, [f"edit_file：{GOAL_GATE_REJECTED}"])

    def test_gate_approval_lets_that_single_call_through(self) -> None:
        req = _GateReq("run_shell_command", {"args": ["python3", "-m", "unittest"]})
        emitter = _GateEmitter(allow=True)
        self._approve([req], emitter, approval=APPROVAL_ON_REQUEST, gate_note=GOAL_GATE_NOTE)
        self.assertEqual(emitter.asks, [("run_shell_command", f"run_shell_command：{GOAL_GATE_NOTE}")])
        self.assertTrue(req.confirmed)

    def test_gate_covers_delegation_and_skips_read_only_tools(self) -> None:
        delegated = _GateReq("delegate_task", {"tasks": [{"ref": "w", "input": "改文件"}]})
        read_only = _GateReq("mcp_fetch", {"url": "https://example.com"})
        emitter = _GateEmitter(allow=False)
        self._approve([delegated, read_only], emitter, approval=APPROVAL_ON_REQUEST, gate_note=GOAL_GATE_NOTE,
                      tool_meta_lookup=lambda name: (True, False) if name == "mcp_fetch" else (None, False))
        self.assertEqual(emitter.asks, [("delegate_task", GOAL_GATE_NOTE)])
        self.assertEqual((delegated.rejected, read_only.confirmed), (GOAL_GATE_REJECTED, True))

    def test_never_keeps_running_without_asking(self) -> None:
        req, emitter = self._edit(), _GateEmitter(allow=True)
        self._approve([req], emitter, approval=APPROVAL_NEVER)
        self.assertEqual((emitter.asks, req.confirmed), ([], True))


if __name__ == "__main__":
    unittest.main()
