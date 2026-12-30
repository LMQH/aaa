"""`/mcp` 命令：add / list / remove / test 与子命令分派。"""

import contextlib
import io
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from aaa import plugins
from aaa.cli.commands import handle_command
from aaa.cli.commands.extensions import _mcp_command
from aaa.plugins import McpExtension


def _state(exts=(), status=None):
    return SimpleNamespace(
        plugin_extensions=list(exts),
        mcp_status=status or {},
        settings=SimpleNamespace(get=lambda key: 5),
    )


def _ext(root: Path, name: str, *, enabled=True, source="user", command="uvx mcp-server-weather"):
    path = root / name
    path.mkdir(parents=True, exist_ok=True)
    (path / "extension.toml").write_text(f'[mcp]\ncommand = "{command}"\n', encoding="utf-8")
    return McpExtension(name=name, path=path, spec={"command": command}, enabled=enabled, source=source)


class McpAddTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="aaa-mcp-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        patcher = mock.patch.object(plugins._base, "EXTENSIONS_DIR_DEFAULT", self.tmp)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self, state, text):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            handled = handle_command(state, text)
        return handled, buf.getvalue()

    def test_add_writes_declaration(self) -> None:
        handled, out = self._run(_state(), "/mcp add weather uvx mcp-server-weather --port 9")
        self.assertTrue(handled)
        manifest = self.tmp / "weather" / "extension.toml"
        self.assertTrue(manifest.is_file())
        self.assertIn('[mcp]', manifest.read_text(encoding="utf-8"))
        self.assertIn('"uvx mcp-server-weather --port 9"', manifest.read_text(encoding="utf-8"))
        self.assertIn("重启生效", out)
        self.assertIn("输入 /restart 即可原地重启并保留当前对话", out)
        self.assertIn("/mcp test weather", out)

    def test_add_url_mode(self) -> None:
        self._run(_state(), "/mcp add remote --url https://example.com/mcp")
        text = (self.tmp / "remote" / "extension.toml").read_text(encoding="utf-8")
        self.assertIn('url = "https://example.com/mcp"', text)
        self.assertNotIn("command", text)

    def test_add_rejects_duplicate_and_bad_name(self) -> None:
        _ext(self.tmp, "weather")
        _, out = self._run(_state(), "/mcp add weather anything")
        self.assertIn("已存在", out)
        self.assertNotIn("/restart", out)
        _, out = self._run(_state(), "/mcp add ../escape anything")
        self.assertIn("未创建", out)
        self.assertNotIn("/restart", out)
        self.assertFalse((self.tmp / ".." / "escape").exists())

    def test_add_interactive_via_ask_value(self) -> None:
        answers = iter(["weather", "uvx mcp-server-weather"])
        with mock.patch("aaa.cli.commands.extensions._ask_value", lambda state, title: next(answers)):
            _, out = self._run(_state(), "/mcp add")
        self.assertTrue((self.tmp / "weather" / "extension.toml").is_file())
        self.assertIn("重启生效", out)


class McpRemoveTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="aaa-mcp-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        patcher = mock.patch.object(plugins._base, "EXTENSIONS_DIR_DEFAULT", self.tmp)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _run(self, state, text, confirm=True):
        buf = io.StringIO()
        with mock.patch("aaa.cli.commands.extensions._confirm", lambda state, title, **kw: confirm):
            with contextlib.redirect_stdout(buf):
                handled = handle_command(state, text)
        return handled, buf.getvalue()

    def test_remove_user_plugin_after_confirm(self) -> None:
        ext = _ext(self.tmp, "weather")
        handled, out = self._run(_state([ext]), "/mcp remove weather")
        self.assertTrue(handled)
        self.assertFalse(ext.path.exists())
        self.assertIn("已删除", out)
        self.assertIn("输入 /restart 即可原地重启并保留当前对话", out)

    def test_remove_cancel_keeps_directory(self) -> None:
        ext = _ext(self.tmp, "weather")
        _, out = self._run(_state([ext]), "/mcp remove weather", confirm=False)
        self.assertTrue(ext.path.exists())
        self.assertIn("已取消", out)
        self.assertNotIn("/restart", out)

    def test_remove_refuses_project_plugin(self) -> None:
        ext = _ext(self.tmp, "weather", source="project")
        _, out = self._run(_state([ext]), "/mcp remove weather")
        self.assertTrue(ext.path.exists())
        self.assertIn("项目级", out)
        self.assertNotIn("/restart", out)

    def test_remove_unknown_name(self) -> None:
        _, out = self._run(_state([_ext(self.tmp, "other")]), "/mcp remove nope")
        self.assertIn("没有名为 nope", out)


class McpListTest(unittest.TestCase):
    def _run(self, state):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            _mcp_command(state, "list")
        return buf.getvalue()

    def test_lists_names_status_and_target(self) -> None:
        weather_home = Path(tempfile.mkdtemp(prefix="aaa-mcp-cmd-"))
        remote_home = Path(tempfile.mkdtemp(prefix="aaa-mcp-cmd-"))
        self.addCleanup(shutil.rmtree, weather_home, ignore_errors=True)
        self.addCleanup(shutil.rmtree, remote_home, ignore_errors=True)
        exts = [
            _ext(weather_home, "weather", enabled=True),
            _ext(remote_home, "remote", enabled=False, command=""),
        ]
        exts[1].spec.clear()
        exts[1].spec["url"] = "https://example.com/mcp"
        out = self._run(_state(exts, {"weather": "已加载", "remote": "已停用"}))
        self.assertIn("weather", out)
        self.assertIn("已加载", out)
        self.assertIn("remote", out)
        self.assertIn("已停用", out)
        self.assertIn("https://example.com/mcp", out)

    def test_empty_state_shows_hint(self) -> None:
        out = self._run(_state())
        self.assertIn("没有发现 MCP 插件", out)
        self.assertIn("/mcp add", out)


class McpTestTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="aaa-mcp-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _run(self, state, text, probe):
        buf = io.StringIO()
        with mock.patch.object(plugins, "probe_mcp", probe):
            with contextlib.redirect_stdout(buf):
                handled = handle_command(state, text)
        return handled, buf.getvalue()

    def test_probe_success_reports_tool_count(self) -> None:
        ext = _ext(self.tmp, "weather")
        probe = mock.Mock(return_value=(True, "连接成功，发现 2 个工具"))
        handled, out = self._run(_state([ext]), "/mcp test weather", probe)
        self.assertTrue(handled)
        probe.assert_called_once()
        self.assertIs(probe.call_args[0][0], ext)
        self.assertIn("连接成功，发现 2 个工具", out)
        self.assertNotIn("/restart", out)

    def test_probe_failure_shows_reason(self) -> None:
        ext = _ext(self.tmp, "weather")
        probe = mock.Mock(return_value=(False, "连接失败：超时"))
        _, out = self._run(_state([ext]), "/mcp test weather", probe)
        self.assertIn("连接失败：超时", out)

    def test_disabled_plugin_notes_connectivity_only(self) -> None:
        ext = _ext(self.tmp, "weather", enabled=False)
        _, out = self._run(_state([ext]), "/mcp test weather", mock.Mock(return_value=(True, "ok")))
        self.assertIn("已停用，仅测连通性", out)

    def test_unknown_name(self) -> None:
        _, out = self._run(_state([_ext(self.tmp, "weather")]), "/mcp test nope", mock.Mock())
        self.assertIn("没有名为 nope", out)


class McpDispatchTest(unittest.TestCase):
    def test_unknown_subcommand_shows_usage(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            handled = handle_command(_state(), "/mcp frobnicate")
        self.assertTrue(handled)
        self.assertIn("未知子命令", out := buf.getvalue())
        self.assertIn("用法", out)

    def test_bare_mcp_is_list(self) -> None:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            handled = handle_command(_state(), "/mcp")
        self.assertTrue(handled)
        self.assertIn("没有发现 MCP 插件", buf.getvalue())


class AddMcpServerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="aaa-mcp-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        patcher = mock.patch.object(plugins._base, "EXTENSIONS_DIR_DEFAULT", self.tmp)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_written_declaration_is_discoverable(self) -> None:
        manifest = plugins.add_mcp_server("weather", command="uvx mcp-server-weather")
        found = plugins.discover_mcp([(self.tmp, "user")])
        self.assertEqual([e.name for e in found], ["weather"])
        self.assertEqual(found[0].spec["command"], "uvx mcp-server-weather")
        self.assertTrue(found[0].enabled)
        self.assertEqual(manifest, self.tmp / "weather" / "extension.toml")

    def test_escapes_quotes_and_backslash(self) -> None:
        plugins.add_mcp_server("tricky", command='C:\\bin\\srv "arg"')
        found = plugins.discover_mcp([(self.tmp, "user")])
        self.assertEqual(found[0].spec["command"], 'C:\\bin\\srv "arg"')

    def test_requires_command_or_url(self) -> None:
        with self.assertRaises(ValueError):
            plugins.add_mcp_server("empty")
