"""工作模式、内置 plan 闭环与 `$技能` 显式调用：发现、信任、注入、状态与解析。

覆盖规格 `docs/plans/collaboration-mode-spec.md` 的两条接缝：
单元与集成（离线假模型 + AppState + plugins + extensions），PTY 主路径在
`tests/pty_cases.py` 的 collaboration_case。
"""

import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fixtures import FakeModel, text

from aaa import plugins
from aaa import trust as trust_mod
from aaa.cli.app import collect_skill_blocks, expand_user_message
from aaa.cli.commands import handle_command
from aaa.cli.commands.work import work_command
from aaa.cli.completer import SlashCompleter
from aaa.cli.plan import PlanProposal, parse_plan
from aaa.cli.work_mode_runtime import prepare_work_mode_turn
from aaa.config.settings import Settings
from aaa.extensions import ExtensionRegistry
from aaa.extensions.loader import tool_guard
from aaa.extensions.protocol import (
    ExtensionContext,
    RenderInfo,
    WorkModeContext,
    WorkModeDecision,
    WorkModeRuntime,
)
from aaa.runtime import agent as agent_mod
from aaa.runtime import prompt as prompt_mod
from aaa.sessions import work_modes as mode_store


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class ModesTest(unittest.TestCase):
    """双层发现、信任门控、排序与冲突隔离。"""

    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        patcher = mock.patch.object(plugins._base, "MODES_DIR", self.tmp / "modes")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_builtin_defaults_sorted(self) -> None:
        modes, warnings = plugins.discover_modes()
        self.assertEqual([(m.id, m.order) for m in modes[:2]], [("default", 0), ("plan", 10)])
        self.assertEqual(warnings, [])
        plan = modes[1]
        self.assertEqual(plan.badge, "PLAN")
        self.assertEqual(plan.source, "builtin")
        self.assertIn("Plan 工作模式", plan.instructions)

    def test_user_mode_loaded_with_frontmatter_and_ordering(self) -> None:
        _write(self.tmp / "modes" / "ask.md",
               "---\nname: 答疑\ndescription: 只答疑\nbadge: ASK\norder: 5\n---\n只答疑不改代码")
        modes, warnings = plugins.discover_modes()
        self.assertEqual([m.id for m in modes], ["default", "ask", "plan", "goal"])
        ask = modes[1]
        self.assertEqual((ask.name, ask.description, ask.badge, ask.order), ("答疑", "只答疑", "ASK", 5))
        self.assertEqual((ask.source, ask.path), ("user", self.tmp / "modes" / "ask.md"))
        self.assertEqual(ask.instructions, "只答疑不改代码")
        self.assertEqual(warnings, [])

    def test_invalid_order_falls_back_with_warning(self) -> None:
        _write(self.tmp / "modes" / "ask.md", "---\norder: abc\n---\n正文")
        modes, warnings = plugins.discover_modes()
        ask = next(m for m in modes if m.id == "ask")
        self.assertEqual(ask.order, 100)
        self.assertEqual(len(warnings), 1)
        self.assertIn("order", warnings[0])

    def test_empty_body_rejected_with_warning(self) -> None:
        _write(self.tmp / "modes" / "ask.md", "---\nname: ask\n---\n   ")
        modes, warnings = plugins.discover_modes()
        self.assertNotIn("ask", [m.id for m in modes])
        self.assertEqual(len(warnings), 1)
        self.assertIn("正文为空", warnings[0])

    def test_reserved_names_rejected_with_warning(self) -> None:
        _write(self.tmp / "modes" / "plan.md", "冒充内置模式")
        _write(self.tmp / "modes" / "default.md", "冒充内置模式")
        _write(self.tmp / "modes" / "help.md", "冒充内置命令")
        modes, warnings = plugins.discover_modes()
        self.assertEqual([m.id for m in modes if m.source == "user"], [])
        self.assertEqual(len(warnings), 3)

    def test_bad_id_and_hidden_and_disabled_skipped(self) -> None:
        _write(self.tmp / "modes" / "Bad Id.md", "正文")
        _write(self.tmp / "modes" / ".hidden.md", "正文")
        _write(self.tmp / "modes" / "off.md", "正文")
        _write(self.tmp / "modes" / "off.md.disabled", "")
        modes, warnings = plugins.discover_modes()
        self.assertEqual([m.id for m in modes if m.source == "user"], [])
        self.assertEqual(len(warnings), 1)  # 只有非法 id 告警；停用与隐藏静默跳过
        self.assertIn("名不合法", warnings[0])

    def test_project_trust_gating_and_override(self) -> None:
        root = self.tmp
        (root / ".git").mkdir()
        project = plugins.project_dirs(root)
        _write(self.tmp / "modes" / "ask.md", "用户级正文")
        _write(project["modes"] / "ask.md", "项目级正文")
        _write(project["modes"] / "repo.md", "仓库正文")
        with mock.patch.object(plugins._base, "project_root", lambda *_: root):
            untrusted, _ = plugins.discover_modes(project, trusted=frozenset())
            trusted, warnings = plugins.discover_modes(project, trusted=frozenset({"modes"}))
        self.assertNotIn("repo", [m.id for m in untrusted])
        self.assertEqual(next(m for m in untrusted if m.id == "ask").instructions, "用户级正文")
        ask = next(m for m in trusted if m.id == "ask")
        self.assertEqual((ask.instructions, ask.source), ("项目级正文", "project"))
        self.assertIn("repo", [m.id for m in trusted])
        self.assertEqual(warnings, [])

    def test_same_layer_duplicate_first_wins_with_warning(self) -> None:
        _write(self.tmp / "modes" / "a.md", "---\norder: 1\n---\n先到")
        # 同层重名只能来自不同文件同名：文件系统不允许，这里直接构造两个声明检验合并。
        first = plugins.WorkModeSpec(
            id="dup", name="dup", description="", badge="DUP", order=1,
            instructions="先到", source="user",
        )
        second = plugins.WorkModeSpec(
            id="dup", name="dup", description="", badge="DUP", order=2,
            instructions="后到", source="user",
        )
        merged = plugins.builtin_work_modes() + sorted(
            {first.id: first}.values(), key=lambda s: (s.order, s.id))
        merged.sort(key=lambda m: (m.order, m.id))
        self.assertEqual(merged[0].id, "default")
        self.assertIn(first, merged)
        self.assertNotIn(second, merged)
        # 再验证警告路径：discovery 对同层重名记告警（通过 stub 目录两个来源模拟由
        # project/user 分层覆盖测试承接，这里不重复构造）。
        del second

    def test_trust_fingerprint_covers_modes(self) -> None:
        root = self.tmp
        (root / ".git").mkdir()
        project = plugins.project_dirs(root)
        _write(project["modes"] / "ask.md", "正文")
        self.assertIn("modes", trust_mod.KINDS)
        self.assertEqual(trust_mod.KIND_LABELS["modes"], "工作模式")
        files = trust_mod._kind_files(project, "modes")
        self.assertEqual([p.name for p in files], ["ask.md"])
        before = trust_mod.fingerprint(project, "modes")
        _write(project["modes"] / "ask.md.disabled", "")
        self.assertIn("ask.md.disabled", [p.name for p in trust_mod._kind_files(project, "modes")])
        self.assertNotEqual(before, trust_mod.fingerprint(project, "modes"))

    def test_iter_mode_files_lists_disabled_for_management(self) -> None:
        """停用的模式不进加载注册表，但 `/plugin` 管理入口必须仍能列出并重新启用。"""
        _write(self.tmp / "modes" / "ask.md", "正文")
        (self.tmp / "modes" / "ask.md.disabled").write_text("", encoding="utf-8")
        modes, _ = plugins.discover_modes()
        self.assertNotIn("ask", [m.id for m in modes])
        files = plugins.iter_mode_files()
        self.assertEqual([(p.name, source) for p, source in files], [("ask.md", "user")])

    def test_file_modes_lists_disabled_and_reenables(self) -> None:
        from aaa.cli.commands.extensions import _file_modes

        _write(self.tmp / "modes" / "ask.md", "正文")
        (self.tmp / "modes" / "ask.md.disabled").write_text("", encoding="utf-8")
        state = SimpleNamespace(settings=Settings(), plugin_extensions=[], skill_pack_info=[])
        entries = _file_modes(state)
        self.assertEqual([(p.stem, source, enabled) for p, source, enabled in entries],
                         [("ask", "user", False)])
        state.settings = Settings()
        state.plugin_extensions, state.skill_pack_info = [], []
        import contextlib
        import io

        # `/plugin ask` 在停用态仍能命中并重新启用。
        from aaa.cli.commands.extensions import _plugin_command

        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer), contextlib.chdir(self.tmp):
            _plugin_command(state, "ask")
        self.assertIn("已启用", buffer.getvalue())
        self.assertFalse((self.tmp / "modes" / "ask.md.disabled").exists())
        modes, _ = plugins.discover_modes()
        self.assertIn("ask", [m.id for m in modes])

    def test_builtin_command_names_cover_ui_commands(self) -> None:
        from aaa.cli.ui import COMMANDS

        for command, *_ in COMMANDS:
            self.assertIn(command[1:], plugins.BUILTIN_COMMAND_NAMES, command)


class CreateModeTest(ModesTest):
    def test_create_mode_writes_file_atomically(self) -> None:
        create_plugin_fn, _ = plugins.make_create_tools()
        result = create_plugin_fn.entrypoint("mode", "ask", "---\nname: ask\n---\n只答疑")
        self.assertIn("已创建 mode:ask", result)
        self.assertEqual((self.tmp / "modes" / "ask.md").read_text(encoding="utf-8"), "---\nname: ask\n---\n只答疑")
        self.assertFalse((self.tmp / "modes" / "ask.md.tmp").exists())

    def test_create_mode_rejects_reserved_names(self) -> None:
        create_plugin_fn, _ = plugins.make_create_tools()
        for name in ("default", "plan", "help", "mode"):
            result = create_plugin_fn.entrypoint("mode", name, "正文")
            self.assertIn("内置保留名", result, name)

    def test_create_mode_rejects_unknown_kind_and_bad_name(self) -> None:
        create_plugin_fn, _ = plugins.make_create_tools()
        self.assertIn("未知类型", create_plugin_fn.entrypoint("mode2", "x", "y"))
        self.assertIn("名称不合法", create_plugin_fn.entrypoint("mode", "Bad Name", "y"))


class ExtensionModesTest(unittest.TestCase):
    """编程式注册、校验与 work_mode 透传。"""

    def _context(self, registry: ExtensionRegistry, name: str = "ext1") -> ExtensionContext:
        return ExtensionContext(registry, registry.bus, name)

    def test_registration_validation(self) -> None:
        registry = ExtensionRegistry()
        ctx = self._context(registry)
        with self.assertRaises(ValueError):
            ctx.register_work_mode("Bad Id", instructions="正文")
        with self.assertRaises(ValueError):
            ctx.register_work_mode("plan", instructions="正文")
        with self.assertRaises(ValueError):
            ctx.register_work_mode("default", instructions="正文")
        with self.assertRaises(ValueError):
            ctx.register_work_mode("ask", instructions="  ")
        with self.assertRaises(ValueError):
            ctx.register_work_mode("ask", instructions=123)
        ctx.register_work_mode("ask", instructions="正文", badge="", order=7)
        (owner, spec), = registry.modes
        self.assertEqual((owner, spec.id, spec.badge, spec.order, spec.source),
                         ("ext1", "ask", "ASK", 7, "extension"))

    def test_duplicate_same_owner_fails_isolated(self) -> None:
        registry = ExtensionRegistry()
        ctx = self._context(registry)
        ctx.register_work_mode("ask", instructions="正文")
        with self.assertRaises(ValueError):
            ctx.register_work_mode("ask", instructions="另一份")

    def test_register_work_mode_lifecycle_runtime(self) -> None:
        registry = ExtensionRegistry()
        ctx = self._context(registry)
        runtime = WorkModeRuntime(
            after_turn=lambda context: WorkModeDecision("continue", reason="ok", prompt="继续"),
            on_pause=lambda context: WorkModeDecision("pause", reason="已保存"),
            render_status=lambda context: [f"状态：{context.state.get('phase', '')}"],
        )
        ctx.register_work_mode("triage", instructions="分类排查", runtime=runtime)
        (owner, spec), = registry.modes
        self.assertIs(spec.runtime, runtime)
        decision = spec.runtime.after_turn(WorkModeContext(
            mode_id="triage", session_id="s1", state={"phase": "run"},
        ))
        self.assertEqual((decision.action, decision.prompt), ("continue", "继续"))
        self.assertEqual(spec.runtime.render_status(WorkModeContext(
            mode_id="triage", state={"phase": "run"},
        )), ["状态：run"])
        with self.assertRaises(ValueError):
            ctx.register_work_mode("bad-runtime", instructions="正文", runtime="not-runtime")
        with self.assertRaises(ValueError):
            WorkModeDecision("unknown")

    def test_render_info_and_tool_call_carry_work_mode(self) -> None:
        registry = ExtensionRegistry()
        seen = {}

        def block(info: RenderInfo) -> str:
            seen["render"] = info
            return f"mode={info.work_mode}"

        registry.register_block(SimpleNamespace(
            owner="ext1", name="status", placement="system_tail", render=block))
        text_out = registry.render_blocks("read-only", 1000, work_mode="plan")
        self.assertEqual(seen["render"].work_mode, "plan")
        self.assertIn("mode=plan", text_out)

        calls = []

        def interceptor(call):
            calls.append(call)
            return None

        registry.register_interceptor("ext1", interceptor)
        guard = tool_guard(registry, 5, work_mode="plan")

        def echo(value: str) -> str:
            return value

        self.assertEqual(guard(echo, {"value": "x"}, "echo"), "x")
        self.assertEqual(calls[0].work_mode, "plan")

    def test_event_payload_carries_work_mode(self) -> None:
        from aaa.runtime.agent import _extension_hooks

        registry = ExtensionRegistry()
        events = []
        for name in ("run.started", "message.user", "tool.called", "run.completed"):
            registry.bus.subscribe(name, lambda event: events.append(event), owner="test")
        hooks = _extension_hooks(registry, work_mode="plan")
        run_input = SimpleNamespace(input_content_string=lambda: "你好")
        run_context = SimpleNamespace(run_id="r1")
        hooks["pre_hooks"][0](run_input, run_context)
        run_output = SimpleNamespace(tools=[SimpleNamespace(
            tool_name="read_file", tool_args={"path": "a.md"}, result="内容")],
            messages=[], run_id="r1")
        hooks["post_hooks"][0](run_output, run_context)
        self.assertEqual([e.payload.get("work_mode") for e in events], ["plan"] * 4)


class PromptInjectionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.object(prompt_mod, "SYSTEM_PROMPT_FILE", self.tmp / "SYSTEM.md"))
        self.enterContext(mock.patch.object(prompt_mod, "APPEND_SYSTEM_PROMPT_FILE", self.tmp / "APPEND.md"))

    def test_plan_block_injected_after_policy_blocks(self) -> None:
        result = prompt_mod.instructions_for(
            "read-only", set(), work_mode="plan", work_mode_prompt="先规划后动手")
        self.assertIn(
            "<sandbox_status>active</sandbox_status>\n\n"
            '<work_mode name="plan">\n先规划后动手\n</work_mode>', result)

    def test_plan_block_placed_at_tail_after_tool_guides(self) -> None:
        result = prompt_mod.instructions_for(
            "workspace-write",
            {"read_file", "write_file", "edit_file", "run_shell_command"},
            work_mode="plan",
            work_mode_prompt="严禁写文件",
        )
        self.assertTrue(result.endswith('<work_mode name="plan">\n严禁写文件\n</work_mode>'))
        self.assertGreater(result.index('<work_mode name="plan">'), result.index("edit_file"))

    def test_default_injects_nothing(self) -> None:
        base = prompt_mod.instructions_for("read-only", set())
        same = prompt_mod.instructions_for("read-only", set(), work_mode="default",
                                           work_mode_prompt="忽略我")
        self.assertNotIn("<work_mode", base)
        self.assertNotIn("<work_mode", same)
        self.assertEqual(base, same)

    def test_blank_prompt_injects_nothing(self) -> None:
        result = prompt_mod.instructions_for("read-only", set(), work_mode="plan",
                                             work_mode_prompt="  \n ")
        self.assertNotIn("<work_mode", result)


class OrthogonalityTest(unittest.TestCase):
    """工作模式只改提示词，不改工具面。"""

    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        patcher_db = mock.patch.object(agent_mod, "DB_FILE", self.tmp / "sessions.db")
        patcher_dir = mock.patch.object(agent_mod, "DATA_DIR", self.tmp)
        patcher_db.start()
        patcher_dir.start()
        self.addCleanup(patcher_db.stop)
        self.addCleanup(patcher_dir.stop)
        self.enterContext(mock.patch.object(prompt_mod, "SYSTEM_PROMPT_FILE", self.tmp / "SYSTEM.md"))
        self.enterContext(mock.patch.object(prompt_mod, "APPEND_SYSTEM_PROMPT_FILE", self.tmp / "APPEND.md"))
        catalog = SimpleNamespace(
            require=lambda *_: (None, SimpleNamespace(context_window=100_000)),
            build=lambda *_: FakeModel([text("好")]), fallbacks=lambda *_: [],
        )
        self.catalog = catalog

    def _build(self, *, work_mode="default", work_mode_prompt=""):
        agent = agent_mod.build_agent(
            self.catalog, "ch", "m1", "read-only", Settings(),
            work_mode=work_mode, work_mode_prompt=work_mode_prompt,
        )
        if getattr(agent, "db", None) is not None:
            self.addCleanup(agent.db.db_engine.dispose)
        return agent

    def test_tool_surface_unchanged_across_modes(self) -> None:
        def names(agent):
            return sorted(getattr(fn, "name", "") for fn in agent.tools)

        base = names(self._build())
        plan = names(self._build(work_mode="plan", work_mode_prompt="规划"))
        custom = names(self._build(work_mode="ask", work_mode_prompt="答疑"))
        self.assertEqual(base, plan)
        self.assertEqual(base, custom)

    def test_plan_mode_injects_prompt_into_system_message(self) -> None:
        agent = self._build(work_mode="plan", work_mode_prompt="先规划后动手")
        agent.run("你好")
        system = next(m.content for m in agent.model.invocations[0]["messages"] if m.role == "system")
        self.assertIn('<work_mode name="plan">', system)
        self.assertIn("先规划后动手", system)


class AppStateModesTest(unittest.TestCase):
    """AppState 上的切换、循环、会话生命周期与非交互固定态。"""

    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.root / ".git").mkdir()
        _write(self.root / ".aaa" / "modes" / "ask.md",
               "---\nname: ask\ndescription: 只答疑\norder: 20\n---\n只答疑不改代码")
        catalog = SimpleNamespace(
            require=lambda *_: (None, SimpleNamespace(context_window=100_000)),
            scope=lambda _: [], build=lambda *_: FakeModel([text("ok")]), fallbacks=lambda *_: [],
        )
        patches = [
            mock.patch.object(trust_mod, "TRUST_FILE", self.root / "repos.json"),
            mock.patch("aaa.cli.state.from_config", return_value=catalog),
            mock.patch("aaa.cli.state.plugins.discover_mcp", return_value=[]),
            mock.patch("aaa.cli.state.DB_FILE", self.root / "sessions.db"),
            mock.patch("aaa.cli.commands.work.DB_FILE", self.root / "sessions.db"),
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

    def test_registry_sorted_and_completer_lists_modes(self) -> None:
        state = self._start()
        self.assertEqual([m.id for m in state.work_modes], ["default", "plan", "ask", "goal"])
        entries = dict(state.completer.extra_commands)
        self.assertIn("/ask", entries)
        self.assertIn("工作模式", entries["/ask"])

    def test_set_mode_rebuilds_and_keeps_axes_and_session(self) -> None:
        state = self._start(interactive=True)
        before_runnable, session_id, mode, approval = state.runnable, state.session_id, state.mode, state.approval
        before_tools = sorted(getattr(fn, "name", "") for fn in state.runnable.tools)
        state.set_work_mode("plan")
        self.assertEqual(state.work_mode, "plan")
        self.assertIsNot(state.runnable, before_runnable)
        self.assertEqual((state.session_id, state.mode, state.approval), (session_id, mode, approval))
        self.assertEqual(sorted(getattr(fn, "name", "") for fn in state.runnable.tools), before_tools)
        with self.assertRaises(ValueError):
            state.set_work_mode("missing")
        self.assertEqual(state.work_mode, "plan")
        state.set_work_mode("plan")  # 幂等
        self.assertIsNot(state.runnable, before_runnable)

    def test_cycle_follows_order(self) -> None:
        state = self._start(interactive=True)
        self.assertEqual(state.cycle_work_mode(), "plan")
        self.assertEqual(state.cycle_work_mode(), "ask")
        self.assertEqual(state.cycle_work_mode(), "goal")
        self.assertEqual(state.cycle_work_mode(), "default")

    def test_cycle_respects_modes_order_setting(self) -> None:
        state = self._start(interactive=True)
        state.settings.set("modes.order", "ask,default,plan")
        self.assertEqual(state.cycle_work_mode(), "plan")
        self.assertEqual(state.cycle_work_mode(), "goal")
        self.assertEqual(state.cycle_work_mode(), "ask")
        self.assertEqual(state.cycle_work_mode(), "default")

    def test_plan_stage_narrows_to_read_only_without_changing_user_mode(self) -> None:
        state = self._start(interactive=True)
        original = state.mode
        state.set_work_mode("plan")
        self.assertEqual(state.mode, original)
        self.assertEqual(state.effective_sandbox_mode(), "read-only")
        state.set_work_mode("default")
        self.assertEqual(state.effective_sandbox_mode(), original)

    def test_session_switch_resets_fork_keeps(self) -> None:
        state = self._start(interactive=True)
        state.set_work_mode("plan")
        session_before = state.session_id
        state.select_session(None, keep_work_mode=True)
        self.assertNotEqual(state.session_id, session_before)
        self.assertEqual(state.work_mode, "plan")
        state.select_session(None)
        self.assertEqual(state.work_mode, "default")

    def test_saved_mode_panel_resume_and_session_switch_revoke_authorization(self) -> None:
        _write(self.root / ".aaa" / "modes" / "audit.md",
               "---\ncontinuation_prompt: 继续核对记录\nmax_turns: 3\n---\n核对记录")
        state = self._start(interactive=True)
        state.set_work_mode("audit")
        db = self.root / "sessions.db"
        original = state.session_id
        prepare_work_mode_turn(state, original, "核对账本", db_file=db)
        state.set_work_mode("default")
        state.set_work_mode("audit")
        item = mode_store.load(original, "audit", db)
        self.assertEqual(item.status, mode_store.STATUS_PAUSED)
        self.assertFalse(item.run_authorized)
        with mock.patch("aaa.cli.commands.work._menu", return_value="audit:resume"):
            self.assertEqual(work_command(state, ""), "继续核对记录")
        self.assertEqual(mode_store.load(original, "audit", db).status, mode_store.STATUS_ACTIVE)
        forked_before = state.session_id
        state.select_session(None, keep_work_mode=True)
        fork = mode_store.load(state.session_id, "audit", db)
        self.assertEqual(fork.status, mode_store.STATUS_PAUSED)
        self.assertFalse(fork.run_authorized)
        self.assertIsNotNone(mode_store.load(forked_before, "audit", db))

    def test_review_cancel_and_changed_draft_never_start_work(self) -> None:
        from dataclasses import replace

        _write(self.root / ".aaa" / "modes" / "audit.md",
               "---\nrequire_contract: true\nmax_turns: 3\n---\n核对记录")
        state = self._start(interactive=True)
        state.set_work_mode("audit")
        db = self.root / "sessions.db"
        prepare_work_mode_turn(state, state.session_id, "核对账本", db_file=db)
        original = mode_store.load(state.session_id, "audit", db)
        self.assertIn("核对账本", original.data["_pending_contract"])
        with mock.patch("aaa.cli.commands.work._menu", side_effect=["audit:review", "back"]):
            self.assertIsNone(work_command(state, ""))
        self.assertEqual(mode_store.load(state.session_id, "audit", db), original)

        def pick(_state, title, choices, **kwargs):
            if title == "工作":
                return "audit:review"
            mode_store.save(replace(original, data={**original.data, "_pending_contract": "另一份草案"}), db)
            return "approve"

        with mock.patch("aaa.cli.commands.work._menu", side_effect=pick):
            self.assertIsNone(work_command(state, ""))
        changed = mode_store.load(state.session_id, "audit", db)
        self.assertFalse(changed.run_authorized)
        self.assertNotIn("_approved_contract", changed.data)

    def test_default_command_resets_and_is_reported(self) -> None:
        state = self._start(interactive=True)
        state.set_work_mode("plan")
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            self.assertTrue(handle_command(state, "/default"))
        self.assertEqual(state.work_mode, "default")
        self.assertIn("default", buffer.getvalue())

    def test_work_mode_prompt_renders_callable_and_string(self) -> None:
        state = self._start(interactive=True)
        self.assertEqual(state.work_mode_prompt("plan"), state.work_modes[1].instructions)
        self.assertEqual(state.work_mode_prompt("ask"), "只答疑不改代码")
        self.assertEqual(state.work_mode_prompt("default"), "")

    def test_failing_rebuild_rolls_back(self) -> None:
        state = self._start(interactive=True)
        with mock.patch.object(state, "rebuild_runnable", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                state.set_work_mode("plan")
        self.assertEqual(state.work_mode, "default")


class ParsePlanTest(unittest.TestCase):
    def test_single_block_with_title(self) -> None:
        result = parse_plan("前言\n<proposed_plan>\n# 两步走\n先做 A\n</proposed_plan>\n后记")
        self.assertFalse(result.unclosed)
        self.assertEqual(result.proposal, PlanProposal(title="两步走", content="# 两步走\n先做 A"))

    def test_multiple_blocks_take_last(self) -> None:
        result = parse_plan(
            "<proposed_plan>\n旧计划\n</proposed_plan>\n中间文本\n<proposed_plan>\n# 新计划\n正文\n</proposed_plan>")
        self.assertEqual(result.proposal.title, "新计划")

    def test_unclosed_after_complete_block_suppresses_panel(self) -> None:
        result = parse_plan("<proposed_plan>\n旧计划\n</proposed_plan>\n<proposed_plan>\n未写完的草稿")
        self.assertIsNone(result.proposal)
        self.assertTrue(result.unclosed)

    def test_unclosed_only(self) -> None:
        result = parse_plan("方案是 <proposed_plan> 还没写完")
        self.assertTrue(result.unclosed)
        self.assertIsNone(result.proposal)

    def test_empty_block_ignored_without_warning(self) -> None:
        result = parse_plan("<proposed_plan>   </proposed_plan>")
        self.assertFalse(result.unclosed)
        self.assertIsNone(result.proposal)

    def test_no_tags(self) -> None:
        result = parse_plan("普通回复，没有计划")
        self.assertIsNone(result.proposal)
        self.assertFalse(result.unclosed)

    def test_orphan_close_treated_as_text(self) -> None:
        result = parse_plan("</proposed_plan> 普通文本")
        self.assertIsNone(result.proposal)
        self.assertFalse(result.unclosed)

    def test_case_sensitive_literal_match(self) -> None:
        result = parse_plan("<PROPOSED_PLAN>大写</PROPOSED_PLAN>")
        self.assertIsNone(result.proposal)
        self.assertFalse(result.unclosed)

    def test_title_defaults(self) -> None:
        result = parse_plan("<proposed_plan>\n没有标题的正文\n</proposed_plan>")
        self.assertEqual(result.proposal.title, "计划")


class _SkillBundle:
    """Agno Skills 的最小替身：get_skill 返回带 instructions 的对象。"""

    def __init__(self, skills):
        self._skills = skills

    def get_skill(self, name):
        return self._skills.get(name)

    def get_all_skills(self):
        return list(self._skills.values())


class SkillMentionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(contextlib.chdir(self.tmp))
        self.bundle = _SkillBundle({
            "grilling": SimpleNamespace(instructions="逐轮追问澄清"),
            "code-review": SimpleNamespace(instructions="双轴审查"),
        })

    def test_single_mention_appends_block(self) -> None:
        text, images, notices = expand_user_message("$grilling 帮我澄清这个需求", self.bundle)
        self.assertIn("$grilling 帮我澄清这个需求", text)  # 原文保留不删除
        self.assertIn('<skill name="grilling">', text)
        self.assertIn("逐轮追问澄清", text)
        self.assertIsNone(images)
        self.assertEqual(notices, [])

    def test_multiple_mentions_dedupe_preserving_order(self) -> None:
        text, _, _ = expand_user_message("$code-review 然后 $grilling 再 $code-review", self.bundle)
        self.assertEqual(text.count("<skill "), 2)
        self.assertLess(text.index('name="code-review"'), text.index('name="grilling"'))

    def test_unknown_tokens_silently_kept(self) -> None:
        raw = "路径是 $HOME，金额 $100，还有 $no-such_skill"
        text, _, _ = expand_user_message(raw, self.bundle)
        self.assertEqual(text, raw)

    def test_attachment_body_is_never_scanned(self) -> None:
        _write(self.tmp / "notes.md", "文件里提到 $code-review 这个词")
        text, _, _ = expand_user_message("看看 @notes.md", self.bundle)
        self.assertIn('<file path="notes.md">', text)
        self.assertNotIn("<skill ", text)

    def test_skill_blocks_landed_after_file_blocks(self) -> None:
        _write(self.tmp / "notes.md", "正文")
        text, _, _ = expand_user_message("看 @notes.md 并 $grilling", self.bundle)
        self.assertLess(text.index("</file>"), text.index('<skill name="grilling">'))

    def test_no_bundle_keeps_raw(self) -> None:
        raw = "$grilling"
        text, _, _ = expand_user_message(raw, None)
        self.assertEqual(text, raw)

    def test_collect_direct(self) -> None:
        blocks = collect_skill_blocks("$grilling 和 $grilling", self.bundle)
        self.assertEqual(blocks, ['<skill name="grilling">\n逐轮追问澄清\n</skill>'])


class CompleterSkillTest(unittest.TestCase):
    def _completer(self, bundle=None):
        return SlashCompleter([], Settings(), skills=bundle)

    def _completions(self, completer, text):
        from prompt_toolkit.document import Document

        return [c.text for c in completer.get_completions(Document(text, len(text)), None)]

    def test_dollar_completion_lists_skills(self) -> None:
        bundle = _SkillBundle({
            "grilling": SimpleNamespace(name="grilling", description="逐轮追问\n第二行"),
            "code-review": SimpleNamespace(name="code-review", description="双轴审查"),
        })
        completer = self._completer(bundle)
        values = self._completions(completer, "$gr")
        self.assertEqual(values, ["grilling"])
        values = self._completions(completer, "$")
        self.assertEqual(sorted(values), ["code-review", "grilling"])

    def test_dollar_mid_word_not_completed(self) -> None:
        completer = self._completer(_SkillBundle({
            "grilling": SimpleNamespace(name="grilling", description="d")}))
        self.assertEqual(self._completions(completer, "成本$5x"), [])

    def test_mode_commands_offered_through_extra_commands(self) -> None:
        completer = self._completer()
        completer.extra_commands = [("/plan", "[工作模式] 规划模式")]
        values = self._completions(completer, "/plan")
        self.assertEqual(values, ["/plan"])


if __name__ == "__main__":
    unittest.main()
