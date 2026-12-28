"""无 TTY 单元测试：覆盖 InteractiveCoordinator 的宿主压缩、分派状态机、plan 四选一与辅助调度竞态。"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import io
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from agno.compaction.types import CompactionRecord, CompactionResult, CompactionStatus
from agno.models.message import Message

from aaa.boundary.policy import APPROVAL_ON_REQUEST, DEFAULT_MODE
from aaa.cli.app import _parse_cli_model_arg
from aaa.cli.controller import Controller
from aaa.cli.plan import PlanProposal
from aaa.cli.prediction import PredictionStore
from aaa.cli.session_coordinator import InteractiveCoordinator, SessionUI
from aaa.config import loader as config_loader
from aaa.config.settings import Settings
from aaa.model.catalog import ModelRef, Resolved, from_config


class FakeUI:
    """内存 UI 替身：记录协调器的全部界面回调，零 prompt_toolkit 依赖。"""

    def __init__(self) -> None:
        self.invalidated = 0
        self.prefilled: list[str] = []
        self.cleared_screens = 0
        self.cleared_tool_details = 0
        self.cleared_suggestions = 0
        self.applied_predictions: list[tuple[str, str | None]] = []
        self.draft_text = ""
        self.recaps: list[str] = []
        self.completer_syncs = 0
        self.reports: list[str] = []
        self.fork_choice = None
        self.forced_exits = 0
        self.restarts: list[str | None] = []
        self.theme_applies = 0

    def invalidate(self) -> None:
        self.invalidated += 1

    def prefill_text(self, text: str) -> None:
        self.prefilled.append(text)

    def clear_screen(self) -> None:
        self.cleared_screens += 1

    def clear_tool_details(self) -> None:
        self.cleared_tool_details += 1

    def clear_suggestion(self) -> None:
        self.cleared_suggestions += 1

    def apply_prediction(self, store: PredictionStore, session_id: str) -> None:
        self.applied_predictions.append((session_id, store.current(session_id=session_id)))

    def has_draft(self) -> bool:
        return bool(self.draft_text.strip())

    def write_recap(self, text: str) -> None:
        self.recaps.append(text)

    def sync_completer(self) -> None:
        self.completer_syncs += 1

    def run_report(self, text: str) -> bool:
        self.reports.append(text)
        return True

    def choose_fork_turn(self, turns):
        return self.fork_choice

    def force_exit(self) -> None:
        self.forced_exits += 1

    def request_restart(self, resume_id: str | None) -> None:
        self.restarts.append(resume_id)

    def apply_theme(self) -> None:
        self.theme_applies += 1


class FakeCatalog:
    def __init__(
        self,
        *,
        main_url: str = "https://api.example.com/v1",
        tiny_url: str = "https://tiny.example.com/v1",
    ) -> None:
        self.main_channel = SimpleNamespace(
            id="alpha",
            name="Alpha",
            base_url=main_url,
            api_for=lambda _model: "openai",
        )
        self.tiny_channel = SimpleNamespace(
            id="tiny",
            name="Tiny",
            base_url=tiny_url,
            api_for=lambda _model: "openai",
        )
        self.main_model = SimpleNamespace(id="chat-a")
        self.tiny_model = SimpleNamespace(id="tiny-a")

    def cost(self, provider, model_id):
        return None

    def vision(self, provider, model_id):
        return False

    def max_images(self, provider, model_id):
        return 4

    def require(self, provider, model_id):
        if provider == "tiny":
            return self.tiny_channel, self.tiny_model
        return self.main_channel, self.main_model


class FakeAgent:
    def __init__(self, compact_fn=None) -> None:
        self.compact_calls: list[str] = []
        self._compact_fn = compact_fn
        self.session_todos: list = []
        self.db = SimpleNamespace(db_file="", get_runs=lambda **kwargs: [])

    def compact(self, session_id: str):
        self.compact_calls.append(session_id)
        if self._compact_fn is not None:
            return self._compact_fn(session_id)
        return CompactionResult(
            status=CompactionStatus.COMPACTED,
            message="ok",
            record=CompactionRecord(
                messages_compacted=6,
                summary="compressed",
                tokens_before=115_000,
                tokens_after=18_000,
            ),
        )

    def get_session_state(self, session_id: str):
        return {"todos": list(self.session_todos)}

    def cancel_run(self, **kwargs) -> None:
        return None


class FakeState:
    def __init__(
        self,
        *,
        settings: Settings | None = None,
        agent: FakeAgent | None = None,
        catalog: FakeCatalog | None = None,
        window: int = 128_000,
        small_model_active: bool = False,
    ) -> None:
        self.settings = settings or Settings()
        self.runnable = agent or FakeAgent()
        self.catalog = catalog or FakeCatalog()
        self.session_id = "s1"
        self.provider = "alpha"
        self.model_id = "chat-a"
        self._window = window
        self.context_tokens: int | None = None
        self.interactive = True
        self.work_mode = "default"
        self.work_modes = [
            SimpleNamespace(id="default", enabled=True, runtime=False),
            SimpleNamespace(id="plan", enabled=True, runtime=False),
            SimpleNamespace(id="ask", enabled=True, runtime=False),
        ]
        self.plugin_commands: dict = {}
        self.plugin_skills = None
        self.approved: set = set()
        self.mode = DEFAULT_MODE
        self.approval = APPROVAL_ON_REQUEST
        self.memory = None
        self.goal = None
        self.goal_clarifying = False
        self.active_plan_proposal = None
        self.background_delegation = None
        self.delegation_owner = ("user", "s1")
        self.completer = object()
        self.shell_outputs: list = []
        self._small_model_active = small_model_active
        self._session_counter = 1
        self.selected_sessions: list[tuple[object, bool]] = []
        self.work_mode_history: list[str] = []

    def window(self) -> int:
        return self._window

    def selection(self):
        return self.catalog.require(self.provider, self.model_id)

    def resolved_tiny_target(self):
        return SimpleNamespace(primary=SimpleNamespace(provider="tiny", model_id="tiny-a"))

    def small_model_profile(self):
        return SimpleNamespace(active=self._small_model_active)

    def work_mode_spec(self, mode_id: str):
        return next((m for m in self.work_modes if m.id == mode_id), None)

    def set_work_mode(self, mode_id: str) -> None:
        if mode_id not in ("default", "goal") and self.work_mode_spec(mode_id) is None:
            raise ValueError(f"未知模式：{mode_id}")
        self.work_mode = mode_id
        self.work_mode_history.append(mode_id)

    def select_session(self, session, *, keep_work_mode: bool = False) -> None:
        self.selected_sessions.append((session, keep_work_mode))
        if session is None:
            self._session_counter += 1
            self.session_id = f"s{self._session_counter}"
            if not keep_work_mode:
                self.work_mode = "default"
        else:
            self.session_id = session.session_id
        self.delegation_owner = ("user", self.session_id)


class SessionCoordinatorArchitectureTests(unittest.TestCase):
    def test_session_coordinator_has_no_prompt_toolkit_import(self) -> None:
        from aaa.cli import session_coordinator as coordinator_mod

        source = Path(coordinator_mod.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.extend(alias.name for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.append(node.module)
        self.assertFalse(
            any(name == "prompt_toolkit" or name.startswith("prompt_toolkit.") for name in imported),
            f"session_coordinator.py must stay headless, found prompt_toolkit import: {imported}",
        )

    def test_fake_ui_satisfies_session_ui_protocol(self) -> None:
        self.assertIsInstance(FakeUI(), SessionUI)

    def test_parse_cli_model_arg_reuses_resolve_model_spec(self) -> None:
        raw = {
            "version": 2,
            "default": {"provider": "ollama", "model": "qwen3:32b"},
            "providers": {
                "ollama": {
                    "name": "Ollama",
                    "api": "openai-completions",
                    "base_url": "http://localhost:11434/v1",
                    "api_key": "local",
                    "models": [{"id": "qwen3:32b", "context_window": 40960}],
                }
            },
        }
        cfg = config_loader.normalize_config(raw, Settings())
        assert cfg is not None
        cat = from_config(cfg, Settings())

        res1, think1 = _parse_cli_model_arg(cat, "ollama/qwen3:32b")
        self.assertIsInstance(res1, Resolved)
        self.assertEqual(res1.ref, ModelRef("ollama", "qwen3:32b"))
        self.assertEqual(think1, "default")

        res2, think2 = _parse_cli_model_arg(cat, "ollama/qwen3:32b:HIGH")
        self.assertIsInstance(res2, Resolved)
        self.assertEqual(res2.ref, ModelRef("ollama", "qwen3:32b"))
        self.assertEqual(think2, "high")


class InteractiveCoordinatorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.settings = Settings()
        self.settings.set("prediction.enabled", False)
        self.settings.set("recap.enabled", False)
        self.agent = FakeAgent()
        self.catalog = FakeCatalog()
        self.state = FakeState(settings=self.settings, agent=self.agent, catalog=self.catalog)
        self.ui = FakeUI()
        self.coordinator = InteractiveCoordinator(
            state=self.state,
            settings=self.settings,
            ui=self.ui,
        )
        self.controller = self.coordinator.attach_controller(
            Controller(
                self.state,
                asyncio.get_running_loop(),
                self.coordinator.refresh_hud,
                self.coordinator.dispatch,
                self.ui.invalidate,
                usage=self.coordinator.child_usage,
            )
        )

    async def asyncTearDown(self) -> None:
        self.coordinator.cancel_auxiliary()
        self.controller.request_exit()
        if self.controller.busy:
            await asyncio.wait_for(self.controller.done.wait(), 2)

    def _patch_turn_io(self, *, run_calls: list | None = None, handle_cmd=None):
        """屏蔽真实账本/落盘/标题线程，只聚焦协调器状态机。"""
        calls = run_calls if run_calls is not None else []

        def fake_stream_run(agent, text, session_id, approved, **kwargs):
            calls.append((session_id, text, kwargs))
            return {"content": f"reply:{text}", "context_tokens": 1200}

        stack = contextlib.ExitStack()
        stack.enter_context(patch("aaa.cli.session_coordinator.stream_run", side_effect=fake_stream_run))
        stack.enter_context(patch("aaa.cli.session_coordinator.remember_session"))
        stack.enter_context(patch("aaa.cli.session_coordinator.ensure_session_name"))
        stack.enter_context(patch("aaa.cli.session_coordinator.record_result_usage"))
        stack.enter_context(patch("aaa.cli.session_coordinator.note_used"))
        stack.enter_context(patch("aaa.cli.session_coordinator.usage_ledger.sync"))
        stack.enter_context(
            patch(
                "aaa.cli.session_coordinator.usage_ledger.session_totals",
                return_value=SimpleNamespace(usage=(10, 5, 0, 0), cost=0.01),
            )
        )
        if handle_cmd is not None:
            stack.enter_context(patch("aaa.cli.session_coordinator.handle_command", side_effect=handle_cmd))
        else:
            stack.enter_context(patch("aaa.cli.session_coordinator.handle_command", return_value=False))
        return stack, calls

    # ---- 1. Preflight 自动压缩 ----

    async def test_preflight_compacts_before_turn_and_resumes_original_message(self) -> None:
        self.state.context_tokens = 115_000  # 128k 阈值约 108,800
        stack, run_calls = self._patch_turn_io()
        out = io.StringIO()
        with stack, contextlib.redirect_stdout(out):
            self.coordinator.dispatch("请继续实现")
            self.assertTrue(self.controller.compacting)
            self.assertEqual(run_calls, [])
            await asyncio.wait_for(self.controller.done.wait(), 2)
            # 压缩完成后 on_done_after 立即启动本轮，再等本轮结束
            if self.controller.busy:
                await asyncio.wait_for(self.controller.done.wait(), 2)

        self.assertEqual(self.agent.compact_calls, ["s1"])
        self.assertEqual(len(run_calls), 1)
        self.assertEqual(run_calls[0][1], "请继续实现")
        self.assertIn("已压缩上下文", out.getvalue())

    async def test_preflight_deduplicates_same_token_count_when_not_compacted(self) -> None:
        self.agent._compact_fn = lambda sid: CompactionResult(
            status=CompactionStatus.NOT_WORTH_IT, message="skip"
        )
        self.state.context_tokens = 115_000
        stack, run_calls = self._patch_turn_io()
        out = io.StringIO()
        with stack, contextlib.redirect_stdout(out):
            self.coordinator.dispatch("第一句")
            await asyncio.wait_for(self.controller.done.wait(), 2)
            if self.controller.busy:
                await asyncio.wait_for(self.controller.done.wait(), 2)
            # 恢复相同的未变化 context_tokens，验证同一 (session, tokens, window) 不再重复预检
            self.state.context_tokens = 115_000
            self.assertFalse(self.coordinator.maybe_start_preflight(lambda: None))

        self.assertEqual(self.agent.compact_calls, ["s1"])
        self.assertEqual([item[1] for item in run_calls], ["第一句"])

    async def test_preflight_skipped_when_auto_compact_disabled_or_bypassed(self) -> None:
        self.state.context_tokens = 115_000
        self.settings.set("context.auto_compact", False)
        stack, run_calls = self._patch_turn_io()
        with stack, contextlib.redirect_stdout(io.StringIO()):
            self.coordinator.dispatch("关闭自动压缩")
            self.assertFalse(self.controller.compacting)
            await asyncio.wait_for(self.controller.done.wait(), 2)
        self.assertEqual(self.agent.compact_calls, [])
        self.assertEqual([item[1] for item in run_calls], ["关闭自动压缩"])

        # 重新开启自动压缩，但显式 bypass_preflight=True 也不触发
        self.settings.set("context.auto_compact", True)
        self.state.context_tokens = 116_000
        stack2, run_calls2 = self._patch_turn_io()
        with stack2, contextlib.redirect_stdout(io.StringIO()):
            self.coordinator.dispatch("跳过预检", bypass_preflight=True)
            self.assertFalse(self.controller.compacting)
            await asyncio.wait_for(self.controller.done.wait(), 2)
        self.assertEqual(self.agent.compact_calls, [])
        self.assertEqual([item[1] for item in run_calls2], ["跳过预检"])

    # ---- 2. 切模型 / 切会话触发 handoff ----

    async def test_model_switch_triggers_handoff_compaction(self) -> None:
        self.state.context_tokens = 30_000  # 原 128k 窗口未超阈值

        def fake_handle(state, text):
            if text.startswith("/model "):
                state.provider = "beta"
                state.model_id = "small-32k"
                state._window = 32_000  # 32k 窗口阈值 15,616，30_000 超过阈值
                return True
            return False

        stack, _ = self._patch_turn_io(handle_cmd=fake_handle)
        with stack, contextlib.redirect_stdout(io.StringIO()):
            self.coordinator.dispatch("/model beta/small-32k")
            self.assertTrue(self.controller.compacting)
            await asyncio.wait_for(self.controller.done.wait(), 2)

        self.assertEqual(self.agent.compact_calls, ["s1"])
        self.assertIsNone(self.state.context_tokens)

    async def test_session_switch_triggers_handoff_compaction_and_resets_ui(self) -> None:
        def fake_handle(state, text):
            if text == "/session use s2":
                state.select_session(SimpleNamespace(session_id="s2"))
                return True
            return False

        stack, _ = self._patch_turn_io(handle_cmd=fake_handle)
        with (
            stack,
            patch(
                "aaa.cli.session_coordinator.usage_ledger.latest_session_request",
                return_value=(120_000, "chat-a"),
            ),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            self.coordinator.handle_submission("/session use s2")
            self.assertTrue(self.controller.compacting)
            await asyncio.wait_for(self.controller.done.wait(), 2)

        self.assertEqual(self.state.session_id, "s2")
        self.assertEqual(self.ui.cleared_tool_details, 1)
        self.assertEqual(self.ui.theme_applies, 1)
        self.assertEqual(self.agent.compact_calls, ["s2"])

    # ---- 3. 压缩中与运行中分派状态机 ----

    async def test_compacting_queues_normal_message_and_rejects_slash_commands(self) -> None:
        release = threading.Event()
        self.agent._compact_fn = lambda sid: (
            release.wait(2),
            CompactionResult(status=CompactionStatus.COMPACTED, message="ok"),
        )[1]
        stack, run_calls = self._patch_turn_io()
        out = io.StringIO()
        with stack, contextlib.redirect_stdout(out):
            self.assertTrue(self.coordinator.start_host_compaction())
            self.assertTrue(self.controller.compacting)

            self.coordinator.dispatch("/new")
            self.coordinator.dispatch("> ls")
            self.coordinator.dispatch("压缩后发送")

            self.assertEqual([str(item[0]) for item in self.controller.queue], ["压缩后发送"])
            self.assertIsNone(self.controller.after_stop)

            release.set()
            await asyncio.wait_for(self.controller.done.wait(), 2)
            if self.controller.busy:
                await asyncio.wait_for(self.controller.done.wait(), 2)

        text_out = out.getvalue()
        self.assertIn("运行中不能执行 /new", text_out)
        self.assertIn("运行中不能执行透传", text_out)
        self.assertEqual([item[1] for item in run_calls], ["压缩后发送"])

    async def test_running_rejects_passthrough_and_triggers_gentle_interrupt_on_message(self) -> None:
        started = threading.Event()
        release = threading.Event()
        seen_runs: list[str] = []

        def fake_stream_run(agent, text, session_id, approved, **kwargs):
            seen_runs.append(text)
            if text == "长任务":
                started.set()
                release.wait(2)
                return {"cancelled": True}
            return {"content": "ok"}

        stack, _ = self._patch_turn_io()
        out = io.StringIO()
        with (
            stack,
            patch("aaa.cli.session_coordinator.stream_run", side_effect=fake_stream_run),
            contextlib.redirect_stdout(out),
        ):
            self.coordinator.dispatch("长任务")
            await asyncio.to_thread(started.wait, 2)
            self.assertTrue(self.controller.busy)

            # 运行中透传、模式切换被拒；只读报告放行
            self.coordinator.dispatch("> pwd")
            self.coordinator.dispatch("/plan")
            self.coordinator.dispatch("/help")
            self.assertEqual(self.ui.reports, ["/help"])

            # 运行中普通消息触发温和插话（stop_and_send）
            self.coordinator.dispatch("改做 B 方案")
            self.assertIsNotNone(self.controller.after_stop)
            self.assertTrue(self.controller.handle["cancel_requested"])
            self.assertTrue(self.controller.handle["cancel_gentle"])

            release.set()
            await asyncio.wait_for(self.controller.done.wait(), 2)
            if self.controller.busy:
                await asyncio.wait_for(self.controller.done.wait(), 2)

        text_out = out.getvalue()
        self.assertIn("运行中不能执行透传", text_out)
        self.assertIn("运行中不能切换工作模式", text_out)
        self.assertEqual(seen_runs[0], "长任务")
        self.assertEqual(len(seen_runs), 2)
        self.assertIn("改做 B 方案", seen_runs[1])
        self.assertIn("打断前的请求", seen_runs[1])

    # ---- 4. plan_choice 4 个分支 ----

    async def test_plan_choice_all_four_branches(self) -> None:
        proposal = PlanProposal(title="重构方案", content="# 重构方案\n1. 抽模块\n2. 补测试")

        # 分支 0：当前会话执行
        self.state.work_mode = "plan"
        self.controller.plan_proposal = proposal
        self.state.active_plan_proposal = proposal
        stack, run_calls = self._patch_turn_io()
        with stack, contextlib.redirect_stdout(io.StringIO()):
            self.coordinator.plan_choice(0)
            await asyncio.wait_for(self.controller.done.wait(), 2)
        self.assertIsNone(self.controller.plan_proposal)
        self.assertEqual(self.state.work_mode, "default")
        self.assertEqual(self.state.session_id, "s1")
        self.assertEqual([item[1] for item in run_calls], ["请按上述计划开始实施。"])

        # 分支 1：切新会话并仅携带计划正文执行
        self.state.work_mode = "plan"
        self.controller.plan_proposal = proposal
        self.state.active_plan_proposal = proposal
        stack, run_calls = self._patch_turn_io()
        with stack, contextlib.redirect_stdout(io.StringIO()):
            self.coordinator.plan_choice(1)
            await asyncio.wait_for(self.controller.done.wait(), 2)
        self.assertIsNone(self.controller.plan_proposal)
        self.assertEqual(self.state.work_mode, "default")
        self.assertEqual(self.state.session_id, "s2")
        self.assertEqual(self.ui.cleared_screens, 1)
        self.assertEqual([item[1] for item in run_calls], [proposal.content])

        # 分支 2：留在 plan 模式并恢复 FIFO 队列派发
        self.state.work_mode = "plan"
        self.controller.plan_proposal = proposal
        self.state.active_plan_proposal = proposal
        self.controller.queue.append(("补充第 3 步", self.state.session_id))
        self.controller.queue_paused = True
        stack, run_calls = self._patch_turn_io()
        with stack, contextlib.redirect_stdout(io.StringIO()):
            self.coordinator.plan_choice(2)
            await asyncio.wait_for(self.controller.done.wait(), 2)
        self.assertIsNone(self.controller.plan_proposal)
        self.assertEqual(self.state.work_mode, "plan")
        self.assertFalse(self.controller.queue_paused)
        self.assertEqual([item[1] for item in run_calls], ["补充第 3 步"])

        # 分支 3：退出 plan 不执行，保留排队消息
        self.state.work_mode = "plan"
        self.controller.plan_proposal = proposal
        self.state.active_plan_proposal = proposal
        self.controller.queue.append(("留待取回", self.state.session_id))
        self.controller.queue_paused = True
        stack, run_calls = self._patch_turn_io()
        with stack, contextlib.redirect_stdout(io.StringIO()):
            self.coordinator.plan_choice(3)
        self.assertIsNone(self.controller.plan_proposal)
        self.assertEqual(self.state.work_mode, "default")
        self.assertEqual(run_calls, [])
        self.assertEqual(list(self.controller.queue), [("留待取回", self.state.session_id)])

    # ---- 5. on_turn_done 与 cancel_auxiliary 的 generation 竞态保护 ----

    async def test_prediction_generation_race_drops_stale_result_after_cancel_auxiliary(self) -> None:
        self.settings.set("prediction.enabled", True)
        entered = threading.Event()
        release = threading.Event()

        def slow_bare_response(*args, **kwargs):
            entered.set()
            release.wait(2)
            return SimpleNamespace(content="过时的预测建议")

        with (
            patch(
                "aaa.cli.session_coordinator.recent_messages",
                return_value=[Message(role="user", content="hi")],
            ),
            patch("aaa.cli.session_coordinator.bare_response", side_effect=slow_bare_response),
            patch("aaa.cli.session_coordinator.usage_ledger.sync"),
            patch(
                "aaa.cli.session_coordinator.usage_ledger.session_totals",
                return_value=SimpleNamespace(usage=(0, 0, 0, 0), cost=None),
            ),
        ):
            self.coordinator.on_turn_done({}, user_turn=True, healthy=True)
            await asyncio.to_thread(entered.wait, 2)
            # 新输入到来：cancel_auxiliary 递增 generation 并清空旧预测
            self.coordinator.cancel_auxiliary()
            release.set()
            await asyncio.sleep(0.05)

        self.assertIsNone(self.coordinator.prediction_store.current(session_id="s1"))
        self.assertEqual(self.ui.applied_predictions, [])
        self.assertGreaterEqual(self.ui.cleared_suggestions, 1)

    async def test_recap_generation_race_drops_stale_recap_after_cancel_auxiliary(self) -> None:
        self.settings.set("recap.enabled", True)
        entered = threading.Event()
        release = threading.Event()

        def slow_bare_response(*args, **kwargs):
            entered.set()
            release.wait(2)
            return SimpleNamespace(content="旧轮次的进度回顾")

        with (
            patch(
                "aaa.cli.session_coordinator.recent_messages",
                return_value=[Message(role="user", content="hi")],
            ),
            patch("aaa.cli.session_coordinator.bare_response", side_effect=slow_bare_response),
            patch("aaa.cli.session_coordinator.usage_ledger.sync"),
            patch(
                "aaa.cli.session_coordinator.usage_ledger.session_totals",
                return_value=SimpleNamespace(usage=(0, 0, 0, 0), cost=None),
            ),
        ):
            generation = self.coordinator.recap_generation
            self.coordinator.run_recap("s1", generation)
            await asyncio.to_thread(entered.wait, 2)
            # 在回顾返回前用户开始新操作 -> cancel_auxiliary 递增 recap_generation
            self.coordinator.cancel_auxiliary()
            release.set()
            await asyncio.sleep(0.05)

        self.assertEqual(self.ui.recaps, [])

    async def test_fresh_prediction_and_recap_apply_when_generation_matches(self) -> None:
        self.settings.set("prediction.enabled", True)
        self.settings.set("recap.enabled", True)
        pred_done = threading.Event()
        recap_done = threading.Event()

        def fake_bare_response(*args, purpose="", **kwargs):
            if purpose == "prediction":
                pred_done.set()
                return SimpleNamespace(content="运行全部回归测试")
            recap_done.set()
            return SimpleNamespace(content="已完成协调器抽取，下一步可运行测试。")

        with (
            patch(
                "aaa.cli.session_coordinator.recent_messages",
                return_value=[Message(role="user", content="hi")],
            ),
            patch("aaa.cli.session_coordinator.bare_response", side_effect=fake_bare_response),
            patch("aaa.cli.session_coordinator.usage_ledger.sync"),
            patch(
                "aaa.cli.session_coordinator.usage_ledger.session_totals",
                return_value=SimpleNamespace(usage=(0, 0, 0, 0), cost=None),
            ),
        ):
            self.coordinator.request_prediction()
            self.coordinator.run_recap("s1", self.coordinator.recap_generation)
            await asyncio.to_thread(pred_done.wait, 2)
            await asyncio.to_thread(recap_done.wait, 2)
            await asyncio.sleep(0.05)

        self.assertEqual(self.coordinator.prediction_store.current(session_id="s1"), "运行全部回归测试")
        self.assertEqual(self.ui.applied_predictions[-1], ("s1", "运行全部回归测试"))
        self.assertEqual(self.ui.recaps, ["已完成协调器抽取，下一步可运行测试。"])

    async def test_prediction_skipped_when_small_model_shares_local_slot(self) -> None:
        self.settings.set("prediction.enabled", True)
        self.state._small_model_active = True
        self.catalog.main_channel.base_url = "http://127.0.0.1:11434/v1"
        self.catalog.tiny_channel.base_url = "http://127.0.0.1:11434/v1"
        bare_calls = []

        with (
            patch(
                "aaa.cli.session_coordinator.recent_messages",
                return_value=[Message(role="user", content="hi")],
            ),
            patch(
                "aaa.cli.session_coordinator.bare_response",
                side_effect=lambda *a, **kw: bare_calls.append((a, kw)),
            ),
            patch("aaa.cli.session_coordinator.usage_ledger.sync"),
            patch(
                "aaa.cli.session_coordinator.usage_ledger.session_totals",
                return_value=SimpleNamespace(usage=(0, 0, 0, 0), cost=None),
            ),
        ):
            self.coordinator.request_prediction()
            await asyncio.sleep(0.05)

        self.assertEqual(bare_calls, [])
        self.assertIsNone(self.coordinator.prediction_store.current(session_id="s1"))

    async def test_on_turn_done_skips_idle_aux_when_unhealthy_or_non_user_turn(self) -> None:
        self.settings.set("prediction.enabled", True)
        self.settings.set("recap.enabled", True)
        with (
            patch.object(self.coordinator, "request_prediction") as req_pred,
            patch.object(self.coordinator, "schedule_recap") as sched_recap,
            patch.object(self.coordinator, "refresh_usage_if_idle") as refresh_usage,
        ):
            self.coordinator.on_turn_done({}, user_turn=True, healthy=False)
            self.coordinator.on_turn_done({}, user_turn=False, healthy=True)
            req_pred.assert_not_called()
            sched_recap.assert_not_called()
            self.assertEqual(refresh_usage.call_count, 2)

            self.coordinator.on_turn_done({}, user_turn=True, healthy=True)
            req_pred.assert_called_once()
            sched_recap.assert_called_once()

    async def test_idle_mode_command_and_restart_and_exit_dispatch(self) -> None:
        stack, run_calls = self._patch_turn_io()
        with (
            stack,
            patch(
                "aaa.cli.session_coordinator.find_session",
                return_value=SimpleNamespace(session_id="s1"),
            ),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            # /plan toggle
            self.coordinator.dispatch("/plan")
            self.assertEqual(self.state.work_mode, "plan")
            self.assertEqual(self.ui.completer_syncs, 1)

            # /default toggle
            self.coordinator.dispatch("/default")
            self.assertEqual(self.state.work_mode, "default")

            # /plan + 正文直发
            self.coordinator.dispatch("/plan 梳理边界")
            await asyncio.wait_for(self.controller.done.wait(), 2)
            self.assertEqual(self.state.work_mode, "plan")
            self.assertEqual([item[1] for item in run_calls], ["梳理边界"])

            # /exit! 强制退出
            self.coordinator.dispatch("/exit!")
            self.assertEqual(self.ui.forced_exits, 1)

            # /restart 记录 resume_id 并请求退出
            self.coordinator.dispatch("/restart")
            self.assertEqual(self.ui.restarts, ["s1"])
            self.assertTrue(self.controller.shutdown)


if __name__ == "__main__":
    unittest.main()
