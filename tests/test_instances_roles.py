"""Agent 实例、共享角色库与模型类型更名的离线回归。"""

import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fixtures import FakeModel, text

from aaa import roles as role_lib
from aaa.config import instances
from aaa.config import paths as paths_mod
from aaa.config import settings as config_settings
from aaa.model import governance
from aaa.model.catalog import from_config
from aaa.model.governance import (
    CHAT_TABLE_DEFAULT,
    CHAT_TABLE_FAST,
    ROLE_CHAT,
    ROLE_MAIN,
    TableEntry,
    default_governance,
    parse_governance,
)
from aaa.runtime.agent import build_agent
from aaa.runtime.roles import resolve_role_target
from aaa.sessions import goal_roles
from aaa.sessions import roles as session_roles


def _sample_config() -> dict:
    return {
        "version": 2,
        "default": {"provider": "alpha", "model": "chat-a"},
        "enabled_models": [],
        "providers": {
            "alpha": {
                "name": "Alpha",
                "api": "openai",
                "base_url": "https://alpha.example/v1",
                "api_key": "k-alpha",
                "models": [
                    {"id": "chat-a", "context_window": 200_000, "vision": True},
                    {"id": "embed-a", "kind": "embedding", "dimensions": 1024},
                ],
            },
            "beta": {
                "name": "Beta",
                "api": "openai-completions",
                "base_url": "https://beta.example/v1",
                "api_key": "k-beta",
                "models": [{"id": "chat-b", "context_window": 64_000, "vision": False}],
            },
        },
    }


class _PathsPatch:
    def __init__(self, root: Path) -> None:
        self.base = root / ".aaa"
        self.agent_root = self.base / "agent"
        self.agents = self.agent_root / "agents"
        self.roles = self.agent_root / "roles"
        self.registry = self.agent_root / "agents.json"
        self.delegations = self.agents / "amaterasu" / "data" / "delegations"
        self._patches = []

    def __enter__(self):
        for name, value in (
            ("BASE_HOME_DIR", self.base),
            ("AGENT_ROOT_DIR", self.agent_root),
            ("AGENTS_DIR", self.agents),
            ("ROLES_DIR", self.roles),
            ("AGENTS_REGISTRY_FILE", self.registry),
            ("DELEGATIONS_DIR", self.delegations),
            ("AGENT_ID", "amaterasu"),
        ):
            p = patch.object(paths_mod, name, value)
            p.start()
            self._patches.append(p)
        return self

    def __exit__(self, *exc):
        for p in reversed(self._patches):
            p.stop()


class InstanceManagementTest(unittest.TestCase):
    def test_main_agent_custom_numbers_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _PathsPatch(Path(tmp)) as env:
            infos = instances.list_instances()
            self.assertEqual([i.id for i in infos], ["amaterasu"])
            self.assertEqual(infos[0].display_name, "Amaterasu")
            self.assertTrue(infos[0].is_main)
            self.assertEqual(infos[0].root, env.agents / "amaterasu")
            self.assertEqual(instances.get_instance("amaterasu").role, "default")
            self.assertTrue(env.registry.is_file())

            first = instances.create_instance(None, "助手一")
            self.assertEqual(first.id, "1")
            coder = instances.create_instance("coder", "编码", "default")
            self.assertEqual(coder.id, "coder")
            second = instances.create_instance(None, "助手二")
            self.assertEqual(second.id, "2")

            for bad in ("main", "3", "Bad", "a" * 33, "a/b", ""):
                if bad == "":
                    continue
                with self.assertRaises(instances.InstanceError):
                    instances.validate_custom_id(bad)
            with self.assertRaises(instances.InstanceError):
                instances.create_instance("coder", "重复")
            with self.assertRaises(instances.InstanceError):
                instances.create_instance("main", "非法")
            with self.assertRaises(instances.InstanceError):
                instances.create_instance("", "   ")

            updated = instances.update_instance("coder", display_name="编码助手", role="qa")
            self.assertEqual((updated.display_name, updated.role), ("编码助手", "qa"))
            self.assertEqual([i.id for i in instances.list_instances()],
                             ["amaterasu", "1", "2", "coder"])

            instances.delete_instance("2")
            third = instances.create_instance(None, "助手三")
            self.assertEqual(third.id, "3")  # 删除后不复用编号
            with self.assertRaises(instances.InstanceError):
                instances.delete_instance("amaterasu")
            switched = instances.set_default_agent("coder")
            self.assertTrue(switched.is_main)
            self.assertFalse(instances.get_instance("amaterasu").is_main)
            with self.assertRaises(instances.InstanceError):
                instances.delete_instance("coder")
            with patch.object(paths_mod, "AGENT_ID", "coder"):
                instances.delete_instance("amaterasu")
            self.assertEqual(instances.list_instances()[0].id, "coder")
            self.assertNotIn("amaterasu", [i.id for i in instances.list_instances()])
            with self.assertRaises(instances.InstanceError):
                instances.get_instance("main")

    def test_single_instance_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _PathsPatch(Path(tmp)):
            info = instances.create_instance("coder", "编码")
            self.assertFalse(instances.is_running(info.id))
            handle = instances.acquire_lock(info.id)
            try:
                self.assertTrue(instances.is_running(info.id))
                with self.assertRaises(instances.InstanceRunningError):
                    instances.acquire_lock(info.id)
            finally:
                instances.release_lock(handle)
            self.assertFalse(instances.is_running(info.id))
            instances.delete_instance(info.id)

    def test_paths_root_selected_by_env(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / ".aaa"
            import subprocess
            import sys
            for agent_env, expected_id in (({"AAA_AGENT": "7"}, "7"), ({}, "amaterasu")):
                env = {"AAA_BASE_HOME": str(root), **agent_env}
                out = subprocess.run(
                    [sys.executable, "-c", "from aaa.config import paths; print(paths.HOME_DIR)"],
                    cwd=Path(__file__).resolve().parents[1],
                    env={**__import__("os").environ, **env, "PYTHONPATH": "src"},
                    capture_output=True, text=True, check=True,
                )
                self.assertEqual(Path(out.stdout.strip()), root / "agent" / "agents" / expected_id)


class RolesLibraryTest(unittest.TestCase):
    def test_role_crud_default_validation_and_bundle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _PathsPatch(Path(tmp)):
            roles = role_lib.list_roles()
            self.assertEqual([r.id for r in roles], ["default"])
            self.assertTrue(roles[0].builtin)

            qa = role_lib.AgentRole(
                id="qa", name="QA", description="质量验收", instructions="按证据验收",
                model="DEEP", tools=("read_file", "grep"), skills=("code-review",),
            )
            saved = role_lib.save_role(qa, creating=True)
            self.assertEqual(saved.id, "qa")
            self.assertEqual(role_lib.get_role("qa").model, "DEEP")

            copied = role_lib.copy_role(saved, "qa2", "QA 副本")
            self.assertEqual(copied.id, "qa2")
            self.assertFalse(copied.builtin)
            self.assertEqual(role_lib.role_fingerprint(saved), role_lib.role_fingerprint(copied))

            updated = role_lib.save_role(
                role_lib.AgentRole(
                    id="qa", name="QA", description="质量验收", instructions="新的职责",
                    model="DEEP", tools=("read_file", "grep"), skills=("code-review",),
                )
            )
            self.assertNotEqual(role_lib.role_fingerprint(saved), role_lib.role_fingerprint(updated))

            for bad in ("", "1", "main", "Bad", "a" * 33, "default"):
                with self.assertRaises(role_lib.RoleError):
                    role_lib.validate_role_id(bad, allow_builtin=False)
            with self.assertRaises(role_lib.RoleError):
                role_lib.delete_role("default")

            bundle = role_lib.role_to_bundle(updated)
            spec = bundle["definitions"]["qa"]
            self.assertEqual(spec["kind"], "agent")
            self.assertEqual(spec["model"], "deep")
            self.assertEqual(spec["tools"], ["read_file", "grep"])
            self.assertEqual(spec["instructions"], "新的职责")

            role_lib.delete_role("qa2")
            self.assertIsNone(role_lib.get_role("qa2"))

    def test_legacy_agent_imported_once_and_not_reimported_after_delete(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _PathsPatch(Path(tmp)) as env:
            delegations = env.base / "data" / "delegations"
            delegations.mkdir(parents=True)
            bundle = role_lib.role_to_bundle(role_lib.AgentRole(
                id="legacy", name="旧助手", instructions="只读检查",
                tools=("read_file",), sandbox_mode="read-only",
            ))
            (delegations / "legacy.json").write_text(
                json.dumps(bundle, ensure_ascii=False), encoding="utf-8"
            )
            self.assertEqual(role_lib.import_legacy_agent_assets(delegations), ["legacy"])
            imported = role_lib.get_role("legacy")
            self.assertIsNotNone(imported)
            self.assertEqual(imported.sandbox_mode, "read-only")
            self.assertEqual(imported.tools, ("read_file",))

            role_lib.delete_role("legacy")
            self.assertEqual(role_lib.import_legacy_agent_assets(delegations), [])
            self.assertIsNone(role_lib.get_role("legacy"))

    def test_role_session_and_goal_snapshots(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "sessions.db"
            session_roles.save("s1", "qa", db)
            self.assertEqual(session_roles.load("s1", db), "qa")
            session_roles.copy("s1", "s2", db)
            self.assertEqual(session_roles.load("s2", db), "qa")
            session_roles.delete("s1", db)
            self.assertIsNone(session_roles.load("s1", db))
            goal_roles.save("s1", "qa", "fp", db)
            goal_roles.copy("s1", "s3", db)
            self.assertEqual(goal_roles.load("s3", db), ("qa", "fp"))
            goal_roles.delete("s1", db)
            self.assertIsNone(goal_roles.load("s1", db))


class AgentsPanelTest(unittest.TestCase):
    def _state(self):
        return SimpleNamespace(
            instance_id="amaterasu",
            settings=config_settings.Settings(),
        )

    def _run(self, state, keys: str) -> None:
        from prompt_toolkit.application import create_app_session
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput

        from aaa.cli import agents_view

        with create_pipe_input() as source, create_app_session(input=source, output=DummyOutput()):
            source.send_text(keys)
            agents_view.run(state)

    def test_panel_render_has_two_tabs_and_exact_width(self) -> None:
        from aaa.cli import agents_view
        from aaa.cli.ui import display_width

        with tempfile.TemporaryDirectory() as tmp, _PathsPatch(Path(tmp)):
            panel = agents_view._Panel(self._state())
            rows = panel.render(100, 30)
            plain = ["".join(text for _style, text in row) for row in rows]
            self.assertEqual(len(plain), 30)
            for line in plain:
                self.assertEqual(display_width(line), 100)
            self.assertIn("Agent 实例", plain[1])
            self.assertIn("角色库", plain[1])
            self.assertTrue(any("Amaterasu[amaterasu]" in line for line in plain))
            self.assertIn("↑↓ 选择", plain[-2])

    def test_panel_creates_agent_inline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _PathsPatch(Path(tmp)):
            self._run(self._state(), "nbot\rBot\r\r\x1b")
            ids = [item.id for item in instances.list_instances()]
            self.assertEqual(ids, ["amaterasu", "bot"])
            self.assertEqual(instances.get_instance("bot").display_name, "Bot")
            self.assertEqual(instances.get_instance("bot").role, "default")

    def test_panel_roles_tab_creates_role_with_minimal_flow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _PathsPatch(Path(tmp)):
            self._run(self._state(), "\x1b[Cnqa\rQA\ronly-qa\r\x1b")
            role = role_lib.get_role("qa")
            self.assertIsNotNone(role)
            self.assertEqual(role.name, "QA")
            self.assertEqual(role.instructions, "only-qa")
            self.assertEqual(role.description, "")
            self.assertEqual(role.model, "auto")
            self.assertIsNone(role.tools)
            self.assertEqual(role.skills, ())

    def test_panel_edits_only_chosen_role_field_then_confirms(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _PathsPatch(Path(tmp)):
            role_lib.save_role(role_lib.AgentRole(
                id="qa", name="QA", description="验收", instructions="旧指令", model="auto",
            ), creating=True)
            # 右切角色页 → 下选 qa → Enter 操作 → Enter 编辑 → 下两次到角色指令 → Enter
            # → Ctrl-U 清空 → 新指令 Enter → 上两次到保存 → Enter → 上到“是” → Enter → Esc
            keys = "\x1b[C\x1b[B\r\r\x1b[B\x1b[B\r\x15new-role\r\x1b[A\x1b[A\r\x1b[A\r\x1b"
            self._run(self._state(), keys)
            role = role_lib.get_role("qa")
            self.assertEqual(role.instructions, "new-role")
            self.assertEqual(role.description, "验收")
            self.assertEqual(role.model, "auto")

    def test_panel_role_save_without_changes_skips_confirm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _PathsPatch(Path(tmp)):
            role_lib.save_role(role_lib.AgentRole(id="qa", name="QA"), creating=True)
            with patch.object(role_lib, "save_role") as save:
                # 角色页 → 选 qa → Enter 操作 → Enter 编辑 → 上两次到保存 → Enter → Esc
                keys = "\x1b[C\x1b[B\r\r\x1b[A\x1b[A\r\x1b"
                self._run(self._state(), keys)
            save.assert_not_called()


class ModelTypesRenameTest(unittest.TestCase):
    def test_chat_replaces_main_and_legacy_config_migrates(self) -> None:
        self.assertEqual(ROLE_CHAT, "chat")
        self.assertEqual(ROLE_MAIN, "chat")
        self.assertNotIn("main", {spec.id for spec in governance.ROLE_SPECS})
        gov, _warnings = parse_governance(None, {"main": "fast"})
        self.assertEqual(gov.role(ROLE_CHAT).table, CHAT_TABLE_FAST)
        gov2, _warnings = parse_governance(None, {"chat": "deep"})
        self.assertEqual(gov2.role(ROLE_CHAT).table, "deep")

        with tempfile.TemporaryDirectory() as tmp:
            cfg_file = Path(tmp) / "config.toml"
            with patch.object(config_settings, "CONFIG_FILE", cfg_file):
                cfg_file.write_text('[model_roles]\nmain = "fast"\n', encoding="utf-8")
                loaded = config_settings.load_settings()
                self.assertEqual(loaded.governance().role(ROLE_CHAT).table, CHAT_TABLE_FAST)
                settings = config_settings.Settings(governance=default_governance())
                settings.set_governance(gov2)
                config_settings.save(settings)
                text_toml = cfg_file.read_text(encoding="utf-8")
                self.assertIn("[model_types]", text_toml)
                self.assertNotIn("[model_roles]", text_toml)
                reloaded = config_settings.load_settings()
                self.assertEqual(reloaded.governance().role(ROLE_CHAT).table, "deep")


class PickerShortcutTest(unittest.TestCase):
    def test_single_key_shortcut_takes_priority_over_filter_input(self) -> None:
        from prompt_toolkit.application.current import create_app_session
        from prompt_toolkit.input.defaults import create_pipe_input
        from prompt_toolkit.output import DummyOutput

        from aaa.cli import picker

        with create_pipe_input() as source, create_app_session(input=source, output=DummyOutput()):
            source.send_text("n")
            result = picker.choose(
                "选择", [picker.Item("item", "条目")],
                shortcuts={"n": "NEW"},
            )
        self.assertEqual(result, "NEW")


class RolePermissionCapTest(unittest.TestCase):
    def test_narrow_mode_and_set_permissions_respect_role_cap(self) -> None:
        from aaa.boundary.policy import (
            APPROVAL_HITL,
            APPROVAL_ON_REQUEST,
            MODE_FULL,
            MODE_READ,
            MODE_WRITE,
            narrow_mode,
        )
        from aaa.cli import state as state_mod

        self.assertEqual(narrow_mode(MODE_FULL, MODE_READ), MODE_READ)
        self.assertEqual(narrow_mode(MODE_WRITE, MODE_READ), MODE_READ)
        self.assertEqual(narrow_mode(MODE_WRITE, MODE_FULL), MODE_WRITE)
        self.assertEqual(narrow_mode(MODE_WRITE, "bogus"), MODE_READ)

        state = state_mod.AppState.__new__(state_mod.AppState)
        state.role_id = "legacy"
        state.role_obj = role_lib.AgentRole(
            id="legacy", name="旧助手", sandbox_mode=MODE_READ,
        )
        state.mode = MODE_READ
        state.approval = APPROVAL_ON_REQUEST
        state.settings = None
        state.approved = set()
        state.tool_allows = set()
        state.background_delegation = None
        with patch.object(state_mod.AppState, "rebuild_runnable", lambda self: None):
            with self.assertRaises(ValueError) as caught:
                state.set_permissions(mode=MODE_WRITE, persist=False)
            self.assertIn("权限上限", str(caught.exception))
            self.assertEqual(state.mode, MODE_READ)
            state.set_permissions(approval=APPROVAL_HITL, persist=False)
            self.assertEqual(state.approval, APPROVAL_HITL)


class RoleRuntimeTest(unittest.TestCase):
    def _catalog(self):
        settings = config_settings.Settings()
        cfg = __import__("aaa.config.loader", fromlist=["normalize_config"]).normalize_config(_sample_config(), settings)
        return settings, from_config(cfg, settings)

    def test_role_model_binding_follows_chat_and_overrides_for_subagent(self) -> None:
        settings, catalog = self._catalog()
        gov = (
            default_governance()
            .with_table(CHAT_TABLE_DEFAULT, [TableEntry("beta", "chat-b", "high")])
            .with_table(CHAT_TABLE_FAST, [TableEntry("alpha", "chat-a")])
        )
        qa = role_lib.AgentRole(id="qa", name="QA", instructions="验收")
        from aaa.model.catalog import ModelRef
        secret = ModelRef("alpha", "chat-a")
        main_target = resolve_role_target(qa, "main", gov, catalog, secret)
        sub_target = resolve_role_target(qa, "subagent", gov, catalog, secret)
        self.assertEqual(main_target.primary.display, "beta/chat-b")
        self.assertEqual(main_target.primary.thinking, "high")
        # subagent 不再是模型类型：委派默认与主对话一样解析 chat
        self.assertEqual(sub_target.primary.display, "beta/chat-b")
        self.assertEqual(sub_target.role_id, ROLE_CHAT)

        direct = role_lib.AgentRole(id="abc", name="ABC", model="beta/chat-b:medium")
        direct_target = resolve_role_target(direct, "main", gov, catalog, secret)
        self.assertEqual((direct_target.primary.display, direct_target.primary.thinking), ("beta/chat-b", "medium"))
        self.assertEqual(resolve_role_target(direct, "subagent", gov, catalog, secret).primary.display, "beta/chat-b")
        tier = role_lib.AgentRole(id="abc", name="ABC", model="FAST")
        self.assertEqual(resolve_role_target(tier, "main", gov, catalog, secret).role_id, ROLE_CHAT)

    def test_role_prompt_and_tool_narrowing_in_agent(self) -> None:
        model = FakeModel([text("完成")])
        catalog = SimpleNamespace(
            require=lambda provider, model_id: (None, SimpleNamespace(context_window=100000)),
            build=lambda provider, model_id: model,
            fallbacks=lambda provider, model_id: [],
        )
        role = role_lib.AgentRole(
            id="qa", name="QA", instructions="你是 QA，只做验收。", tools=("todo_add",),
        )
        agent = build_agent(catalog, "ch", "m1", "read-only", config_settings.Settings(), role=role)
        self.addCleanup(agent.db.db_engine.dispose)
        agent.run("开始")
        request = model.invocations[0]
        system = next(m.content for m in request["messages"] if m.role == "system")
        self.assertIn('<role name="qa">', system)
        self.assertIn("你是 QA，只做验收。", system)
        tool_names = {item["function"]["name"] for item in request["tools"]}
        self.assertIn("todo_add", tool_names)
        self.assertNotIn("read_file", tool_names)
        self.assertNotIn("run_shell_command", tool_names)

    def test_cli_panels_list_roles_and_instances(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _PathsPatch(Path(tmp)):
            from aaa.cli import agents_view
            from aaa.cli.commands import handle_command

            role_lib.save_role(role_lib.AgentRole(id="qa", name="QA", description="验收"), creating=True)
            state = SimpleNamespace(instance_id="amaterasu", settings=config_settings.Settings())
            with patch.object(agents_view, "run") as run:
                self.assertTrue(handle_command(state, "/agents"))
            run.assert_called_once_with(state)
            self.assertEqual([r.id for r in role_lib.list_roles()], ["default", "qa"])

    def test_paused_goal_role_mismatch_blocks_resume(self) -> None:
        from aaa.cli import state as state_mod

        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "sessions.db"
            with patch.object(state_mod, "DB_FILE", db):
                goal = state_mod.Goal(
                    condition="完成", token_budget=1000, max_turns=5,
                    status=state_mod.STATUS_PAUSED, pause_kind=state_mod.PAUSE_RESTORE,
                )
                state_mod.goal_store.save("s1", goal, db)
                old_role = role_lib.AgentRole(id="qa", name="QA", instructions="旧职责")
                goal_roles.save("s1", "qa", role_lib.role_fingerprint(old_role), db)
                state = state_mod.AppState.__new__(state_mod.AppState)
                state.goal = goal
                state.work_mode = "default"
                state.set_work_mode = lambda mode: setattr(state, "work_mode", mode)
                state.session_id = "s1"
                state.role_id = "qa"
                state.role_obj = role_lib.AgentRole(id="qa", name="QA", instructions="新职责")
                with self.assertRaises(ValueError) as caught:
                    state.resume_goal()
                self.assertIn("不兼容", str(caught.exception))
                self.assertEqual(state.goal.status, state_mod.STATUS_PAUSED)
                state.role_obj = old_role
                resumed = state.resume_goal()
                self.assertEqual(resumed.status, state_mod.STATUS_ACTIVE)


class LegacyMigrationTest(unittest.TestCase):
    def _make_legacy(self, root: Path) -> Path:
        base = root / ".aaa"
        base.mkdir()
        (base / "secret.yaml").write_text("version: 2\ndefault: x\n", encoding="utf-8")
        (base / "secret.yaml").chmod(0o600)
        (base / "config.toml").write_text(
            "[ui]\ntheme = \"ansi\"\n[memory]\ndata_root = \"" + str(base / "memory") + "\"\n[skills]\nuser_dirs = \"~/.aaa/skills, ~/.agents/skills\"\n",
            encoding="utf-8",
        )
        (base / "instances" / "coder").mkdir(parents=True)
        (base / "instances" / "coder" / "config.toml").write_text("old", encoding="utf-8")
        (base / "roles").mkdir()
        (base / "roles" / "qa.json").write_text("{}", encoding="utf-8")
        (base / "memory").mkdir()
        (base / "memory" / "old.json").write_text("{}", encoding="utf-8")
        (base / "logs").mkdir()
        return base

    def test_migrate_moves_only_credentials_and_config_and_deletes_old_data(self) -> None:
        from aaa.config.migration import legacy_layout_present, migrate_legacy_layout

        with tempfile.TemporaryDirectory() as tmp:
            base = self._make_legacy(Path(tmp))
            self.assertTrue(legacy_layout_present(base))
            self.assertTrue(migrate_legacy_layout(base))
            self.assertFalse(legacy_layout_present(base))
            self.assertEqual([p.name for p in base.iterdir()], ["agent"])
            agent_root = base / "agent"
            home = agent_root / "agents" / "amaterasu"
            self.assertEqual((home / "secret.yaml").read_text(encoding="utf-8"), "version: 2\ndefault: x\n")
            if os.name != "nt":
                self.assertEqual((home / "secret.yaml").stat().st_mode & 0o777, 0o600)
            migrated_config = (home / "config.toml").read_text(encoding="utf-8")
            self.assertIn("[ui]\ntheme = \"ansi\"", migrated_config)
            self.assertIn(str(home / "memory"), migrated_config)
            self.assertNotIn(str(base / "memory"), migrated_config)
            self.assertIn('user_dirs = "self"', migrated_config)
            registry = json.loads((agent_root / "agents.json").read_text(encoding="utf-8"))
            self.assertEqual(registry["default"], "amaterasu")
            self.assertEqual(registry["agents"]["amaterasu"]["display_name"], "Amaterasu")
            for old in ("instances", "roles", "memory", "logs", "secret.yaml", "config.toml"):
                self.assertFalse((base / old).exists(), old)

    def test_noninteractive_legacy_layout_is_rejected_without_changes(self) -> None:
        from aaa.cli.app import main
        from aaa.config import settings as config_settings

        out, err = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, _PathsPatch(Path(tmp)) as env:
            env.base.mkdir(parents=True)
            (env.base / "secret.yaml").write_text("version: 2\n", encoding="utf-8")
            (env.base / "roles").mkdir()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                with self.assertRaises(SystemExit) as caught:
                    main(["--mode", "json", "hi"])
            self.assertEqual(caught.exception.code, 2)
            self.assertIn("旧版数据布局", err.getvalue())
            self.assertTrue((env.base / "secret.yaml").is_file())
            self.assertFalse((env.base / "agent").exists())
            self.assertEqual(config_settings.Settings().get("skills.user_dirs"), "self")

    def test_post_install_requires_explicit_consent_and_never_starts_chat(self):
        from aaa.cli import app

        with tempfile.TemporaryDirectory() as tmp, _PathsPatch(Path(tmp)) as env:
            base = self._make_legacy(Path(tmp))
            out, err = io.StringIO(), io.StringIO()
            with (
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err),
                patch.object(app.sys.stdin, "isatty", return_value=True),
                patch.object(out, "isatty", return_value=True),
                patch.object(app, "load_settings", side_effect=AssertionError("进入了会话启动路径")),
            ):
                for choice in (False, app.picker.BACK, app.picker.ABORT):
                    with patch.object(app.picker, "confirm", return_value=choice):
                        with self.assertRaises(SystemExit) as caught:
                            app.main(["--post-install"])
                        self.assertNotEqual(caught.exception.code, 0)
                        self.assertTrue((base / "roles" / "qa.json").exists())
                        self.assertFalse(env.registry.exists())
                self.assertIn("升级尚未完成", err.getvalue())
                self.assertIn("永久删除", out.getvalue())
                with patch.object(app.picker, "confirm", return_value=True):
                    app.main(["--post-install"])
                self.assertTrue(env.registry.is_file())
                self.assertTrue((env.agents / "amaterasu" / "config.toml").is_file())
                self.assertFalse((base / "roles").exists())
                with patch.object(app.picker, "confirm", side_effect=AssertionError("重复迁移")):
                    app.main(["--post-install"])

    def test_post_install_without_terminal_or_with_failure_keeps_old_data(self):
        from aaa.cli import app

        with tempfile.TemporaryDirectory() as tmp, _PathsPatch(Path(tmp)) as env:
            base = self._make_legacy(Path(tmp))
            for tty in (False, True):
                out, err = io.StringIO(), io.StringIO()
                with (
                    self.subTest(tty=tty),
                    contextlib.redirect_stdout(out), contextlib.redirect_stderr(err),
                    patch.object(app.sys.stdin, "isatty", return_value=tty),
                    patch.object(out, "isatty", return_value=tty),
                    patch.object(app.picker, "confirm", return_value=True),
                    patch("aaa.config.migration.shutil.copy2", side_effect=OSError("写入失败")),
                    self.assertRaises(SystemExit) as caught,
                ):
                    app.main(["--post-install"])
                self.assertNotEqual(caught.exception.code, 0)
                self.assertIn("写入失败" if tty else "在终端运行", err.getvalue())
                self.assertTrue((base / "secret.yaml").is_file())
                self.assertFalse(env.registry.exists())

    def test_startup_cancel_is_not_a_successful_migration(self):
        from aaa.cli import app

        with tempfile.TemporaryDirectory() as tmp, _PathsPatch(Path(tmp)) as env:
            base = self._make_legacy(Path(tmp))
            out = io.StringIO()
            with (
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out),
                patch.object(app.sys.stdin, "isatty", return_value=True),
                patch.object(out, "isatty", return_value=True),
                patch.object(app.picker, "confirm", return_value=app.picker.BACK),
                self.assertRaises(SystemExit) as caught,
            ):
                app.main([])
            self.assertNotEqual(caught.exception.code, 0)
            self.assertTrue((base / "roles" / "qa.json").exists())
            self.assertFalse(env.registry.exists())

    def test_interactive_confirmation_migrates_and_removes_old_data(self) -> None:
        from aaa.cli import app as app_mod
        from aaa.config import settings as config_settings

        with tempfile.TemporaryDirectory() as tmp, _PathsPatch(Path(tmp)) as env:
            self._make_legacy(Path(tmp))
            out = io.StringIO()
            with contextlib.redirect_stdout(out), \
                    patch.object(app_mod.sys.stdin, "isatty", return_value=True), \
                    patch.object(out, "isatty", return_value=True), \
                    patch.object(app_mod.picker, "confirm", return_value=True), \
                    patch.object(app_mod, "load_settings", return_value=config_settings.Settings()), \
                    patch.object(app_mod, "load_config", return_value=None), \
                    patch.object(app_mod, "configure", return_value=None), \
                    patch.object(app_mod, "setup_logging"):
                app_mod.main([])
            self.assertIn("已迁移到新布局并删除旧数据", out.getvalue())
            self.assertTrue((env.agents / "amaterasu" / "secret.yaml").is_file())
            self.assertFalse((env.base / "secret.yaml").exists())
            self.assertFalse((env.base / "roles").exists())

    def test_main_agent_switch_and_label_follow_pointer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _PathsPatch(Path(tmp)):
            coder = instances.create_instance("coder", "质检员", "qa")
            self.assertFalse(coder.is_main)
            instances.set_default_agent("coder")
            infos = {info.id: info for info in instances.list_instances()}
            self.assertTrue(infos["coder"].is_main)
            self.assertFalse(infos["amaterasu"].is_main)
            self.assertEqual(infos["coder"].display_name, "质检员")

    def test_migration_failure_restores_old_layout(self) -> None:
        from aaa.config import migration

        with tempfile.TemporaryDirectory() as tmp:
            base = self._make_legacy(Path(tmp))
            rename = Path.rename

            def fail_publish(source, target):
                if target == base / "agent":
                    raise OSError("无法发布新目录")
                return rename(source, target)

            with patch.object(Path, "rename", fail_publish):
                with self.assertRaises(OSError):
                    migration.migrate_legacy_layout(base)
            self.assertTrue((base / "secret.yaml").is_file())
            self.assertTrue((base / "config.toml").is_file())
            self.assertTrue((base / "roles" / "qa.json").is_file())
            self.assertFalse((base / "agent").exists())

    def test_interrupted_move_recovers_credentials_on_retry(self):
        from aaa.config import migration

        with tempfile.TemporaryDirectory() as tmp:
            base = self._make_legacy(Path(tmp))
            staging = base / migration._STAGING
            old = staging / "old"
            old.mkdir(parents=True)
            (base / "secret.yaml").rename(old / "secret.yaml")
            (staging / "new").mkdir()
            self.assertTrue(migration.legacy_layout_present(base))
            self.assertTrue(migration.migrate_legacy_layout(base))
            home = base / "agent" / "agents" / "amaterasu"
            self.assertEqual((home / "secret.yaml").read_text(), "version: 2\ndefault: x\n")
            self.assertIn(str(home / "memory"), (home / "config.toml").read_text())
            self.assertFalse(staging.exists())

    def test_failed_cleanup_remains_pending_and_retry_preserves_new_agent(self):
        from aaa.config import migration

        with tempfile.TemporaryDirectory() as tmp, _PathsPatch(Path(tmp)) as env:
            base = self._make_legacy(Path(tmp))
            with patch.object(migration.shutil, "rmtree", side_effect=OSError("清理失败")):
                with self.assertRaises(OSError):
                    migration.migrate_legacy_layout(base)
            self.assertTrue(env.registry.exists())
            self.assertTrue(migration.legacy_layout_present(base))
            self.assertIn("仅永久删除上次迁移暂存", migration.migration_notice())
            config = env.agents / "amaterasu" / "config.toml"
            config.write_text("[ui]\n", encoding="utf-8")
            self.assertTrue(migration.migrate_legacy_layout(base))
            self.assertEqual(config.read_text(), "[ui]\n")
            self.assertEqual(list(base.iterdir()), [env.agent_root])
            self.assertFalse(migration.legacy_layout_present(base))


if __name__ == "__main__":
    unittest.main()
