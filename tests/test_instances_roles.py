"""Agent 实例、共享角色库与模型类型更名的离线回归。"""

import contextlib
import io
import json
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
    ROLE_SUBAGENT,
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
        self.roles = self.base / "roles"
        self.instances = self.base / "instances"
        self._patches = []

    def __enter__(self):
        for name, value in (
            ("BASE_HOME_DIR", self.base),
            ("INSTANCES_DIR", self.instances),
            ("ROLES_DIR", self.roles),
            ("AGENT_ID", "main"),
        ):
            p = patch.object(paths_mod, name, value)
            p.start()
            self._patches.append(p)
        return self

    def __exit__(self, *exc):
        for p in reversed(self._patches):
            p.stop()


class InstanceManagementTest(unittest.TestCase):
    def test_main_instance_custom_numbers_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, _PathsPatch(Path(tmp)):
            infos = instances.list_instances()
            self.assertEqual([i.id for i in infos], ["main"])
            self.assertEqual(infos[0].display_name, "Amaterasu")
            self.assertEqual(instances.get_instance("main").role, "default")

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
                instances.create_instance("", "   ")

            updated = instances.update_instance("coder", display_name="编码助手", role="qa")
            self.assertEqual((updated.display_name, updated.role), ("编码助手", "qa"))
            self.assertEqual(instances.list_instances()[1].id, "1")

            instances.delete_instance("2")
            third = instances.create_instance(None, "助手三")
            self.assertEqual(third.id, "3")  # 删除后不复用编号
            with self.assertRaises(instances.InstanceError):
                instances.delete_instance("main")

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
            env = {"AAA_BASE_HOME": str(root), "AAA_AGENT": "7"}
            import subprocess
            import sys
            out = subprocess.run(
                [sys.executable, "-c", "from aaa.config import paths; print(paths.HOME_DIR)"],
                cwd=Path(__file__).resolve().parents[1],
                env={**__import__("os").environ, **env, "PYTHONPATH": "src"},
                capture_output=True, text=True, check=True,
            )
            self.assertEqual(Path(out.stdout.strip()), root / "instances" / "7")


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

    def test_role_model_binding_follows_scenario_and_overrides(self) -> None:
        settings, catalog = self._catalog()
        gov = (
            default_governance()
            .with_table(CHAT_TABLE_DEFAULT, [TableEntry("beta", "chat-b", "high")])
            .with_table(CHAT_TABLE_FAST, [TableEntry("alpha", "chat-a")])
            .with_role(ROLE_SUBAGENT, governance.RoleBinding.for_table(CHAT_TABLE_FAST))
        )
        qa = role_lib.AgentRole(id="qa", name="QA", instructions="验收")
        from aaa.model.catalog import ModelRef
        secret = ModelRef("alpha", "chat-a")
        main_target = resolve_role_target(qa, "main", gov, catalog, secret)
        sub_target = resolve_role_target(qa, "subagent", gov, catalog, secret)
        self.assertEqual(main_target.primary.display, "beta/chat-b")
        self.assertEqual(main_target.primary.thinking, "high")
        self.assertEqual(sub_target.primary.display, "alpha/chat-a")

        direct = role_lib.AgentRole(id="abc", name="ABC", model="beta/chat-b:medium")
        direct_target = resolve_role_target(direct, "main", gov, catalog, secret)
        self.assertEqual((direct_target.primary.display, direct_target.primary.thinking), ("beta/chat-b", "medium"))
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
            from aaa.cli.commands import agents as agents_cmd
            from aaa.cli.commands import roles as roles_cmd

            role_lib.save_role(role_lib.AgentRole(id="qa", name="QA", description="验收"), creating=True)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                roles_cmd._roles_command(None, "list")
            self.assertIn("qa", out.getvalue())
            self.assertIn("default", out.getvalue())

            state = SimpleNamespace(instance_id="main", settings=config_settings.Settings())
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                agents_cmd._agents_command(state, "list")
            line = out.getvalue()
            self.assertIn("Amaterasu[main]", line)
            self.assertIn("主实例BOT", line)
            self.assertIn("运行中", line)

            out = io.StringIO()
            with contextlib.redirect_stdout(out), \
                    patch.object(agents_cmd, "_ask", side_effect=["", "助手"]), \
                    patch.object(agents_cmd, "_pick_role", return_value="default"):
                agents_cmd._new_instance(state)
            self.assertIn("标识 [1]", out.getvalue())
            self.assertEqual([i.id for i in instances.list_instances()], ["main", "1"])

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
                state.collaboration_mode = "default"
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


if __name__ == "__main__":
    unittest.main()
