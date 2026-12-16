"""`aaa uninstall` 子命令与 `scripts/uninstall.sh`：解析、确认、清理范围与退出码。"""

import io
import os
import shutil
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from aaa.cli import uninstall as uni
from aaa.cli import update as upd
from aaa.cli.args import parse_args

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "uninstall.sh"
PS1_SCRIPT = ROOT / "scripts" / "uninstall.ps1"
PWSH = shutil.which("pwsh") or shutil.which("powershell")


def parse(argv):
    return parse_args("workspace-write", argv)


class ParseUninstallTest(unittest.TestCase):
    def test_first_positional_uninstall(self):
        options = parse(["uninstall"])
        self.assertTrue(options.uninstall)
        self.assertFalse(options.update)
        self.assertFalse(options.yes)
        self.assertIsNone(options.message)

    def test_yes_flags(self):
        for flag in ("-y", "--yes"):
            with self.subTest(flag=flag):
                options = parse(["uninstall", flag])
                self.assertTrue(options.uninstall)
                self.assertTrue(options.yes)

    def test_yes_requires_uninstall(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
            parse(["--yes"])
        self.assertEqual(caught.exception.code, 2)

    def test_uninstall_rejects_post_install(self):
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as caught:
            parse(["uninstall", "--post-install"])
        self.assertEqual(caught.exception.code, 2)


class StartupUninstallTest(unittest.TestCase):
    def test_uninstall_runs_before_migration_check(self):
        from aaa.cli import app

        with (
            mock.patch.object(app, "run_uninstall", return_value=2) as run_uninstall,
            mock.patch.object(
                app, "legacy_layout_present", side_effect=AssertionError("卸载前不应检查旧布局")
            ),
            self.assertRaises(SystemExit) as caught,
        ):
            app.main(["uninstall", "--yes"])
        self.assertEqual(caught.exception.code, 2)
        run_uninstall.assert_called_once_with(yes=True)


class UninstallBehaviorTest(unittest.TestCase):
    def _home(self, root: Path) -> Path:
        home = root / ".aaa"
        (home / "agent" / "agents" / "amaterasu" / "data").mkdir(parents=True)
        (home / "secret.yaml").write_text("token: x\n", encoding="utf-8")
        (home / "agent" / "agents" / "amaterasu" / "data" / "sessions.db").write_text("db")
        (home / "agent" / "agents" / "amaterasu" / ".hidden").write_text("hidden")
        return home

    def _cache(self, root: Path) -> Path:
        cache = root / "tmp" / "aaa-render"
        cache.mkdir(parents=True, exist_ok=True)
        (cache / "mermaid-1.png").write_text("png")
        return cache

    def test_removes_data_custom_roots_and_cache(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = self._home(root)
            cache = self._cache(root)
            memory = root / "memory-store"
            knowledge = root / "knowledge-store"
            memory.mkdir()
            (memory / "db").write_text("m")
            knowledge.mkdir()
            (knowledge / "db").write_text("k")
            (home / "agent" / "agents" / "amaterasu" / "config.toml").write_text(
                f'[memory]\ndata_root = "{memory.as_posix()}"\n\n[knowledge]\ndata_root = "{knowledge.as_posix()}"\n',
                encoding="utf-8",
            )
            out = io.StringIO()
            with (
                mock.patch.object(uni, "find_uv", return_value="uv"),
                mock.patch.object(uni, "_tool_installed", return_value=False),
                mock.patch.object(uni, "render_cache_dir", return_value=cache),
                redirect_stdout(out),
            ):
                self.assertEqual(uni.run_uninstall(yes=True, home=home), 0)
            self.assertFalse(home.exists())
            self.assertFalse(memory.exists())
            self.assertFalse(knowledge.exists())
            self.assertFalse(cache.exists())
            self.assertIn("aaa 已卸载", out.getvalue())

    def test_skips_unsafe_external_root(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = self._home(root)
            cache = self._cache(root)
            (home / "config.toml").write_text(
                f'[memory]\ndata_root = "{root.as_posix()}"\n', encoding="utf-8"
            )
            out, err = io.StringIO(), io.StringIO()
            with (
                mock.patch.object(uni, "find_uv", return_value="uv"),
                mock.patch.object(uni, "_tool_installed", return_value=False),
                mock.patch.object(uni, "render_cache_dir", return_value=cache),
                redirect_stdout(out),
                redirect_stderr(err),
            ):
                self.assertEqual(uni.run_uninstall(yes=True, home=home), 0)
            self.assertFalse(home.exists())
            self.assertTrue(root.exists())
            self.assertIn("跳过疑似不安全的配置目录", err.getvalue())

    def test_removes_configured_custom_engine_root(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = self._home(root)
            cache = self._cache(root)
            engine_root = root / "engine-store"
            engine_root.mkdir()
            (engine_root / "state.sqlite3").write_text("db")
            (home / "engine-client.toml").write_text(
                f'[engine]\nroot = "{engine_root.as_posix()}"\n', encoding="utf-8",
            )
            with (
                mock.patch.object(uni, "find_uv", return_value="uv"),
                mock.patch.object(uni, "_tool_installed", return_value=False),
                mock.patch.object(uni, "render_cache_dir", return_value=cache),
                mock.patch.object(uni, "shutdown_engine") as stop,
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(uni.run_uninstall(yes=True, home=home), 0)
            self.assertFalse(engine_root.exists())
            stop.assert_any_call(engine_root)
            self.assertFalse(home.exists())

    def test_removes_service_records_and_plugins_but_not_external_data(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = self._home(root)
            cache = self._cache(root)
            external = root / "external-service-data"
            external.mkdir()
            (external / "db").write_text("keep", encoding="utf-8")
            (home / "engine-client.toml").write_text(
                '[services.example]\nendpoint = "https://memory.example.test"\n'
                'auth = "bearer"\ntoken = "placeholder-token"\n',
                encoding="utf-8",
            )
            services = home / "memory_services"
            services.mkdir()
            (services / "local.py").write_text("def SERVICE(config): pass\n", encoding="utf-8")
            with (
                mock.patch.object(uni, "find_uv", return_value="uv"),
                mock.patch.object(uni, "_tool_installed", return_value=False),
                mock.patch.object(uni, "render_cache_dir", return_value=cache),
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(uni.run_uninstall(yes=True, home=home), 0)
            self.assertFalse(home.exists())
            self.assertTrue((external / "db").is_file())
            self.assertEqual((external / "db").read_text(encoding="utf-8"), "keep")

    def test_removes_symlinked_home(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            real = root / "real"
            (real / "data").mkdir(parents=True)
            (real / "data" / "x").write_text("x")
            link = root / ".aaa"
            link.symlink_to(real, target_is_directory=True)
            cache = self._cache(root)
            with (
                mock.patch.object(uni, "find_uv", return_value="uv"),
                mock.patch.object(uni, "_tool_installed", return_value=False),
                mock.patch.object(uni, "render_cache_dir", return_value=cache),
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(uni.run_uninstall(yes=True, home=link), 0)
            self.assertFalse(link.is_symlink())
            self.assertFalse(real.exists())

    def test_requires_yes_without_terminal(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = self._home(root)
            cache = self._cache(root)
            err = io.StringIO()
            with (
                mock.patch.object(uni, "find_uv", return_value="uv"),
                mock.patch.object(uni, "_tool_installed", return_value=False),
                mock.patch.object(uni, "render_cache_dir", return_value=cache),
                mock.patch.object(uni.sys.stdin, "isatty", return_value=False),
                redirect_stderr(err),
            ):
                self.assertEqual(uni.run_uninstall(yes=False, home=home), 2)
            self.assertTrue(home.exists())
            self.assertTrue(cache.exists())
            self.assertIn("--yes", err.getvalue())

    def test_cancel_keeps_everything(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = self._home(root)
            cache = self._cache(root)
            out = io.StringIO()
            with (
                mock.patch.object(uni, "find_uv", return_value="uv"),
                mock.patch.object(uni, "_tool_installed", return_value=False),
                mock.patch.object(uni, "render_cache_dir", return_value=cache),
                mock.patch.object(uni.sys.stdin, "isatty", return_value=True),
                mock.patch("builtins.input", return_value="n"),
                mock.patch.object(uni.subprocess, "run") as run,
                redirect_stdout(out),
            ):
                self.assertEqual(uni.run_uninstall(yes=False, home=home), 1)
            self.assertTrue(home.exists())
            self.assertTrue(cache.exists())
            run.assert_not_called()
            self.assertIn("已取消", out.getvalue())
            self.assertIn(str(home), out.getvalue())

    def test_confirm_yes_removes_everything(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = self._home(root)
            cache = self._cache(root)
            with (
                mock.patch.object(uni, "find_uv", return_value="uv"),
                mock.patch.object(uni, "_tool_installed", return_value=False),
                mock.patch.object(uni, "render_cache_dir", return_value=cache),
                mock.patch.object(uni.sys.stdin, "isatty", return_value=True),
                mock.patch("builtins.input", return_value="y"),
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(uni.run_uninstall(yes=False, home=home), 0)
            self.assertFalse(home.exists())
            self.assertFalse(cache.exists())

    def test_nothing_installed_is_noop(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = io.StringIO()
            with (
                mock.patch.object(uni, "find_uv", return_value=None),
                mock.patch.object(uni, "render_cache_dir", return_value=root / "cache"),
                redirect_stdout(out),
            ):
                self.assertEqual(uni.run_uninstall(yes=False, home=root / ".aaa"), 0)
            self.assertIn("无需卸载", out.getvalue())

    def test_uv_uninstall_failure_reports_nonzero(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = self._home(root)
            cache = root / "tmp" / "aaa-render"
            err = io.StringIO()
            with (
                mock.patch.object(uni, "find_uv", return_value="uv"),
                mock.patch.object(uni, "_tool_installed", return_value=True),
                mock.patch.object(uni, "_running_from_tool", return_value=False),
                mock.patch.object(uni, "render_cache_dir", return_value=cache),
                mock.patch.object(uni.subprocess, "run", return_value=mock.Mock(returncode=3)) as run,
                redirect_stdout(io.StringIO()),
                redirect_stderr(err),
            ):
                self.assertEqual(uni.run_uninstall(yes=True, home=home), 1)
            run.assert_called_once_with(["uv", "tool", "uninstall", upd.PACKAGE])
            self.assertFalse(home.exists())
            self.assertIn("uv tool uninstall amaterasu-agno-agent", err.getvalue())

    def test_uv_uninstall_success(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = self._home(root)
            cache = root / "tmp" / "aaa-render"
            with (
                mock.patch.object(uni, "find_uv", return_value="uv"),
                mock.patch.object(uni, "_tool_installed", return_value=True),
                mock.patch.object(uni, "_running_from_tool", return_value=False),
                mock.patch.object(uni, "render_cache_dir", return_value=cache),
                mock.patch.object(uni.subprocess, "run", return_value=mock.Mock(returncode=0)) as run,
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(uni.run_uninstall(yes=True, home=home), 0)
            run.assert_called_once_with(["uv", "tool", "uninstall", upd.PACKAGE])


@unittest.skipUnless(shutil.which("uv"), "需要真实 uv")
class RealUvUninstallTest(unittest.TestCase):
    def test_removes_uv_tool_install_and_data(self):
        from test_cli_update import write_wheel

        uv = shutil.which("uv")
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            wheels = root / "wheels"
            wheels.mkdir()
            write_wheel(wheels, "0.1.3")
            tools = root / "tools"
            bin_dir = root / "bin"
            bin_dir.mkdir()
            tmp_dir = root / "tmp"
            tmp_dir.mkdir()
            home = root / "home" / ".aaa"
            (home / "agent").mkdir(parents=True)
            (home / "secret.yaml").write_text("token: x\n")
            (home / "agent" / "state.json").write_text("{}")
            env = {
                "UV_NO_INDEX": "1",
                "UV_FIND_LINKS": str(wheels),
                "UV_TOOL_DIR": str(tools),
                "UV_TOOL_BIN_DIR": str(bin_dir),
                "UV_PYTHON": sys.executable,
            }
            with mock.patch.dict(os.environ, env):
                install = subprocess.run(
                    [uv, "tool", "install", f"{upd.PACKAGE}==0.1.3"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(install.returncode, 0, install.stderr)
                run_env = dict(os.environ)
                run_env.update(env)
                run_env["PYTHONPATH"] = str(ROOT / "src")
                run_env["AAA_BASE_HOME"] = str(home)
                run_env["TMPDIR"] = str(tmp_dir)
                result = subprocess.run(
                    [sys.executable, "-m", "aaa", "uninstall", "--yes"],
                    env=run_env,
                    capture_output=True,
                    text=True,
                    timeout=120,
                )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertFalse((tools / upd.PACKAGE).exists())
            self.assertFalse((bin_dir / ("aaa.exe" if os.name == "nt" else "aaa")).exists())
            self.assertFalse(home.exists())
            self.assertIn("aaa 已卸载", result.stdout)


@unittest.skipUnless(os.name == "posix", "卸载脚本仅支持 POSIX")
class UninstallScriptTest(unittest.TestCase):
    def _env(self, root: Path) -> dict:
        """只保留脚本需要的工具，确保找不到宿主机的 uv / aaa。"""
        bin_dir = root / "bin"
        bin_dir.mkdir()
        for name in ("dirname", "readlink", "rm", "grep"):
            source = shutil.which(name)
            if source:
                (bin_dir / name).symlink_to(source)
        tmp_dir = root / "tmp"
        tmp_dir.mkdir()
        return {
            "HOME": str(root / "home"),
            "TMPDIR": str(tmp_dir),
            "PATH": str(bin_dir),
        }

    def _prepare(self, root: Path) -> tuple:
        (root / "home" / ".aaa" / "agent").mkdir(parents=True)
        (root / "home" / ".aaa" / "secret.yaml").write_text("token: x\n")
        (root / "home" / ".aaa" / "agent" / "state.json").write_text("{}")
        cache = root / "tmp" / "aaa-render"
        cache.mkdir()
        (cache / "x.png").write_text("png")
        return root / "home" / ".aaa", cache

    def test_yes_removes_data_and_cache(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self._env(root)
            home, cache = self._prepare(root)
            result = subprocess.run(
                ["/bin/sh", str(SCRIPT), "--yes"],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertFalse(home.exists())
            self.assertFalse(cache.exists())
            self.assertIn("aaa 已卸载", result.stdout)

    def test_delegates_to_new_aaa_command(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self._env(root)
            home, cache = self._prepare(root)
            bindir = root / "home" / ".local" / "bin"
            bindir.mkdir(parents=True)
            log = root / "args.log"
            fake = bindir / "aaa"
            fake.write_text(
                "#!/bin/sh\n"
                "if [ \"$1\" = \"--help\" ]; then echo 'aaa uninstall'; exit 0; fi\n"
                f"printf '%s\\n' \"$@\" > '{log}'\n",
                encoding="utf-8",
            )
            fake.chmod(0o755)
            result = subprocess.run(
                ["/bin/sh", str(SCRIPT), "--yes"],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(log.read_text(encoding="utf-8").split(), ["uninstall", "--yes"])
            # 委托后由 aaa uninstall 自行清理，脚本不应提前删除。
            self.assertTrue(home.exists())
            self.assertTrue(cache.exists())

    def test_non_interactive_without_yes_refuses(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            env = self._env(root)
            home, cache = self._prepare(root)
            result = subprocess.run(
                ["/bin/sh", str(SCRIPT)],
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
                start_new_session=True,
            )
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertTrue(home.exists())
            self.assertTrue(cache.exists())
            self.assertIn("--yes", result.stderr)


@unittest.skipUnless(PWSH, "需要 PowerShell")
class UninstallPowerShellScriptTest(unittest.TestCase):
    def _env(self, root: Path) -> dict:
        """隔离 HOME、临时目录与 PATH，确保找不到宿主机的 uv / aaa。"""
        bin_dir = root / "bin"
        bin_dir.mkdir(exist_ok=True)
        tmp_dir = root / "tmp"
        tmp_dir.mkdir(exist_ok=True)
        appdata = root / "appdata"
        appdata.mkdir(exist_ok=True)
        env = dict(os.environ)
        env.update(
            {
                "HOME": str(root / "home"),
                "USERPROFILE": str(root / "home"),
                "LOCALAPPDATA": str(appdata),
                "TMPDIR": str(tmp_dir),
                "TEMP": str(tmp_dir),
                "TMP": str(tmp_dir),
                "PATH": str(bin_dir),
            }
        )
        env.pop("AAA_BASE_HOME", None)
        return env

    def _prepare(self, root: Path) -> tuple:
        home = root / "home" / ".aaa"
        (home / "agent").mkdir(parents=True)
        (home / "secret.yaml").write_text("token: x\n", encoding="utf-8")
        (home / "agent" / "state.json").write_text("{}", encoding="utf-8")
        cache = root / "tmp" / "aaa-render"
        cache.mkdir(parents=True, exist_ok=True)
        (cache / "x.png").write_text("png", encoding="utf-8")
        return home, cache

    def _run(self, root: Path, *args: str, stdin=subprocess.DEVNULL):
        return subprocess.run(
            [PWSH, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(PS1_SCRIPT), *args],
            env=self._env(root),
            stdin=stdin,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def test_yes_removes_data_and_cache(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, cache = self._prepare(root)
            result = self._run(root, "-Yes")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertFalse(home.exists())
            self.assertFalse(cache.exists())
            self.assertIn("aaa 已卸载", result.stdout)

    def test_non_interactive_without_yes_refuses(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, cache = self._prepare(root)
            result = self._run(root)
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertTrue(home.exists())
            self.assertTrue(cache.exists())
            self.assertIn("-Yes", result.stderr)

    @unittest.skipUnless(os.name == "posix", "用 POSIX 假 aaa 验证委托分支")
    def test_delegates_to_new_aaa_command(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            home, cache = self._prepare(root)
            bindir = root / "home" / ".local" / "bin"
            bindir.mkdir(parents=True)
            log = root / "args.log"
            fake = bindir / "aaa"
            fake.write_text(
                "#!/bin/sh\n"
                "if [ \"$1\" = \"--help\" ]; then echo 'aaa uninstall'; exit 0; fi\n"
                f"printf '%s\\n' \"$@\" > '{log}'\n",
                encoding="utf-8",
            )
            fake.chmod(0o755)
            result = self._run(root, "-Yes")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertEqual(log.read_text(encoding="utf-8").split(), ["uninstall", "--yes"])
            # 委托后由 aaa uninstall 自行清理，脚本不应提前删除。
            self.assertTrue(home.exists())
            self.assertTrue(cache.exists())


if __name__ == "__main__":
    unittest.main()
