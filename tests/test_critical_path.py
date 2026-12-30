"""只做词法判断或调用测试替身，不向系统提交删除命令。"""

import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from aaa.boundary.dangerous_command import (
    dangerous_command,
    dangerous_powershell_script,
)
from aaa.boundary.policy import APPROVAL_POLICIES, MODES, judge, sandbox_policy
from aaa.runtime.actors import _guard


class CriticalPathTest(unittest.TestCase):
    posix = dict(cwd="/work/team/project", workspace="/work/team/project", home="/users/demo", windows=False)
    windows = dict(cwd=r"C:\work\project", home=r"C:\Users\demo", workspace=r"C:\work\project", windows=True)

    def test_direct_arguments_and_shell_expansion_are_distinct(self):
        for target in ("/", "/usr", "/tmp", "/users/demo", ".", "..", "/work/team", "build/..", "//foo/../"):
            for name in ("rm", "rmdir"):
                hit = dangerous_command([name, "ok", "--", target], **self.posix)
                self.assertEqual(hit.target, target)
        for target in ("*", "~", "./*", "$EMPTY/*", "$(pwd)", "out.txt", "./node_modules", "/tmp/a"):
            self.assertIsNone(dangerous_command(["rm", "-rf", target], **self.posix), target)
        for target in ("~", "$HOME", '"$PWD"', "*", "./*", "/work//team/project/*", "./**",
                       '"$DIR"/*', '"$DIR"/usr', "${DIR}/", '"$(pwd)"', "`pwd`", "x/../*"):
            hit = dangerous_command(["sudo", "env", "A=1", "bash", "-lc", "rm -fr " + target], **self.posix)
            self.assertIsNotNone(hit, target)
        for target in ("logs/*", "*.o", "'*'", '"./*"', r"\*", "'~'", "'$EMPTY'/*", "${X:?}/*",
                       '"${X:?set X}"/usr', "./build", "/tmp/build", "$HOME/file"):
            self.assertIsNone(dangerous_command(["sh", "-c", "rm -rf " + target], **self.posix), target)
        self.assertIsNone(dangerous_command(["sh", "-c", "rm $(pwd)"], **self.posix))

    def test_temp_root_is_not_a_blanket_exemption(self):
        with patch.dict("os.environ", TMPDIR="/var/tmp/local"):
            for path in ("/var/tmp/local", "$TMPDIR"):
                self.assertTrue(dangerous_command(["sh", "-c", "rm -rf " + path], **self.posix))
                self.assertIsNone(dangerous_command(["sh", "-c", "rm -rf " + path + "/a"], **self.posix))

    def test_windows_native_paths(self):
        for path in ("C:\\", r"D:\data", r"\\server\share", r"\\server\share\top", "\\\\?\\C:\\",
                     r"\\?\UNC\server\share", r"\\?\UNC\server\share\top", r"c:\WORK\PROJECT", r"C:\Users\demo"):
            self.assertTrue(dangerous_command(["cmd", "/c", "rd /s /q " + path], **self.windows), path)
            self.assertTrue(dangerous_powershell_script("x", parse=lambda _: [["Remove-Item", path]],
                                                        **self.windows), path)
        for path in (r"C:\work\project\build", r".\logs\*", r"\\server\share\a\b"):
            self.assertIsNone(dangerous_command(["cmd", "/c", "del /f " + path], **self.windows))
        self.assertTrue(dangerous_powershell_script("x", parse=lambda _: [["ri", "-Recurse", ".\\*"]],
                                                    **self.windows))

    def test_permissions_and_background(self):
        base = Path.cwd()
        for mode in MODES:
            for approval in APPROVAL_POLICIES:
                for name, args in (("delete_file", {"path": "."}), ("run_shell_command", {"args": ["rm", "."]})):
                    verdict, reason = judge(name, args, base, mode, approval=approval)
                    self.assertEqual(verdict, "deny" if approval == "never" else "confirm")
                    self.assertIn("关键路径", reason)
                self.assertEqual(judge("run_shell_command", {"args": ["rm", "-rf", "build"]}, base, mode,
                                       approval=approval)[0], "confirm" if approval == "hitl" else "allow")
            self.assertEqual(judge("run_shell_command", {"args": ["rm", "."], "background": True},
                                   base, mode)[0], "deny")

    def test_child_uses_assembled_base(self):
        base = Path.cwd() / "another"
        reasons, call = [], Mock()
        guard = _guard("run_shell_command", sandbox_policy("workspace-write", base), base, reasons)
        result = guard(call, {"args": ["rm", "-rf", str(base)]})
        self.assertIn("关键路径", result)
        call.assert_not_called()
        guard(call, {"args": ["rm", "-rf", "build"]})
        call.assert_called_once()

    def test_wrapper_options_and_colonless_posix_expansions(self):
        for cmd in (
            ["sudo", "-u", "root", "rm", "-rf", "/"],
            ["sudo", "--", "rm", "-rf", "/"],
            ["sudo", "-g", "wheel", "-C", "3", "-D", "/tmp", "-h", "localhost",
             "-p", "pw:", "-r", "role", "-t", "type", "-U", "other", "rm", "-rf", "/"],
            ["sudo", "-uroot", "rm", "-rf", "/"],
            ["sudo", "-Hu", "root", "rm", "-rf", "/"],
            ["env", "-u", "FOO", "rm", "-rf", "/"],
            ["env", "--unset=FOO", "--chdir=/tmp", "-0", "-v", "rm", "-rf", "/"],
            ["env", "-S", "rm -rf /"],
            ["env", "-iS", "rm -rf /"],
            ["env", "-0vS", "rm -rf /"],
            ["env", "-iSrm -rf /"],
            ["env", "-iu", "FOO", "rm", "-rf", "/"],
            ["env", "-iuFOO", "rm", "-rf", "/"],
            ["env", "-iC", "/tmp", "rm", "-rf", "/"],
            ["env", "-uS", "rm", "-rf", "/"],
            ["env", "--split-string=-u FOO rm -rf /"],
            ["command", "rm", "-rf", "/"],
            ["command", "-p", "--", "rm", "-rf", "/"],
            ["exec", "rm", "-rf", "/"],
            ["exec", "-a", "fake", "--", "rm", "-rf", "/"],
            ["sh", "-c", 'rm -rf "${DIR-}"/*'],
            ["sh", "-c", 'rm -rf "${DIR=}"/*'],
            ["sh", "-c", 'rm -rf "${DIR-}/"*'],
        ):
            self.assertIsNotNone(dangerous_command(cmd, **self.posix), cmd)

        self.assertIsNotNone(dangerous_command(["cmd", "/k", "rd /s /q C:\\"], **self.windows))

        for safe_cmd in (
            ["sh", "-c", 'rm -rf "${DIR:?}"/*'],
            ["sh", "-c", 'rm -rf "${DIR?}"/*'],
            ["sh", "-c", 'rm -rf "${HOME:-/tmp}"'],
            ["command", "-v", "rm"],
            ["sh", "-c", "command -v rm"],
            ["env", "-iS", "echo ok"],
            ["env", "-uS", "echo ok"],
            ["env", "-iS"],
        ):
            self.assertIsNone(dangerous_command(safe_cmd, **self.posix), safe_cmd)

        ws = Path("/work/team/project")
        verdict, reason = judge(
            "run_shell_command",
            {"args": ["sudo", "-u", "root", "rm", "-rf", "/"]},
            ws,
            "read-only",
            approval="on-request",
            sandbox_available=False,
        )
        self.assertEqual(verdict, "confirm")
        self.assertIn("关键路径", reason)
