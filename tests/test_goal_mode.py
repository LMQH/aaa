"""目标模式：会话级完成条件、持久化、独立判定器、护栏与自动续跑（逻辑层）。

真实终端交互闭环在 `tests/pty_cases.py` 的 goal_case；机制见
`docs/plans/goal-mode-spec.md`（v2 重写后的说明见 docs/collaboration-mode-design.md）。
"""

import contextlib
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fixtures import FakeModel, text

from aaa import trust as trust_mod
from aaa.cli import goal as goal_mod
from aaa.cli.commands.goal import goal_subcommand
from aaa.cli.commands.work import work_command
from aaa.cli.goal import (
    VERDICT_BLOCKED,
    VERDICT_CONTINUE,
    VERDICT_MET,
    VERDICT_NEEDS_USER,
    Check,
    JudgeResult,
    advance_goal,
    build_continue_prompt,
    evaluator_messages,
    format_status,
    format_turn_transcript,
    goal_kickoff_message,
    mark_acceptance_needs_reverify,
    parse_goal_argument,
    parse_verdict,
    turn_tokens,
    update_acceptance,
)
from aaa.config.settings import Settings
from aaa.runtime import prompt as prompt_mod
from aaa.sessions import goals as goal_store
from aaa.sessions.goals import (
    PAUSE_BLOCKED,
    PAUSE_FAILURE,
    PAUSE_JUDGE_ERROR,
    PAUSE_LIMIT,
    PAUSE_NEEDS_USER,
    PAUSE_NO_PROGRESS,
    PAUSE_PLAN,
    PAUSE_RESTORE,
    PAUSE_SWITCH,
    STATUS_ACTIVE,
    STATUS_COMPLETED,
    STATUS_PAUSED,
    STATUS_STOPPED,
    Goal,
)


def make_goal(**overrides) -> Goal:
    values = dict(
        condition="pytest 全部通过",
        token_budget=10_000,
        max_turns=5,
        status=STATUS_ACTIVE,
        tokens_used=0,
        turns=0,
        failures=0,
        idle_turns=0,
    )
    values.update(overrides)
    return Goal(**values)


def summary(content="已运行测试", *, usage=(100, 50, 0, 0), tool_log=None, **extra):
    data = {"content": content, "usage": usage, "tool_log": tool_log or []}
    data.update(extra)
    return data


def judge_returning(verdict, reason="判定理由", checks=(), reverify=()):
    calls = []

    def judge(goal, transcript):
        calls.append((goal, transcript))
        return JudgeResult(verdict, reason, checks, reverify)

    judge.calls = calls
    return judge


class GoalStoreTest(unittest.TestCase):
    def setUp(self):
        self.db = Path(self.enterContext(tempfile.TemporaryDirectory())) / "sessions.db"

    def test_save_load_pause_delete_roundtrip(self) -> None:
        goal = make_goal()
        goal_store.save("s1", goal, self.db)
        loaded = goal_store.load("s1", self.db)
        self.assertEqual(loaded.condition, goal.condition)
        self.assertEqual(loaded.status, STATUS_ACTIVE)
        paused = goal_store.pause("s1", PAUSE_RESTORE, self.db)
        self.assertEqual((paused.status, paused.pause_kind), (STATUS_PAUSED, PAUSE_RESTORE))
        self.assertEqual(goal_store.load("s1", self.db).pause_kind, PAUSE_RESTORE)
        self.assertIsNone(goal_store.pause("s1", "user", self.db))
        goal_store.delete("s1", self.db)
        self.assertIsNone(goal_store.load("s1", self.db))
        # 库不存在、没有记录时返回 None。
        self.assertIsNone(goal_store.load("missing", self.db / "nope.db"))

    def test_copy_pauses_and_skips_finished_goals(self) -> None:
        running = make_goal(status=STATUS_ACTIVE, elapsed_ms=2000)
        goal_store.save("source", running, self.db)
        copied = goal_store.copy("source", "forked", self.db)
        self.assertEqual(copied.status, STATUS_PAUSED)
        self.assertEqual(goal_store.load("forked", self.db).elapsed_ms, running.elapsed_ms)
        self.assertEqual(goal_store.load("forked", self.db).condition, running.condition)
        goal_store.save("done", make_goal(status=STATUS_COMPLETED), self.db)
        self.assertIsNone(goal_store.copy("done", "done-fork", self.db))
        self.assertIsNone(goal_store.load("done-fork", self.db))

    def test_goal_validation_and_injection(self) -> None:
        with self.assertRaises(ValueError):
            Goal(condition=" ", token_budget=100, max_turns=1)
        with self.assertRaises(ValueError):
            Goal(condition="x", token_budget=0, max_turns=1)
        with self.assertRaises(ValueError):
            Goal(condition="x", token_budget=100, max_turns=1, status="bogus")
        self.assertIn("<condition>", make_goal().injection())
        self.assertIn("pytest 全部通过", make_goal(status=STATUS_PAUSED).injection())
        self.assertEqual(make_goal(status=STATUS_COMPLETED).injection(), "")
        self.assertEqual(make_goal(status=STATUS_STOPPED).injection(), "")


class ParseGoalArgumentTest(unittest.TestCase):
    def setUp(self):
        self.settings = Settings()

    def test_condition_and_flags(self) -> None:
        self.assertEqual(parse_goal_argument("让 pytest 全部通过", self.settings),
                         ("让 pytest 全部通过", None, None))
        self.assertEqual(parse_goal_argument("--budget 50000 --turns 8 修复登录", self.settings),
                         ("修复登录", 50000, 8))

    def test_invalid_arguments(self) -> None:
        for raw in ("", "   ", "--budget 0 条件", "--budget abc 条件", "--turns", "--budget -5 条件"):
            with self.assertRaises(ValueError):
                parse_goal_argument(raw, self.settings)
        with self.assertRaises(ValueError):
            parse_goal_argument("x" * 600, self.settings)


class VerdictParsingTest(unittest.TestCase):
    def test_parse_valid_variants(self) -> None:
        met = '{"verdict":"met","reason":"测试通过","checks":[{"item":1,"tool":2,"quote":"3 passed"}]}'
        self.assertEqual(parse_verdict(met), JudgeResult("met", "测试通过", (Check(1, 2, "3 passed"),)))
        fenced = '```json\n{"verdict":"continue","reason":"还差一步","reverify":[2]}\n```'
        self.assertEqual(parse_verdict(fenced), JudgeResult("continue", "还差一步", reverify=(2,)))
        wrapped = '结论如下：{"verdict":"needs_user","reason":"需要授权"} 谢谢'
        self.assertEqual(parse_verdict(wrapped), JudgeResult("needs_user", "需要授权"))

    def test_reject_invalid_output(self) -> None:
        for raw in ("", "met", '{"verdict":"maybe","reason":"x"}', '{"verdict":"met"}',
                    '{"verdict":"met","reason":""}', "[]",
                    '{"verdict":"met","reason":"x","checks":[{"item":1,"tool":true,"quote":"ok"}]}',
                    '{"verdict":"met","reason":"x","checks":[{"item":1,"tool":1,"quote":" "}]}',
                    '{"verdict":"met","reason":"x","reverify":[0]}'):
            self.assertIsNone(parse_verdict(raw), raw)

    def test_evaluator_messages_state_evidence_rule(self) -> None:
        goal = make_goal(last_reason="上轮没跑测试")
        messages = evaluator_messages(goal, "工具调用记录：1. run_shell_command pytest → 3 passed")
        self.assertEqual([m.role for m in messages], ["system", "user"])
        self.assertIn("口头声称完成不算证据", messages[0].content)
        self.assertIn(goal.condition, messages[1].content)
        self.assertIn("pytest → 3 passed", messages[1].content)
        self.assertIn("上轮没跑测试", messages[1].content)

    def test_transcript_keeps_tool_results_and_clips(self) -> None:
        log = [{"tool": "run_shell_command", "args": {"cmd": "pytest"},
                "result": "x" * 5000, "error": None}]
        transcript = format_turn_transcript(
            {"content": "完成", "tool_log": log}, user_text="跑测试")
        self.assertIn("run_shell_command", transcript)
        self.assertIn("已截断", transcript)
        self.assertIn("用户输入", transcript)
        empty = format_turn_transcript({"content": "", "tool_log": []})
        self.assertIn("没有调用工具", empty)

    def test_turn_tokens_sums_usage_or_falls_back(self) -> None:
        self.assertEqual(turn_tokens({"usage": (100, 50, 20, 10)}), 180)
        self.assertEqual(turn_tokens({"tokens": 321}), 321)
        self.assertEqual(turn_tokens({}), 0)


class AdvanceGoalTest(unittest.TestCase):
    def setUp(self):
        self.settings = Settings()

    def _advance(self, goal, data, judge, user_text=""):
        return advance_goal(goal, data, user_text, judge=judge, settings=self.settings)

    def test_met_completes_goal(self) -> None:
        goal = make_goal(turns=1)
        judge = judge_returning(VERDICT_MET, "pytest 显示 3 passed")
        outcome = self._advance(goal, summary(usage=(100, 50, 0, 0)), judge)
        self.assertEqual(outcome.goal.status, STATUS_COMPLETED)
        self.assertEqual(outcome.goal.last_verdict, VERDICT_MET)
        self.assertEqual(outcome.goal.turns, 2)
        self.assertEqual(outcome.goal.tokens_used, 150)
        self.assertIsNone(outcome.next_prompt)
        self.assertIn("目标达成", outcome.notice)
        self.assertTrue(outcome.changed)

    def test_continue_builds_next_prompt(self) -> None:
        judge = judge_returning(VERDICT_CONTINUE, "还差一个用例")
        outcome = self._advance(make_goal(), summary(tool_log=[{"tool": "read_file", "result": "ok"}]), judge)
        self.assertEqual(outcome.goal.status, STATUS_ACTIVE)
        self.assertEqual(outcome.goal.last_verdict, VERDICT_CONTINUE)
        self.assertIn("目标尚未达成", outcome.next_prompt)
        self.assertIn("pytest 全部通过", outcome.next_prompt)
        self.assertIn("还差一个用例", outcome.next_prompt)
        self.assertIsNone(outcome.notice)
        self.assertEqual(outcome.goal.idle_turns, 0)

    def test_budget_and_turn_guards_stop(self) -> None:
        judge = judge_returning(VERDICT_CONTINUE, "继续")
        over_budget = make_goal(token_budget=100, tokens_used=50)
        outcome = self._advance(over_budget, summary(usage=(60, 0, 0, 0)), judge)
        self.assertEqual(outcome.goal.status, STATUS_ACTIVE)
        self.assertEqual(outcome.goal.tokens_used, 110)
        self.assertIsNotNone(outcome.next_prompt)

        last_turn = make_goal(max_turns=1)
        outcome = self._advance(last_turn, summary(usage=(10, 0, 0, 0)), judge)
        self.assertEqual(outcome.goal.status, STATUS_PAUSED)
        self.assertEqual(outcome.goal.pause_kind, PAUSE_LIMIT)
        self.assertIn("轮次上限", outcome.goal.stop_reason)
        self.assertIsNone(outcome.next_prompt)

    def test_needs_user_pauses_until_user_replies(self) -> None:
        judge = judge_returning(VERDICT_NEEDS_USER, "需要确认是否删除旧表")
        outcome = self._advance(make_goal(), summary(), judge)
        self.assertEqual(outcome.goal.status, STATUS_PAUSED)
        self.assertEqual(outcome.goal.pause_kind, PAUSE_NEEDS_USER)
        self.assertIn("需要你的输入", outcome.notice)
        self.assertIsNone(outcome.next_prompt)

    def test_limits_stop_before_any_pause_outcome(self) -> None:
        needs_user = judge_returning(VERDICT_NEEDS_USER, "需要确认")
        over_budget = self._advance(make_goal(token_budget=100, tokens_used=95),
                                    summary(usage=(10, 0, 0, 0)), needs_user)
        self.assertEqual(over_budget.goal.status, STATUS_PAUSED)
        self.assertEqual(over_budget.goal.pause_kind, PAUSE_NEEDS_USER)
        self.assertIsNone(over_budget.next_prompt)

        last_turn = self._advance(make_goal(max_turns=1), summary(), needs_user)
        self.assertEqual(last_turn.goal.status, STATUS_PAUSED)
        self.assertEqual(last_turn.goal.pause_kind, PAUSE_LIMIT)

        judge_down = self._advance(make_goal(token_budget=100, tokens_used=95),
                                   summary(usage=(10, 0, 0, 0)), judge_returning(None, "超时"))
        self.assertEqual(judge_down.goal.status, STATUS_PAUSED)
        self.assertEqual(judge_down.goal.pause_kind, PAUSE_JUDGE_ERROR)

        error = self._advance(make_goal(token_budget=100, tokens_used=95),
                              summary(usage=(10, 0, 0, 0), error=True), needs_user)
        self.assertEqual(error.goal.status, STATUS_PAUSED)
        self.assertEqual(error.goal.pause_kind, PAUSE_FAILURE)

    def test_judge_failure_pauses(self) -> None:
        outcome = self._advance(make_goal(failures=1), summary(), judge_returning(None, "判定器请求失败：timeout"))
        self.assertEqual(outcome.goal.status, STATUS_PAUSED)
        self.assertEqual(outcome.goal.pause_kind, PAUSE_JUDGE_ERROR)
        self.assertEqual(outcome.goal.failures, 1)
        self.assertIn("判定器不可用", outcome.notice)
        self.assertIsNone(outcome.next_prompt)

    def test_error_and_empty_turn_pause_and_retry_transient(self) -> None:
        judge = judge_returning(VERDICT_CONTINUE)
        failed = summary(error=True, error_type="RunError")
        first = self._advance(make_goal(), failed, judge)
        self.assertEqual((first.goal.status, first.goal.pause_kind), (STATUS_PAUSED, PAUSE_FAILURE))
        self.assertEqual(first.goal.failures, 1)
        second = self._advance(replace(first.goal, status=STATUS_ACTIVE), failed, judge)
        self.assertEqual(second.goal.status, STATUS_PAUSED)
        self.assertEqual(second.goal.pause_kind, PAUSE_FAILURE)
        self.assertEqual(second.goal.failures, 2)
        empty = self._advance(make_goal(), {"content": "", "usage": (1, 0, 0, 0), "tool_log": []}, judge)
        self.assertEqual(empty.goal.pause_kind, PAUSE_FAILURE)
        self.assertIn("空响应", empty.goal.stop_reason)
        # 正常一轮清空失败计数。
        ok = self._advance(make_goal(failures=1), summary(tool_log=[{"tool": "x"}]), judge)
        self.assertEqual(ok.goal.failures, 0)

        transient = summary(error=True, error_type="TimeoutError")
        retry = self._advance(make_goal(), transient, judge)
        self.assertEqual(retry.goal.status, STATUS_ACTIVE)
        self.assertEqual(retry.goal.failures, 1)
        self.assertIsNotNone(retry.next_prompt)
        self.assertGreater(retry.retry_delay, 0)
        second_retry = self._advance(retry.goal, transient, judge)
        third_retry = self._advance(second_retry.goal, transient, judge)
        self.assertEqual(third_retry.goal.status, STATUS_ACTIVE)
        paused = self._advance(third_retry.goal, transient, judge)
        self.assertEqual((paused.goal.status, paused.goal.pause_kind), (STATUS_PAUSED, PAUSE_FAILURE))
        self.assertEqual(paused.goal.failures, 4)

        # 已调用工具后失败不自动重放，直接暂停保留进度。
        with_tools = summary(
            error=True, error_type="TimeoutError",
            tool_log=[{"tool": "write_file", "args": {"path": "a"}, "result": "ok"}],
        )
        side_effect_pause = self._advance(make_goal(), with_tools, judge)
        self.assertEqual(
            (side_effect_pause.goal.status, side_effect_pause.goal.pause_kind),
            (STATUS_PAUSED, PAUSE_FAILURE),
        )
        self.assertIn("禁止盲目重放", side_effect_pause.goal.stop_reason)
        self.assertIsNone(side_effect_pause.next_prompt)

        # 有 run_id 时改用 Agno 原生续接，不重放整轮；后续正常轮清除续接标识。
        with_run_id = dict(with_tools, run_id="run-123")
        native = self._advance(make_goal(), with_run_id, judge)
        self.assertEqual(native.goal.status, STATUS_ACTIVE)
        self.assertEqual(native.goal.resume_run_id, "run-123")
        self.assertIsNotNone(native.next_prompt)
        self.assertIn("Agno 原生续接", native.goal.stop_reason)
        finished = self._advance(native.goal, summary(tool_log=[{"tool": "read_file"}]), judge)
        self.assertEqual(finished.goal.resume_run_id, "")

    def test_blocked_verdict_pauses_without_auto_resume(self) -> None:
        outcome = self._advance(
            make_goal(), summary(),
            judge_returning(VERDICT_BLOCKED, "当前授权无法访问外部服务"),
        )
        self.assertEqual(outcome.goal.status, STATUS_PAUSED)
        self.assertEqual(outcome.goal.pause_kind, PAUSE_BLOCKED)
        self.assertIsNone(outcome.next_prompt)
        self.assertIn("无法完成", outcome.notice)

    def test_judge_evidence_rolls_and_truncates(self) -> None:
        seen = []

        def judge(goal, transcript):
            seen.append((goal.evidence, transcript))
            return JudgeResult(VERDICT_CONTINUE, "继续")

        first = self._advance(make_goal(), summary(content="第一轮证据", tool_log=[{"tool": "read_file", "result": "A"}]), judge)
        second = self._advance(first.goal, summary(content="第二轮证据", tool_log=[{"tool": "read_file", "result": "B"}]), judge)
        self.assertIn("第一轮证据", second.goal.evidence)
        self.assertIn("第二轮证据", second.goal.evidence)
        self.assertEqual(seen[1][0], seen[1][1])

        self.settings.set("goal.judge_evidence_chars", 1000)
        long_summary = summary(content="最近证据" + "Z" * 5000, tool_log=[{"tool": "read_file", "result": "NEW"}])
        outcome = self._advance(second.goal, long_summary, judge)
        self.assertLessEqual(len(outcome.goal.evidence), 1000)
        self.assertIn("较早证据已截断", outcome.goal.evidence)
        self.assertIn("NEW", outcome.goal.evidence)

    def test_cancel_keeps_active_for_steering_and_counts_started_turn(self) -> None:
        goal = make_goal()
        outcome = self._advance(goal, {"content": "", "cancelled": True, "usage": (10, 0, 0, 0),
                                       "tool_log": []}, judge_returning(VERDICT_CONTINUE))
        self.assertEqual(outcome.goal.status, STATUS_ACTIVE)
        self.assertEqual((outcome.goal.turns, outcome.goal.turns_total), (1, 1))
        self.assertEqual(outcome.goal.tokens_used, 10)
        self.assertEqual(outcome.goal.failures, 0)
        self.assertIsNone(outcome.next_prompt)

    def test_no_progress_pauses_after_threshold(self) -> None:
        judge = judge_returning(VERDICT_CONTINUE, "还在想")
        first = self._advance(make_goal(max_turns=20), summary(content="只有描述"), judge)
        self.assertEqual(first.goal.status, STATUS_ACTIVE)
        self.assertEqual(first.goal.idle_turns, 1)
        current = first
        for _ in range(6):
            current = self._advance(current.goal, summary(content="还是没有工具"), judge)
            self.assertEqual(current.goal.status, STATUS_ACTIVE)
        second = self._advance(current.goal, summary(content="还是没有工具"), judge)
        self.assertEqual(second.goal.status, STATUS_PAUSED)
        self.assertEqual(second.goal.pause_kind, PAUSE_NO_PROGRESS)
        self.assertIsNone(second.next_prompt)
        # 有工具调用则清零。
        progressed = self._advance(first.goal, summary(tool_log=[{"tool": "read_file"}]), judge)
        self.assertEqual(progressed.goal.idle_turns, 0)
        self.assertEqual(progressed.goal.status, STATUS_ACTIVE)

    def test_inactive_goal_is_untouched(self) -> None:
        for status in (STATUS_PAUSED, STATUS_COMPLETED, STATUS_STOPPED):
            goal = make_goal(status=status)
            outcome = self._advance(goal, summary(), judge_returning(VERDICT_MET))
            self.assertIs(outcome.goal, goal)
            self.assertFalse(outcome.changed)

    def test_notice_and_prompt_helpers(self) -> None:
        goal = make_goal()
        self.assertIn("目标条件", goal_kickoff_message(goal))
        self.assertIn("自动续跑", build_continue_prompt(make_goal(turns=1, last_reason="缺测试")))
        paused = make_goal(status=STATUS_PAUSED, pause_kind=PAUSE_PLAN)
        plan_text = format_status(paused)
        self.assertIn("plan 模式", plan_text)
        self.assertNotIn("由用户暂停", plan_text)
        restored = format_status(make_goal(status=STATUS_PAUSED, pause_kind=PAUSE_RESTORE))
        self.assertIn("切换会话、重启或续接", restored)
        self.assertNotIn("由用户暂停", restored)
        completed = make_goal(status=STATUS_COMPLETED, last_reason="做到了")
        self.assertIn("达成理由", format_status(completed))


class GoalPromptTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(prompt_mod, "SYSTEM_PROMPT_FILE", self.tmp / "SYSTEM.md"))
        self.enterContext(mock.patch.object(prompt_mod, "APPEND_SYSTEM_PROMPT_FILE", self.tmp / "APPEND.md"))

    def test_block_after_collaboration_block_with_new_rules(self) -> None:
        result = prompt_mod.instructions_for(
            "read-only", set(), work_mode="plan", work_mode_prompt="先规划",
            active_goal=make_goal().injection(),
        )
        self.assertTrue(result.endswith("</active_goal>"))
        self.assertGreater(result.index("<active_goal>"), result.index("</work_mode>"))
        self.assertIn("<condition>", result)
        self.assertIn("独立判定器", result)
        for old in ("<goal_proposal>", "<goal_check>", "<goal_close>"):
            self.assertNotIn(old, result)
        self.assertTrue(prompt_mod.goal_guidance())

    def test_no_goal_injects_nothing(self) -> None:
        base = prompt_mod.instructions_for("read-only", set())
        same = prompt_mod.instructions_for("read-only", set(), active_goal="  \n")
        self.assertNotIn("<active_goal>", base)
        self.assertEqual(base, same)


class GoalStateTest(unittest.TestCase):
    """AppState 上的目标设定、暂停/继续/解除、会话恢复/fork 与非交互固定态。"""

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
            mock.patch("aaa.cli.state.DB_FILE", self.root / "sessions.db"),
            mock.patch("aaa.cli.goal.DB_FILE", self.root / "sessions.db"),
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

    def test_set_goal_injects_and_persists(self) -> None:
        state = self._start(interactive=True)
        before = state.runnable
        goal = state.set_goal("pytest 全部通过", token_budget=5000, max_turns=4)
        self.assertEqual((goal.condition, goal.token_budget, goal.max_turns), ("pytest 全部通过", 5000, 4))
        self.assertIsNot(state.runnable, before)
        self.assertIn("<condition>", state.runnable.instructions)
        self.assertIn("pytest 全部通过", state.runnable.instructions)
        loaded = goal_store.load(state.session_id, self.root / "sessions.db")
        self.assertEqual(loaded.condition, "pytest 全部通过")
        self.assertEqual(loaded.status, STATUS_ACTIVE)
        # `goal` 是内置工作模式，同时保留独立 `/goal` 命令。
        self.assertIn("goal", [m.id for m in state.work_modes])
        self.assertEqual(state.work_mode, "goal")

    def test_switching_away_from_goal_pauses_and_does_not_auto_resume(self) -> None:
        state = self._start(interactive=True)
        state.set_goal("切换模式测试")
        self.assertEqual(state.work_mode, "goal")
        state.set_work_mode("default")
        self.assertEqual((state.goal.status, state.goal.pause_kind), (STATUS_PAUSED, PAUSE_SWITCH))
        state.set_work_mode("goal")
        self.assertEqual((state.goal.status, state.goal.pause_kind), (STATUS_PAUSED, PAUSE_SWITCH))
        state.resume_goal()
        self.assertEqual(state.goal.status, STATUS_ACTIVE)

    def test_work_command_shares_goal_control_and_stop_is_terminal(self) -> None:
        state = self._start(interactive=True)
        state.set_goal("共享控制测试")
        state.pause_goal("user")
        self.assertEqual(work_command(state, "resume"), "resume")
        self.assertEqual((state.goal.status, state.goal.pause_kind), (STATUS_ACTIVE, ""))
        goal_subcommand(state, "stop")
        self.assertEqual(state.goal.status, STATUS_STOPPED)
        self.assertEqual(goal_store.load(state.session_id, self.root / "sessions.db").status, STATUS_STOPPED)
        with self.assertRaises(ValueError):
            state.resume_goal()
        work_command(state, "clear")
        self.assertIsNone(state.goal)

    def test_pause_resume_do_not_rebuild_and_clear_does(self) -> None:
        state = self._start(interactive=True)
        state.set_goal("完成目标")
        with mock.patch.object(state, "rebuild_runnable", wraps=state.rebuild_runnable) as rebuild:
            state.pause_goal("user")
            self.assertEqual((state.goal.status, state.goal.pause_kind), (STATUS_PAUSED, "user"))
            state.resume_goal()
            self.assertEqual(state.goal.status, STATUS_ACTIVE)
            rebuild.assert_not_called()
        with mock.patch.object(state, "rebuild_runnable", wraps=state.rebuild_runnable) as rebuild:
            state.clear_goal()
        self.assertEqual(rebuild.call_count, 1)
        self.assertIsNone(state.goal)
        self.assertNotIn("<active_goal>", state.runnable.instructions)
        self.assertIsNone(goal_store.load(state.session_id, self.root / "sessions.db"))

    def test_replace_and_rollback_on_rebuild_failure(self) -> None:
        state = self._start(interactive=True)
        state.set_goal("第一版目标")
        with mock.patch.object(state, "rebuild_runnable", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                state.set_goal("第二版目标")
        self.assertEqual(state.goal.condition, "第一版目标")
        loaded = goal_store.load(state.session_id, self.root / "sessions.db")
        self.assertEqual(loaded.condition, "第一版目标")
        state.set_goal("第二版目标")
        self.assertIn("第二版目标", state.runnable.instructions)
        with mock.patch.object(state, "rebuild_runnable", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                state.clear_goal()
        self.assertIsNotNone(state.goal)
        self.assertIsNotNone(goal_store.load(state.session_id, self.root / "sessions.db"))

    def test_session_switch_persists_pause_and_fork_copies(self) -> None:
        state = self._start(interactive=True)
        home = state.session_id
        state.set_goal("跨会话目标")
        state.select_session(None)
        self.assertNotEqual(state.session_id, home)
        self.assertIsNone(state.goal)
        self.assertNotIn("<active_goal>", state.runnable.instructions)
        self.assertEqual(goal_store.load(home, self.root / "sessions.db").status, STATUS_PAUSED)
        state.select_session(SimpleNamespace(session_id=home))
        self.assertEqual(state.goal.condition, "跨会话目标")
        self.assertEqual(state.goal.status, STATUS_PAUSED)
        self.assertIn("跨会话目标", state.runnable.instructions)
        with mock.patch.object(state, "rebuild_runnable", wraps=state.rebuild_runnable) as rebuild:
            state.select_session(None, keep_work_mode=True)
        self.assertNotEqual(state.session_id, home)
        self.assertEqual(state.goal.condition, "跨会话目标")
        self.assertEqual(state.goal.status, STATUS_PAUSED)
        self.assertEqual(goal_store.load(home, self.root / "sessions.db").condition, "跨会话目标")
        rebuild.assert_not_called()

    def test_restart_restores_active_as_paused(self) -> None:
        state = self._start(interactive=True)
        session_id = state.session_id
        state.set_goal("重启恢复")
        # 模拟进程崩溃：库里仍是 active。
        goal_store.save(session_id, state.goal, self.root / "sessions.db")
        state.close_memory()
        state.runnable.db.db_engine.dispose()
        restarted = self._start(interactive=True)
        restarted.select_session(SimpleNamespace(session_id=session_id))
        self.assertEqual(restarted.goal.condition, "重启恢复")
        self.assertEqual(restarted.goal.status, STATUS_PAUSED)
        self.assertEqual(restarted.goal.pause_kind, PAUSE_RESTORE)
        self.assertIn("重启恢复", restarted.runnable.instructions)

    def test_plan_mode_pauses_and_resumes_goal(self) -> None:
        state = self._start(interactive=True)
        state.set_goal("规划期间暂停")
        state.set_work_mode("plan")
        self.assertEqual((state.goal.status, state.goal.pause_kind), (STATUS_PAUSED, PAUSE_PLAN))
        self.assertEqual(goal_store.load(state.session_id, self.root / "sessions.db").status, STATUS_PAUSED)
        state.set_work_mode("default")
        self.assertEqual(state.goal.status, STATUS_PAUSED)
        self.assertEqual(
            goal_store.load(state.session_id, self.root / "sessions.db").status, STATUS_PAUSED,
        )

    def test_plan_mode_blocks_setting_and_resuming_goal(self) -> None:
        state = self._start(interactive=True)
        state.set_work_mode("plan")
        with self.assertRaises(ValueError):
            state.set_goal("plan 里不能设目标")
        self.assertIsNone(state.goal)
        self.assertEqual(state.work_mode, "plan")
        state.set_work_mode("default")
        state.set_goal("离开 plan 再设")
        state.set_work_mode("plan")
        self.assertEqual((state.goal.status, state.goal.pause_kind), (STATUS_PAUSED, PAUSE_PLAN))
        with self.assertRaises(ValueError):
            state.resume_goal()
        self.assertEqual(state.goal.status, STATUS_PAUSED)

    def test_plan_pause_normalized_after_session_switch(self) -> None:
        state = self._start(interactive=True)
        home = state.session_id
        state.set_goal("plan 暂停跨会话")
        state.set_work_mode("plan")
        self.assertEqual(state.goal.pause_kind, PAUSE_PLAN)
        state.select_session(None)
        state.select_session(SimpleNamespace(session_id=home))
        self.assertEqual((state.goal.status, state.goal.pause_kind), (STATUS_PAUSED, PAUSE_RESTORE))
        # 再进出 plan 不应把跨会话恢复的目标自动激活。
        state.set_work_mode("plan")
        state.set_work_mode("default")
        self.assertEqual((state.goal.status, state.goal.pause_kind), (STATUS_PAUSED, PAUSE_RESTORE))

    def test_resume_keeps_failure_streak_and_refuses_exhausted_limits(self) -> None:
        state = self._start(interactive=True)
        state.set_goal("失败计数")
        failed = replace(state.goal, status=STATUS_PAUSED, pause_kind=PAUSE_FAILURE, failures=1)
        goal_store.save(state.session_id, failed, self.root / "sessions.db")
        state.apply_goal(failed)
        state.resume_goal()
        self.assertEqual(state.goal.failures, 1)
        outcome = goal_mod.advance_goal(
            state.goal, summary(error=True, error_type="Boom"), "",
            judge=judge_returning(VERDICT_CONTINUE), settings=state.settings,
        )
        self.assertEqual(outcome.goal.status, STATUS_PAUSED)
        self.assertEqual(outcome.goal.pause_kind, PAUSE_FAILURE)

        # token 只读统计，不再阻止继续。
        over_budget = replace(state.goal, status=STATUS_PAUSED, tokens_used=10_000, token_budget=10_000)
        goal_store.save(state.session_id, over_budget, self.root / "sessions.db")
        state.apply_goal(over_budget)
        state.resume_goal()
        self.assertEqual(state.goal.status, STATUS_ACTIVE)
        # 轮次上限暂停后显式继续清零当前轮次额度。
        turn_exhausted = replace(
            state.goal, status=STATUS_PAUSED, pause_kind=PAUSE_LIMIT,
            turns=5, turns_total=5, max_turns=5,
        )
        goal_store.save(state.session_id, turn_exhausted, self.root / "sessions.db")
        state.apply_goal(turn_exhausted)
        state.resume_goal()
        self.assertEqual((state.goal.status, state.goal.turns, state.goal.turns_total), (STATUS_ACTIVE, 0, 5))
        continued = goal_mod.advance_goal(
            state.goal, summary(tool_log=[{"tool": "read_file"}]), "",
            judge=judge_returning(VERDICT_CONTINUE), settings=state.settings,
        )
        self.assertEqual((continued.goal.turns, continued.goal.turns_total), (1, 6))

    def test_pause_during_judge_is_not_overwritten_and_tokens_counted(self) -> None:
        state = self._start(interactive=True)
        state.set_goal("判定期间暂停")
        db = self.root / "sessions.db"

        def judge_pauses_goal(_state, _goal, _transcript):
            state.pause_goal("user")
            clock.return_value = 9.5
            return JudgeResult(VERDICT_MET, "其实达成了")

        with mock.patch.object(goal_mod, "judge_goal", side_effect=judge_pauses_goal), \
                mock.patch.object(goal_mod, "monotonic", return_value=8) as clock:
            info = goal_mod.advance_session_goal(
                state, state.session_id, summary(usage=(10, 5, 0, 0)), was_active=True, started_at=6,
            )
        self.assertEqual(info["goal"].status, STATUS_PAUSED)
        self.assertEqual(info["goal"].pause_kind, "user")
        self.assertIsNone(info["notice"])
        self.assertIsNone(info["next"])
        stored = goal_store.load(state.session_id, db)
        self.assertEqual(stored.status, STATUS_PAUSED)
        self.assertEqual(stored.tokens_used, 15)
        self.assertEqual((stored.elapsed_ms, stored.turns_total), (3500, 1))

    def test_pause_mid_turn_accounts_tokens(self) -> None:
        state = self._start(interactive=True)
        state.set_goal("Esc 记账")
        db = self.root / "sessions.db"
        goal_store.pause(state.session_id, "user", db)
        with mock.patch.object(goal_mod, "monotonic", return_value=4):
            info = goal_mod.advance_session_goal(
                state, state.session_id, summary(usage=(10, 5, 0, 0), cancelled=True),
                was_active=True, started_at=2.75,
            )
        self.assertEqual(info["goal"].status, STATUS_PAUSED)
        self.assertIsNone(info["next"])
        stored = goal_store.load(state.session_id, db)
        self.assertEqual((stored.tokens_used, stored.elapsed_ms, stored.turns_total), (15, 1250, 1))
        self.assertIn("累计耗时 00:01", format_status(stored))
        goal_mod.advance_session_goal(state, state.session_id, summary(), user_text="讨论")
        self.assertEqual(goal_store.load(state.session_id, db).elapsed_ms, 1250)

    def test_last_turn_paused_by_user_can_resume_and_reset_quota(self) -> None:
        state = self._start(interactive=True)
        state.set_goal("最后轮中断", max_turns=2)
        db = self.root / "sessions.db"
        goal = goal_store.load(state.session_id, db)
        goal_store.save(state.session_id, replace(goal, turns=2, turns_total=2), db)
        state.apply_goal(goal_store.load(state.session_id, db))
        state.pause_goal("user")
        state.resume_goal()
        resumed = goal_store.load(state.session_id, db)
        self.assertEqual((resumed.turns, resumed.turns_total), (0, 2))
        self.assertEqual(resumed.status, STATUS_ACTIVE)

    def test_needs_user_reply_that_resumes_goal_accounts_work_time(self) -> None:
        state = self._start(interactive=True)
        state.set_goal("阻塞解除计耗时")
        state.pause_goal(PAUSE_NEEDS_USER)
        db = self.root / "sessions.db"
        with mock.patch.object(goal_mod, "judge_blocker_clearance", return_value=True), \
                mock.patch.object(goal_mod, "judge_goal", return_value=JudgeResult(VERDICT_CONTINUE, "继续")), \
                mock.patch.object(goal_mod, "monotonic", return_value=9.0):
            info = goal_mod.advance_session_goal(
                state, state.session_id, summary(usage=(10, 5, 0, 0)),
                user_text="确认继续", was_active=False, started_at=6.5,
            )
        self.assertEqual(info["goal"].status, STATUS_ACTIVE)
        self.assertEqual(goal_store.load(state.session_id, db).elapsed_ms, 2500)

    def test_non_interactive_session_switch_does_not_load_goal(self) -> None:
        state = self._start(interactive=True)
        session_id = state.session_id
        state.set_goal("交互专属")
        state.close_memory()
        state.runnable.db.db_engine.dispose()
        non_interactive = self._start()
        non_interactive.select_session(SimpleNamespace(session_id=session_id))
        self.assertIsNone(non_interactive.goal)
        self.assertNotIn("<active_goal>", non_interactive.runnable.instructions)

    def test_resume_after_user_reply_and_clear(self) -> None:
        state = self._start(interactive=True)
        state.set_goal("等用户回复")
        paused = replace(state.goal, status=STATUS_PAUSED, pause_kind=PAUSE_NEEDS_USER, last_reason="要确认")
        goal_store.save(state.session_id, paused, self.root / "sessions.db")
        state.apply_goal(paused)
        state.resume_goal()
        self.assertEqual(state.goal.status, STATUS_ACTIVE)
        self.assertEqual(state.goal.pause_kind, "")
        with self.assertRaises(ValueError):
            state.set_goal("完成")
            state.apply_goal(replace(state.goal, status=STATUS_COMPLETED))
            state.resume_goal()

    def test_non_interactive_start_has_no_goal(self) -> None:
        state = self._start()
        self.assertIsNone(state.goal)
        self.assertNotIn("<active_goal>", state.runnable.instructions)

    def test_goal_clarification_draft_approval_and_cancel(self) -> None:
        state = self._start(interactive=True)
        original_mode = state.mode
        condition = state.begin_goal_clarification("修复登录并跑通测试", max_turns=4)
        self.assertEqual(condition, "修复登录并跑通测试")
        self.assertEqual(state.work_mode, "goal")
        self.assertIsNone(state.goal)
        self.assertEqual(state.effective_sandbox_mode(), "read-only")
        text = """<goal_contract>
<outcome>pytest 全部通过</outcome>
<deliverables>修复代码与测试输出</deliverables>
<constraints>不修改公开接口</constraints>
<boundaries>仅限 src 与 tests</boundaries>
<stop_conditions>需要改数据库时停下询问</stop_conditions>
</goal_contract>"""
        contract = state.receive_goal_clarification(text)
        self.assertIsNotNone(contract)
        self.assertIs(state.goal_contract_draft, contract)
        approved = state.approve_goal_contract()
        self.assertEqual(approved.max_turns, 4)
        self.assertIn("目标与完成条件：pytest 全部通过", approved.condition)
        self.assertEqual(len(approved.acceptance), 1)
        self.assertEqual(approved.acceptance[0]["status"], "pending")
        verified = update_acceptance(approved, 0, "verified", "pytest 3 passed")
        self.assertEqual(verified.acceptance[0]["status"], "verified")
        recheck = mark_acceptance_needs_reverify(verified)
        self.assertEqual(recheck.acceptance[0]["status"], "needs_reverify")
        with self.assertRaises(ValueError):
            update_acceptance(approved, 0, "unknown")
        self.assertIsNone(state.goal_contract_draft)
        self.assertFalse(state.goal_clarifying)
        self.assertEqual(state.effective_sandbox_mode(), original_mode)

        state.clear_goal()
        state.begin_goal_clarification("取消草案")
        state.receive_goal_clarification(text)
        state.cancel_goal_clarification()
        self.assertIsNone(state.goal)
        self.assertFalse(state.goal_clarifying)
        self.assertIsNone(state.goal_contract_draft)

    def test_needs_user_reply_requires_judge_clearance(self) -> None:
        state = self._start(interactive=True)
        state.set_goal("阻塞解除测试")
        paused = replace(
            state.goal, status=STATUS_PAUSED, pause_kind=PAUSE_NEEDS_USER,
            last_reason="请选择数据库",
        )
        goal_store.save(state.session_id, paused, self.root / "sessions.db")
        state.apply_goal(paused)
        with mock.patch.object(goal_mod, "judge_blocker_clearance", return_value=False):
            info = goal_mod.advance_session_goal(
                state, state.session_id, summary(content="两者有区别"), user_text="两者有什么区别？",
            )
        self.assertEqual((info["goal"].status, info["goal"].pause_kind), (STATUS_PAUSED, PAUSE_NEEDS_USER))
        self.assertIsNone(info["next"])
        self.assertEqual(goal_store.load(state.session_id, self.root / "sessions.db").tokens_used, 0)

        with mock.patch.object(goal_mod, "judge_blocker_clearance", return_value=True), \
                mock.patch.object(goal_mod, "judge_goal", return_value=JudgeResult(VERDICT_CONTINUE, "继续")):
            info = goal_mod.advance_session_goal(
                state, state.session_id, summary(content="已选择 SQLite"), user_text="用 SQLite",
            )
        self.assertEqual(info["goal"].status, STATUS_ACTIVE)
        self.assertIn("已按你的回复继续目标", info["notice"])
        self.assertIsNotNone(info["next"])

    def test_advance_session_goal_saves_verdict(self) -> None:
        state = self._start(interactive=True)
        state.set_goal("测试过关")
        with mock.patch.object(goal_mod, "monotonic", return_value=3):
            retry = goal_mod.advance_session_goal(
                state, state.session_id, summary(error=True, error_type="TimeoutError", usage=(0,)),
                was_active=True, started_at=1,
            )
        self.assertGreater(retry["delay"], 0)

        def judge(*args):
            clock.return_value = 35.25
            return JudgeResult(VERDICT_MET, "输出显示通过")

        with mock.patch.object(goal_mod, "judge_goal", side_effect=judge), \
                mock.patch.object(goal_mod, "monotonic", return_value=34) as clock:
            info = goal_mod.advance_session_goal(
                state, state.session_id, summary(usage=(10, 5, 0, 0)), was_active=True, started_at=31,
            )
        self.assertEqual(info["goal"].status, STATUS_COMPLETED)
        self.assertIn("目标达成", info["notice"])
        self.assertIn("累计运行耗时：00:06", info["notice"])
        stored = goal_store.load(state.session_id, self.root / "sessions.db")
        self.assertEqual(stored.status, STATUS_COMPLETED)
        self.assertEqual((stored.tokens_used, stored.elapsed_ms), (15, 6250))

    def test_user_stop_during_blocker_judge_does_not_restart_goal(self) -> None:
        state = self._start(interactive=True)
        state.set_goal("等待授权")
        state.pause_goal(PAUSE_NEEDS_USER)

        def stop(*args):
            state.stop_goal()
            return True

        with mock.patch.object(goal_mod, "judge_blocker_clearance", side_effect=stop):
            info = goal_mod.advance_session_goal(state, state.session_id, summary(), user_text="确认")
        self.assertEqual(info["goal"].status, STATUS_STOPPED)
        self.assertIsNone(info["next"])
        self.assertEqual(info["goal"].elapsed_ms, 0)


class GoalAcceptanceFlowTest(unittest.TestCase):
    def setUp(self):
        self.settings = Settings()
        self.goal = make_goal(acceptance=(
            {"text": "pytest 通过", "status": "verified", "evidence": "旧测试输出"},
            {"text": "answer.txt 内容正确", "status": "pending", "evidence": ""},
        ))
        self.write = {"tool": "edit_file", "args": {"path": "a"}, "result": "ok", "error": None}
        self.shell = {"tool": "run_shell_command", "args": {"args": ["pytest", "-q"]},
                      "result": "3 passed in 0.1s\n", "error": None}
        self.read = {"tool": "read_file", "args": {"path": "answer.txt"}, "result": "42", "error": None}

    def advance(self, goal, log, *checks, verdict=VERDICT_MET, **extra):
        return advance_goal(
            goal, summary(tool_log=log, **extra), settings=self.settings,
            judge=judge_returning(verdict, "已核对", checks),
        )

    def test_same_turn_reverification_requires_output_after_last_change(self) -> None:
        old = self.advance(self.goal, [self.shell, self.write], Check(1, 1, "3 passed"))
        self.assertEqual(old.goal.acceptance[0]["status"], "needs_reverify")
        self.assertEqual(old.goal.last_verdict, VERDICT_CONTINUE)
        self.assertIn("pytest 通过", old.next_prompt)
        done = self.advance(self.goal, [self.write, self.shell, self.read],
                            Check(1, 2, "3 passed"), Check(2, 3, "42"))
        self.assertEqual(done.goal.status, STATUS_COMPLETED)
        evidence = done.goal.acceptance[0]["evidence"]
        for fragment in ("第 1 轮", "工具 2", "run_shell_command", "pytest", "3 passed"):
            self.assertIn(fragment, evidence)
        self.assertNotIn("旧测试输出", evidence)
        self.assertIn("answer.txt", done.goal.acceptance[1]["evidence"])
        self.assertIn("复验", done.notice)

    def test_partial_evidence_survives_window_and_later_shell_verification(self) -> None:
        first = self.advance(self.goal, [self.write, self.read], Check(2, 2, "42"), verdict=VERDICT_CONTINUE)
        self.assertEqual([i["status"] for i in first.goal.acceptance], ["needs_reverify", "verified"])
        self.settings.set("goal.judge_evidence_chars", 1000)
        final = self.advance(first.goal, [self.shell], Check(1, 1, "3 passed"), content="x" * 2000)
        self.assertEqual(final.goal.status, STATUS_COMPLETED)
        self.assertNotIn("answer.txt", final.goal.evidence)
        self.assertIn("第 1 轮", final.goal.acceptance[1]["evidence"])
        self.assertIn("第 2 轮", final.goal.acceptance[0]["evidence"])

    def test_print_only_shell_output_cannot_verify(self) -> None:
        entry = {"tool": "run_shell_command", "args": {"args": ["echo", "3 passed"]},
                 "result": "3 passed\n", "error": None}
        outcome = self.advance(self.goal, [entry], Check(1, 1, "3 passed"))
        self.assertEqual(outcome.goal.last_verdict, VERDICT_CONTINUE)
        self.assertEqual(outcome.goal.acceptance[0]["status"], "needs_reverify")
        for command in (
            "pytest\nSet-Content x y",
            ["python", "-m", "pip", "install", "x"],
            ["npm", "install"],
            ["cargo", "build"],
        ):
            with self.subTest(command=command):
                bad = {"tool": "run_shell_command", "args": {"args": command},
                       "result": "3 passed\n", "error": None}
                tried = self.advance(self.goal, [bad], Check(1, 1, "3 passed"))
                self.assertEqual(tried.goal.last_verdict, VERDICT_CONTINUE)

    def test_unrelated_read_cannot_verify_items_by_quoting_their_text(self) -> None:
        goal = make_goal(acceptance=(
            {"text": "pytest 通过", "status": "pending", "evidence": ""},
            {"text": "answer.txt 内容正确", "status": "pending", "evidence": ""},
        ))
        entry = {"tool": "read_file", "args": {"path": "README.md"},
                 "result": "README: pytest 通过 answer.txt 内容正确\n", "error": None}
        outcome = self.advance(goal, [entry], Check(1, 1, "pytest 通过"), Check(2, 1, "answer.txt 内容正确"))
        self.assertEqual(outcome.goal.last_verdict, VERDICT_CONTINUE)
        self.assertEqual([i["status"] for i in outcome.goal.acceptance], ["pending", "pending"])

    def test_met_requires_item_specific_fresh_usable_output(self) -> None:
        changed = self.advance(self.goal, [self.write, self.shell]).goal
        failures = (
            (self.read, ()), (self.read, (Check(1, 1, "42"),)),
            (self.write, (Check(1, 1, "ok"),)),
            (self.shell, (Check(1, 2, "3 passed"),)),
            (self.shell, (Check(1, 1, "4 passed"),)),
            (dict(self.shell, error="已拒绝"), (Check(1, 1, "3 passed"),)),
            (dict(self.shell, result="Error: exit code 1"), (Check(1, 1, "exit code 1"),)),
            (dict(self.shell, result="1 failed, 3 passed"), (Check(1, 1, "3 passed"),)),
            (dict(self.shell, result="3 passed\n[output truncated]"), (Check(1, 1, "3 passed"),)),
            (dict(self.shell, result="3 passed" + "X" * 3000), (Check(1, 1, "3 passed"),)),
            (dict(self.shell, result=None), (Check(1, 1, "3 passed"),)),
        )
        for entry, checks in failures:
            with self.subTest(entry=entry, checks=checks):
                outcome = self.advance(changed, [entry], *checks)
                self.assertEqual(outcome.goal.last_verdict, VERDICT_CONTINUE)
                self.assertEqual([i["status"] for i in outcome.goal.acceptance], ["needs_reverify", "pending"])
        partial = self.advance(changed, [self.shell], Check(1, 1, "3 passed"))
        self.assertEqual(partial.goal.last_verdict, VERDICT_CONTINUE)
        self.assertEqual([i["status"] for i in partial.goal.acceptance], ["verified", "pending"])

    def test_invalidation_survives_error_or_interruption_and_judge_review(self) -> None:
        for extra in ({"cancelled": True}, {"error": True}):
            outcome = self.advance(self.goal, [self.write], **extra)
            self.assertEqual(outcome.goal.acceptance[0]["status"], "needs_reverify")
        outcome = advance_goal(
            self.goal, summary(tool_log=[self.read]), settings=self.settings,
            judge=judge_returning(VERDICT_MET, "需要复验", (Check(2, 1, "42"),), reverify=(1,)),
        )
        self.assertEqual(outcome.goal.last_verdict, VERDICT_CONTINUE)
        self.assertEqual(outcome.goal.acceptance[0]["status"], "needs_reverify")


if __name__ == "__main__":
    unittest.main()
