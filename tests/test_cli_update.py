"""`aaa update` 子命令：解析、来源分派与两条升级路径。"""

import io
import os
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from aaa.cli import update as upd
from aaa.cli.args import parse_args


def parse(argv):
    return parse_args("workspace-write", argv)


class ParseUpdateTest(unittest.TestCase):
    def test_first_positional_update(self):
        options = parse(["update"])
        self.assertTrue(options.update)
        self.assertIsNone(options.message)

    def test_message_is_not_update(self):
        options = parse(["hello"])
        self.assertFalse(options.update)
        self.assertEqual(options.message, "hello")

    def test_flags_after_update(self):
        self.assertTrue(parse(["update", "--trust-repo"]).update)


class ReceiptSourceTest(unittest.TestCase):
    def _write(self, root: Path, requirement: str) -> Path:
        tool_dir = root / "tools" / upd.PACKAGE
        tool_dir.mkdir(parents=True)
        (tool_dir / "uv-receipt.toml").write_text(
            f"[tool]\nrequirements = [{requirement}]\n", encoding="utf-8"
        )
        return root / "tools"

    def test_name_source(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(
                upd.receipt_source(self._write(root, '{ name = "amaterasu-agno-agent" }')),
                "name",
            )

    def test_url_source(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(
                upd.receipt_source(
                    self._write(root, '{ name = "amaterasu-agno-agent", url = "https://example/w.whl" }')
                ),
                "url",
            )

    def test_missing_receipt_is_unknown(self):
        with TemporaryDirectory() as tmp:
            self.assertIsNone(upd.receipt_source(Path(tmp)))


class DispatchTest(unittest.TestCase):
    def test_name_source_upgrades_via_uv(self):
        with mock.patch.object(upd, "find_uv", return_value="uv"), \
                mock.patch.object(upd, "install_source", return_value="name"), \
                mock.patch.object(upd, "upgrade_via_uv", return_value=0) as upgrade:
            self.assertEqual(upd.run_update(), 0)
        upgrade.assert_called_once_with("uv", mock.ANY)

    def test_url_source_reruns_installer(self):
        with mock.patch.object(upd, "find_uv", return_value="uv"), \
                mock.patch.object(upd, "install_source", return_value="url"), \
                mock.patch.object(upd, "run_installer", return_value=0) as installer, \
                mock.patch.object(upd, "upgrade_via_uv") as upgrade:
            self.assertEqual(upd.run_update(), 0)
        installer.assert_called_once_with()
        upgrade.assert_not_called()

    def test_missing_uv_reruns_installer(self):
        with mock.patch.object(upd, "find_uv", return_value=None), \
                mock.patch.object(upd, "run_installer", return_value=2) as installer:
            self.assertEqual(upd.run_update(), 2)
        installer.assert_called_once_with()


class StartupUpdateTest(unittest.TestCase):
    def test_update_runs_before_migration_check(self):
        from aaa.cli import app

        with (
            mock.patch.object(app, "run_update", return_value=2) as run_update,
            mock.patch.object(app, "legacy_layout_present", side_effect=AssertionError("升级前不应检查旧布局")),
            self.assertRaises(SystemExit) as caught,
        ):
            app.main(["update", "--mode", "json"])
        self.assertEqual(caught.exception.code, 2)
        run_update.assert_called_once_with()


class UpgradeViaUvTest(unittest.TestCase):
    def test_reports_version_bump(self):
        with mock.patch.object(upd.subprocess, "run", return_value=mock.Mock(returncode=0)) as run, \
                mock.patch.object(upd, "_post_install", return_value=0), \
                mock.patch.object(upd, "_package_version", return_value="0.1.1"):
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(upd.upgrade_via_uv("uv", "0.1.0"), 0)
        run.assert_called_once_with(["uv", "tool", "upgrade", upd.PACKAGE], stdin=mock.ANY)
        self.assertIn("0.1.1", out.getvalue())
        self.assertIn("重启 aaa", out.getvalue())

    def test_installed_program_must_finish_before_reporting_success(self):
        with TemporaryDirectory() as tmp:
            exe = Path(tmp) / ("aaa.exe" if os.name == "nt" else "aaa")
            for status in (0, 2):
                out = io.StringIO()
                with (
                    self.subTest(status=status),
                    mock.patch.object(upd.subprocess, "run", side_effect=[
                        mock.Mock(returncode=0), mock.Mock(stdout=tmp + "\n"), mock.Mock(returncode=status),
                    ]) as run,
                    mock.patch.object(upd, "_package_version", return_value="0.1.1"),
                    redirect_stdout(out),
                ):
                    self.assertEqual(upd.upgrade_via_uv("uv", "0.1.0"), status)
                    self.assertEqual("已从" in out.getvalue(), status == 0)
                    self.assertEqual(run.call_args, mock.call([str(exe), "--post-install"]))

    def test_already_latest(self):
        fake = mock.Mock(returncode=0)
        with mock.patch.object(upd.subprocess, "run", return_value=fake), \
                mock.patch.object(upd, "_post_install", return_value=0), \
                mock.patch.object(upd, "_package_version", return_value="0.1.1"):
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(upd.upgrade_via_uv("uv", "0.1.1"), 0)
        self.assertIn("已是最新", out.getvalue())

    def test_retry_same_version_with_unfinished_migration(self):
        out = io.StringIO()
        with (
            mock.patch.object(upd.subprocess, "run", return_value=mock.Mock(returncode=0)),
            mock.patch.object(upd, "_post_install", return_value=2),
            mock.patch.object(upd, "_package_version", return_value="0.1.1"),
            redirect_stdout(out),
        ):
            self.assertNotEqual(upd.upgrade_via_uv("uv", "0.1.1"), 0)
        self.assertNotIn("已是最新", out.getvalue())

    def test_uv_failure_reports_manual_command(self):
        fake = mock.Mock(returncode=3)
        with mock.patch.object(upd.subprocess, "run", return_value=fake), \
                mock.patch.object(upd, "_package_version", return_value="0.1.1"):
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(upd.upgrade_via_uv("uv", "0.1.1"), 1)
        self.assertIn("curl -fsSL", out.getvalue())
        self.assertNotIn("迁移", out.getvalue())


@unittest.skipUnless(os.name == "posix", "安装脚本仅支持 POSIX")
class InstallerTest(unittest.TestCase):
    def test_runs_downloaded_script(self):
        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b"#!/bin/sh\necho ok\n"

        fake = mock.Mock(returncode=0)
        with mock.patch.object(upd.urllib.request, "urlopen", return_value=Resp()) as open_, \
                mock.patch.object(upd.subprocess, "run", return_value=fake) as run:
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(upd.run_installer(), 0)
        open_.assert_called_once_with(upd.INSTALLER_URL, timeout=30)
        self.assertEqual(run.call_args[0][0][0], "sh")
        self.assertIn("升级完成", out.getvalue())
        self.assertNotIn("stdin", run.call_args.kwargs)

    def test_download_failure_reports_manual_command(self):
        with mock.patch.object(upd.urllib.request, "urlopen", side_effect=OSError("no net")):
            out = io.StringIO()
            with redirect_stdout(out):
                self.assertEqual(upd.run_installer(), 1)
        self.assertIn("curl -fsSL", out.getvalue())

    def test_script_failure(self):
        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b"#!/bin/sh\nexit 7\n"

        fake = mock.Mock(returncode=7)
        with mock.patch.object(upd.urllib.request, "urlopen", return_value=Resp()), \
                mock.patch.object(upd.subprocess, "run", return_value=fake):
            self.assertEqual(upd.run_installer(), 1)


class WindowsInstallerTest(unittest.TestCase):
    def test_downloads_and_runs_powershell_installer(self):
        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b"# install.ps1\nexit 0\n"

        fake = mock.Mock(returncode=0)
        out = io.StringIO()
        with (
            mock.patch.object(upd, "os", SimpleNamespace(name="nt")),
            mock.patch.object(upd.urllib.request, "urlopen", return_value=Resp()) as download,
            mock.patch.object(upd.shutil, "which", return_value="powershell.exe"),
            mock.patch.object(upd.subprocess, "run", return_value=fake) as run,
            redirect_stdout(out),
        ):
            self.assertEqual(upd.run_installer(), 0)
        download.assert_called_once_with(upd.WINDOWS_INSTALLER_URL, timeout=30)
        command = run.call_args[0][0]
        self.assertEqual(command[0], "powershell.exe")
        self.assertIn("-File", command)
        self.assertTrue(command[-1].endswith("install.ps1"))
        self.assertIn("升级完成", out.getvalue())
        self.assertNotIn("迁移", out.getvalue())

    def test_missing_powershell_reports_manual_command(self):
        class Resp:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b"# install.ps1\n"

        out = io.StringIO()
        with (
            mock.patch.object(upd, "os", SimpleNamespace(name="nt")),
            mock.patch.object(upd.urllib.request, "urlopen", return_value=Resp()),
            mock.patch.object(upd.shutil, "which", return_value=None),
            redirect_stdout(out),
        ):
            self.assertEqual(upd.run_installer(), 1)
        self.assertIn("install.ps1", out.getvalue())


if __name__ == "__main__":
    unittest.main()
