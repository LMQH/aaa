"""项目级扩展（批 2）：发现顺序、来源标注、AGENTS.md 注入与配置键。"""

import contextlib
import io
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from aaa import plugins
from aaa.cli.commands import handle_command
from aaa.config.settings import APPLY_RESTART, BY_PATH, Settings, parse_skill_dirs
from aaa.runtime import prompt as prompt_mod


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class ProjectRootTest(unittest.TestCase):
    def test_walks_up_to_git_root(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / ".git").mkdir()
        nested = root / "a" / "b"
        nested.mkdir(parents=True)
        self.assertEqual(plugins.project_root(nested), root.resolve())

    def test_without_git_uses_start(self) -> None:
        start = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.assertEqual(plugins.project_root(start), start.resolve())


class DiscoveryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.project = self.root / ".aaa"
        self.user = self.root / "user"

    def test_commands_label_source(self) -> None:
        _write(self.project / "commands" / "brief.md", "项目版")
        _write(self.user / "commands" / "brief.md", "用户版")
        found = plugins.discover_commands([
            (self.project / "commands", "project"),
            (self.user / "commands", "user"),
        ])
        self.assertEqual([(c.name, c.source) for c in found],
                         [("brief", "project"), ("brief", "user")])

    def test_state_rule_first_wins(self) -> None:
        _write(self.project / "commands" / "brief.md", "项目版")
        _write(self.user / "commands" / "brief.md", "用户版")
        commands: dict = {}
        for command in plugins.discover_commands([
            (self.project / "commands", "project"),
            (self.user / "commands", "user"),
        ]):
            commands.setdefault(command.name, command)
        self.assertEqual(commands["brief"].source, "project")
        self.assertEqual(commands["brief"].template, "项目版")

    def test_skills_dedupe_keeps_project(self) -> None:
        _write(self.project / "skills" / "brief" / "SKILL.md",
               "---\nname: brief\ndescription: 项目技能\n---\nP")
        _write(self.user / "skills" / "brief" / "SKILL.md",
               "---\nname: brief\ndescription: 用户技能\n---\nU")
        skills, sources = plugins.build_skills([
            (self.project / "skills", "project"),
            (self.user / "skills", "user"),
        ])
        # Agno 后到覆盖；loader 倒序传入后等效 aaa 的先到先得（project 优先）。
        found = {s.name: s.description for s in skills.get_all_skills()}
        self.assertEqual(found, {"brief": "项目技能"})
        self.assertEqual(sources, {"brief": "project"})

    def test_skill_source_uses_frontmatter_name(self) -> None:
        # 目录名与 frontmatter name 不同：生效名与来源标签都按 frontmatter 名。
        _write(self.user / "skills" / "foo" / "SKILL.md",
               "---\nname: create-agent\ndescription: 用户同名\n---\nU")
        skills, sources = plugins.build_skills([
            (self.user / "skills", "user"),
            (plugins.BUILTIN_SKILLS_DIR, "builtin"),
        ])
        winner = skills.get_skill("create-agent")
        self.assertEqual(winner.description, "用户同名")
        self.assertEqual(sources.get("create-agent"), "user")


class ProjectInstructionsTest(unittest.TestCase):
    def _patch(self, root: Path):
        return mock.patch.object(
            prompt_mod, "project_dirs",
            return_value={"root": root, "agents_md": root / "AGENTS.md"},
        )

    def test_injected_before_permission_mode(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / ".git").mkdir()
        _write(root / "AGENTS.md", "项目规则：只读验证")
        with self._patch(root):
            block = prompt_mod.project_instructions(8000)
            text = prompt_mod.instructions_for("read-only", [], block)
        self.assertIn("项目规则：只读验证", text)
        self.assertLess(text.index("项目规则"), text.index("<permission_mode>"))

    def test_cap_and_disabled(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / ".git").mkdir()
        _write(root / "AGENTS.md", "长" * 200)
        with self._patch(root):
            self.assertEqual(prompt_mod.project_instructions(0), "")
            capped = prompt_mod.project_instructions(40)
        self.assertIn("已截断", capped)
        self.assertLess(len(capped), 120)

    def test_missing_file_is_empty(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        with self._patch(root):
            self.assertEqual(prompt_mod.project_instructions(8000), "")


class SettingsKeysTest(unittest.TestCase):
    def test_project_defaults(self) -> None:
        settings = Settings({})
        self.assertTrue(settings.get("project.enabled"))
        self.assertEqual(settings.get("project.instructions_max_chars"), 8000)

    def test_user_skills_settings_validation_and_parse(self) -> None:
        settings = Settings({})
        self.assertTrue(settings.get("skills.user_enabled"))
        self.assertEqual(settings.get("skills.user_dirs"), "self")
        self.assertEqual(BY_PATH["skills.user_enabled"].apply, APPLY_RESTART)
        self.assertEqual(BY_PATH["skills.user_dirs"].apply, APPLY_RESTART)

        # 多目录解析：支持逗号与分号，展开 ~ 并按序去重。
        dirs = parse_skill_dirs("~/a/skills, ~/b/skills; ~/a/skills")
        self.assertEqual(dirs, (Path("~/a/skills").expanduser(), Path("~/b/skills").expanduser()))

        # 空串或纯分隔符拒绝，提示通过 skills.user_enabled 停用。
        with self.assertRaises(ValueError):
            settings.set("skills.user_dirs", " , ; ")

        # 配置文件非法值回落默认并记警告。
        loaded = Settings({"skills.user_dirs": "   "})
        self.assertEqual(loaded.get("skills.user_dirs"), "self")
        self.assertTrue(loaded.warnings)


class UserSkillPathsTest(unittest.TestCase):
    def test_disable_user_skills_skips_user_dirs_but_keeps_builtin(self) -> None:
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        user_dir = tmp / "user_skills"
        _write(user_dir / "custom-one" / "SKILL.md", "---\nname: custom-one\ndescription: 用户技能\n---\nU")
        settings = Settings({"skills.user_enabled": False, "skills.user_dirs": str(user_dir)})

        dirs = plugins.resolve_user_skill_dirs(settings, default_dirs=(user_dir,))
        self.assertEqual(dirs, ())
        discovery = plugins.discover_extensions(None, skills_user_dirs=dirs)
        self.assertNotIn("custom-one", discovery.skill_sources)
        self.assertEqual(discovery.skill_sources.get("grilling"), "builtin")

    def test_multiple_user_dirs_first_wins_and_overrides_builtin(self) -> None:
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        first = tmp / "first"
        second = tmp / "second"
        _write(first / "shared" / "SKILL.md", "---\nname: shared\ndescription: 首目录版本\n---\n1")
        _write(second / "shared" / "SKILL.md", "---\nname: shared\ndescription: 次目录版本\n---\n2")
        _write(second / "extra" / "SKILL.md", "---\nname: extra\ndescription: 仅次目录\n---\nE")
        settings = Settings({"skills.user_enabled": True, "skills.user_dirs": f"{first}, {second}"})

        dirs = plugins.resolve_user_skill_dirs(settings)
        self.assertEqual(dirs, (first, second))
        discovery = plugins.discover_extensions(None, skills_user_dirs=dirs)
        self.assertEqual(discovery.skills.get_skill("shared").description, "首目录版本")
        self.assertEqual(discovery.skills.get_skill("extra").description, "仅次目录")
        self.assertEqual(discovery.skill_sources.get("shared"), "user")
        self.assertEqual(discovery.skill_sources.get("extra"), "user")

    def test_default_dirs_override_preserved_when_setting_is_default(self) -> None:
        settings = Settings({})
        self.assertEqual(plugins.resolve_user_skill_dirs(settings, default_dirs=()), ())

    def test_create_skill_follows_configured_dir_and_rejects_when_disabled(self) -> None:
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        first = tmp / "first"
        second = tmp / "second"
        skill_md = "---\nname: my-skill\ndescription: 测试技能\n---\n正文"

        disabled = Settings({"skills.user_enabled": False, "skills.user_dirs": str(first)})
        _, create_disabled = plugins.make_create_tools(disabled)
        msg = create_disabled.entrypoint(name="my-skill", content=skill_md)
        self.assertIn("skills.user_enabled", msg)
        self.assertFalse((first / "my-skill" / "SKILL.md").exists())

        enabled = Settings({"skills.user_enabled": True, "skills.user_dirs": f"{first}, {second}"})
        _, create_enabled = plugins.make_create_tools(enabled)
        ok = create_enabled.entrypoint(name="my-skill", content=skill_md)
        self.assertIn("已创建 skill:my-skill", ok)
        self.assertTrue((first / "my-skill" / "SKILL.md").exists())
        self.assertFalse((second / "my-skill" / "SKILL.md").exists())

    def test_skills_command_reports_disabled_and_custom_dirs(self) -> None:
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        builtin = tmp / "builtin"
        _write(builtin / "beta" / "SKILL.md", "---\nname: beta\ndescription: 内置\n---\nB")
        skills, sources = plugins.build_skills([(builtin, "builtin")])

        state_off = SimpleNamespace(
            plugin_skills=skills, skill_sources=sources,
            settings=Settings({"skills.user_enabled": False}),
        )
        buf_off = io.StringIO()
        with contextlib.redirect_stdout(buf_off):
            self.assertTrue(handle_command(state_off, "/skills"))
        self.assertIn("用户级技能发现已关闭", buf_off.getvalue())

        state_custom = SimpleNamespace(
            plugin_skills=skills, skill_sources=sources,
            settings=Settings({"skills.user_dirs": "~/.aaa/skills, ~/.agents/skills"}),
        )
        buf_custom = io.StringIO()
        with contextlib.redirect_stdout(buf_custom):
            self.assertTrue(handle_command(state_custom, "/skills"))
        self.assertIn("~/.aaa/skills, ~/.agents/skills", buf_custom.getvalue())


class SkillsLabelTest(unittest.TestCase):
    def test_command_marks_sources(self) -> None:
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (tmp / "project_skills" / "alpha").mkdir(parents=True)
        (tmp / "project_skills" / "alpha" / "SKILL.md").write_text(
            "---\nname: alpha\ndescription: 项目技能\n---\nP", encoding="utf-8")
        (tmp / "builtin_skills" / "beta").mkdir(parents=True)
        (tmp / "builtin_skills" / "beta" / "SKILL.md").write_text(
            "---\nname: beta\ndescription: 内置技能\n---\nB", encoding="utf-8")
        skills, sources = plugins.build_skills([
            (tmp / "builtin_skills", "builtin"),
            (tmp / "project_skills", "project"),
        ])
        state = SimpleNamespace(plugin_skills=skills, skill_sources=sources)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertTrue(handle_command(state, "/skills"))
        output = buf.getvalue()
        self.assertIn("[项目]", output)
        self.assertIn("[内置]", output)

    def test_command_survives_malformed_frontmatter(self) -> None:
        # description 为列表、name 缺失时 /skills 不抛异常，照常列出。
        tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        d = tmp / "skills"
        (d / "weird").mkdir(parents=True)
        (d / "weird" / "SKILL.md").write_text(
            "---\ndescription:\n  - 第一行\n  - 第二行\n---\n正文", encoding="utf-8")
        skills, sources = plugins.build_skills([(d, "user")])
        state = SimpleNamespace(plugin_skills=skills, skill_sources=sources)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertTrue(handle_command(state, "/skills"))
        self.assertIn("weird", buf.getvalue())


class UnifiedDiscoveryTest(unittest.TestCase):
    def test_discover_extensions_gates_and_collects_all_kinds(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / ".git").mkdir()
        _write(root / ".aaa" / "commands" / "ship.md", "发布 $ARGUMENTS")
        _write(root / ".aaa" / "skills" / "brief" / "SKILL.md",
               "---\nname: brief\ndescription: 项目技能\n---\nP")
        _write(root / ".aaa" / "extensions" / "toy" / "extension.toml",
               '[mcp]\ncommand = "python toy.py"\n')
        _write(root / ".aaa" / "extensions" / "coded" / "extension.toml",
               '[extension]\nkind = "python"\n')
        _write(root / ".aaa" / "extensions" / "coded" / "extension.py", "def activate(ctx): ...\n")
        _write(root / ".aaa" / "animations" / "glow.py", "ANIMATION = None\n")

        empty_user = root / "empty_user"
        with mock.patch.object(plugins._base, "COMMANDS_DIR_DEFAULT", empty_user / "commands"), \
             mock.patch.object(plugins._base, "EXTENSIONS_DIR_DEFAULT", empty_user / "extensions"):
            untrusted = plugins.discover_extensions(plugins.project_dirs(root))
            self.assertEqual(list(untrusted.commands), ["ship"])
            # 项目技能受信任门控：未信任时 brief 不在来源映射（builtin/用户技能不受控）。
            self.assertNotIn("brief", untrusted.skill_sources)
            self.assertEqual(untrusted.mcp, [])
            self.assertEqual(untrusted.python, [])
            self.assertIsNone(untrusted.animations_dir)

            trusted = plugins.discover_extensions(plugins.project_dirs(root), trusted=frozenset({
                "skills", "extensions", "animations",
            }))
        self.assertEqual(trusted.skill_sources.get("brief"), "project")
        self.assertEqual([e.name for e in trusted.mcp], ["toy"])
        self.assertEqual([e.name for e in trusted.python], ["coded"])
        self.assertEqual(trusted.animations_dir, (root / ".aaa" / "animations").resolve())


if __name__ == "__main__":
    unittest.main()
