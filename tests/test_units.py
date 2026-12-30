"""离线回归：全部不联网。假模型驱动真实 Agent 循环，其余测模块契约。

运行 `./tests/run.sh`；需要真实渠道时再跑 `./tests/run.sh e2e`。
"""

import contextlib
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import List
from unittest import mock

from agno.agent import Agent
from agno.compaction import Compaction
from agno.db.sqlite import SqliteDb
from agno.tools import Toolkit
from fixtures import FakeModel, text, tool_call
from prompt_toolkit.document import Document

from aaa import plugins
from aaa.boundary import dangerous_command as rules
from aaa.boundary.dangerous_command import (
    dangerous_command,
    dangerous_powershell_script,
)
from aaa.boundary.policy import (
    ALWAYS_ASK_TOOLS,
    APPROVAL_NEVER,
    APPROVAL_ON_REQUEST,
    JUDGE_ALLOW,
    JUDGE_CONFIRM,
    JUDGED_TOOLS,
    MODE_FULL,
    MODE_READ,
    MODE_WRITE,
    judge,
    sandbox_policy,
    signature,
    writable_roots,
)
from aaa.cli import usage_stats
from aaa.cli.commands import export as export_mod
from aaa.cli.commands import handle_command
from aaa.cli.commands import session as session_mod
from aaa.cli.commands.usage import _page, _pages
from aaa.cli.completer import SlashCompleter
from aaa.cli.run import approve_requirements, stream_continue, stream_run
from aaa.cli.state import AppState
from aaa.cli.ui import display_width
from aaa.config import settings as settings_mod
from aaa.config.loader import normalize_config
from aaa.config.settings import (
    APPLY_IMMEDIATE,
    BY_PATH,
    Settings,
    coerce,
    load_settings,
    save,
)
from aaa.context.params import compact_threshold, compaction_budget, history_runs
from aaa.model.catalog import Ambiguous, NotFound, from_config
from aaa.model.provider import parse_cost
from aaa.runtime import agent as agent_mod
from aaa.runtime.agent import tools_for_policy
from aaa.sessions import index
from aaa.sessions.query import list_sessions
from aaa.tools.assemble import build_tools, tool_names
from aaa.tools.builtin.powershell import PowerShellTools, find_powershell
from aaa.tools.builtin.processes import ProcessTools
from aaa.usage import ledger, report
from aaa.usage.cost import cost_of, multiplier


def output_of_usage(data) -> str:
    lines = _page("day", data, {}, 100, 40, data.end)
    return "\n".join("".join(text for _, text in line) for line in lines)


def tools_for_test(mode: str) -> list:
    return build_tools(policy=sandbox_policy(mode), confirm_tools=JUDGED_TOOLS)


def sample_config() -> dict:
    return normalize_config(
        {
            "version": 2,
            "default": {"provider": "a", "model": "m1"},
            "providers": {
                "a": {
                    "base_url": "https://a.example/v1",
                    "api_key": "sk-a",
                    "models": [{"id": "m1", "context_window": 1000}],
                },
                "b": {
                    "base_url": "https://b.example/v1",
                    "api_key": "sk-b",
                    "models": [
                        {"id": "m1", "context_window": 2000},
                        {"id": "m2", "context_window": 2000},
                        {"id": "m3", "context_window": 2000},
                    ],
                },
            },
        },
        Settings(),
    )


class CatalogTest(unittest.TestCase):
    def setUp(self) -> None:
        self.catalog = from_config(sample_config(), Settings())

    def test_resolve_three_outcomes(self) -> None:
        self.assertIsInstance(self.catalog.resolve("m1"), Ambiguous)
        self.assertEqual(self.catalog.resolve("b/m1").ref.provider, "b")
        self.assertEqual(self.catalog.resolve("m2").ref.provider, "b")
        self.assertIsInstance(self.catalog.resolve("nope"), NotFound)

    def test_scope_and_removed_auto_fallbacks(self) -> None:
        self.assertEqual(len(self.catalog.scope(["a/*"])), 1)
        self.assertEqual(len(self.catalog.scope(["*/m1"])), 2)
        self.assertEqual(len(self.catalog.scope([])), 4)
        self.assertFalse(hasattr(self.catalog, "fallbacks"))


class BoundaryTest(unittest.TestCase):
    def test_unified_tool_surface_across_all_modes(self) -> None:
        read_only = set(tool_names(tools_for_test(MODE_READ)))
        write = set(tool_names(tools_for_test(MODE_WRITE)))
        full = set(tool_names(tools_for_test(MODE_FULL)))

        self.assertEqual(read_only, write)
        self.assertEqual(write, full)
        for name in ("grep", "find", "write_file", "edit_file", "move_file", "delete_file", "run_shell_command", "job_output"):
            self.assertIn(name, read_only)

    def test_which_tools_pause_for_judgement(self) -> None:
        """统一工具面下三档均对写类与命令类挂调用前暂停，由双轴 judge 判定；读类永不暂停。"""
        wants = {"write_file", "edit_file", "move_file", "delete_file", "run_shell_command"}
        if find_powershell() is not None:
            wants.add("run_powershell")
        for mode in (MODE_READ, MODE_WRITE, MODE_FULL):
            pausing = set()
            for tool in tools_for_policy(sandbox_policy(mode), Settings()):
                for name, function in (getattr(tool, "functions", None) or {}).items():
                    if getattr(function, "requires_confirmation", False):
                        pausing.add(name)
            self.assertEqual(pausing, wants, mode)

    def test_assembling_tools_tells_the_rules_which_powershell_exists(self) -> None:
        # 危险清单解析脚本用的可执行文件，必须是装配出来的那个（pwsh 或 powershell）。
        with mock.patch.object(agent_mod, "find_powershell", lambda: "/opt/WindowsPowerShell/powershell"):
            tools_for_policy(sandbox_policy(MODE_WRITE), Settings())
            self.assertEqual(rules._powershell, "/opt/WindowsPowerShell/powershell")
        with mock.patch.object(agent_mod, "find_powershell", lambda: None):
            tools_for_policy(sandbox_policy(MODE_READ), Settings())
            self.assertIsNone(rules._powershell)
        tools_for_policy(sandbox_policy(MODE_WRITE), Settings())  # 回到本机的真实情况


class PolicyTest(unittest.TestCase):
    def test_sandbox_policy_declarations(self) -> None:
        base = Path(tempfile.mkdtemp(prefix="aaa-policy-")).resolve()
        self.addCleanup(shutil.rmtree, base, ignore_errors=True)
        read = sandbox_policy(MODE_READ, base)
        self.assertEqual(read.mode, MODE_READ)
        self.assertEqual(read.writable_roots, ())

        write = sandbox_policy(MODE_WRITE, base)
        self.assertIn(base, write.writable_roots)
        self.assertEqual({p.name for p in write.readonly_subpaths}, {".git", ".agents", ".aws", ".aaa"})

        full = sandbox_policy(MODE_FULL, base)
        self.assertEqual(full.mode, MODE_FULL)

        with self.assertRaises(KeyError):
            sandbox_policy("nope", base)

    def test_writable_roots(self) -> None:
        base = Path(tempfile.mkdtemp(prefix="aaa-roots-")).resolve()
        self.addCleanup(shutil.rmtree, base, ignore_errors=True)
        roots = writable_roots(base)
        for expected in (base, Path("/tmp").resolve(), Path(tempfile.gettempdir()).resolve()):
            self.assertIn(expected, roots)

    def test_signature_is_key_order_independent(self) -> None:
        self.assertEqual(
            signature("run_shell_command", {"args": ["ls"], "tail": 100}),
            signature("run_shell_command", {"tail": 100, "args": ["ls"]}),
        )
        self.assertNotEqual(signature("tool", {"a": 1}), signature("tool", {"a": 2}))


FORCED = "r" + "m"


class DangerousCommandTest(unittest.TestCase):
    """危险清单：POSIX 只有 rm 带 force 一条实质规则，其余是穿透检查。"""

    def _hits(self, argv) -> bool:
        return dangerous_command(argv) is not None

    def test_rm_needs_force_option(self) -> None:
        self.assertFalse(self._hits([FORCED, "file"]))
        self.assertFalse(self._hits([FORCED, "-r", "dir"]))
        for flag in ("-f", "-rf", "-fr", "--force"):
            self.assertTrue(self._hits([FORCED, flag, "x"]), flag)
        self.assertFalse(self._hits([FORCED, "--", "-f"]))  # -- 之后是操作数
        self.assertTrue(self._hits(["/bin/" + FORCED, "-f", "x"]))  # 按路径末段识别
        self.assertFalse(self._hits(["rmdir", "-f", "x"]))

    def test_wrappers_cannot_hide_a_forced_rm(self) -> None:
        for argv in (
            ["sudo", FORCED, "-f", "x"],
            ["sudo", "sudo", FORCED, "-f", "x"],
            ["env", "FOO=1", FORCED, "-f", "x"],
            ["env", "-i", FORCED, "-f", "x"],
            ["env", "--", FORCED, "-f", "x"],
            ["trap", FORCED + " -f x", "INT"],
            ["trap", "--", FORCED + " -f x", "INT"],
        ):
            self.assertTrue(self._hits(argv), argv)
        self.assertFalse(self._hits(["sudo", "ls"]))
        self.assertFalse(self._hits(["env", FORCED, "x"]))
        self.assertFalse(self._hits(["trap", "-l"]))

    def test_shell_scripts_are_parsed_for_literal_commands(self) -> None:
        for argv in (
            ["sh", "-c", "cd /tmp && " + FORCED + " -rf build"],
            ["bash", "-lc", "for f in a b; do " + FORCED + " -f $f; done"],
            ["zsh", "-c", FORCED + " -f x"],
            ["sh", "-c", "ls | " + FORCED + " -fr x"],
            ["sh", "-c", FORCED + " -f 'a b'"],
            ["sh", "-c", FORCED + ' -f "a b"'],
            ["sh", "-c", FORCED + " -f $HOME/x"],  # 动态参数被跳过，命令名与 -f 仍在
            ["sh", "-c", "sudo " + FORCED + " -f /"],
            ["sh", "-c", "trap '" + FORCED + " -f x' INT"],
        ):
            self.assertTrue(self._hits(argv), argv)

    def test_shell_script_is_found_whatever_surrounds_the_c_option(self) -> None:
        """`-c` 的意思是第一个非选项参数是命令串：解释器可以按路径调用，前后可以有别的选项，
        脚本之后可以带 `$0`、`$1`…——这些都是同一个动作，不能因为写法不同就放行。"""
        script = FORCED + " -f x"
        for argv in (
            ["/bin/sh", "-c", script],
            ["/bin/bash", "-lc", script],
            ["sh", "-x", "-c", script],
            ["sh", "-xc", script],
            ["bash", "-ec", script],
            ["bash", "--norc", "-c", script],
            ["bash", "-o", "pipefail", "-c", script],
            ["zsh", "-f", "-c", script],
            ["sh", "-c", script, "sh"],
            ["bash", "-c", script, "bash", "--", "arg"],
            ["sudo", "sh", "-x", "-c", script],
        ):
            self.assertTrue(self._hits(argv), argv)
        for argv in (
            ["sh", "--", "-c", script],  # `--` 之后的 `-c` 是脚本文件名，不是选项
            ["bash", "-o", "-c", script],  # `-c` 是 `-o` 的值，是无效选项，脚本不会执行
            ["bash", "--rcfile", "-c", script],  # 没有 `-c` 选项，后面的参数按脚本文件执行
            ["sh", "script.sh"],  # 执行的是脚本文件，内容不在 argv 里
            ["cat", "-c", script],  # 不是 shell 解释器
            ["echo", "-c", script],
        ):
            self.assertFalse(self._hits(argv), argv)

    def test_harmless_or_unparseable_shell_scripts_do_not_trigger(self) -> None:
        for argv in (
            ["sh", "-c", "echo hi"],
            ["sh", "-x", "-c", "echo hi"],
            ["sh", "-c", FORCED + " x"],
            ["sh", "-c", "echo '" + FORCED + " -f x'"],  # 危险文本只是 echo 的参数
            ["sh", "-c", FORCED + " -f; &&"],  # 语法错误不触发
            ["sh", "-c", "$CMD " + FORCED + " -f"],  # 命令名是变量，整条放弃
        ):
            self.assertFalse(self._hits(argv), argv)

    def test_everything_else_is_not_dangerous(self) -> None:
        for argv in (
            ["python3", "-c", "print(1)"],
            ["git", "commit", "-m", "fix bug"],
            ["cat", "/etc/passwd"],
            ["./script.sh"],
            ["bash", "./build.sh"],
            ["echo", "a | b; c && d"],
        ):
            self.assertFalse(self._hits(argv), argv)

    def test_powershell_rules(self) -> None:
        def hits(commands):
            return dangerous_powershell_script("x", parse=lambda _: commands) is not None

        self.assertTrue(hits([["Remove-Item", "-Force", "x"]]))
        self.assertTrue(hits([["ri", "x", "-Force:$true"]]))
        self.assertTrue(hits([["Remove-Item", "-Recurse", "-Force", "dir"]]))
        self.assertTrue(hits([["Get-ChildItem", "x"], ["del", "-Force", "y"]]))
        self.assertTrue(hits([["Start-Process", "https://example.com"]]))
        self.assertFalse(hits([["rm", "-r", "x"]]))
        self.assertFalse(hits([["Get-ChildItem", "x"], ["Remove-Item", "y"]]))
        self.assertFalse(hits([["Write-Output", "hello"]]))
        # 解析不了、或脚本含管道（不逐条判定）时不触发。
        self.assertIsNone(dangerous_powershell_script("x", parse=lambda _: None))
        self.assertIsNone(dangerous_powershell_script("a | b", parse=lambda _: [["Remove-Item", "-Force", "x"]]))

    def test_powershell_rules_use_the_executable_the_host_assembled(self) -> None:
        seen = []
        with mock.patch.object(rules, "_powershell_script_commands", lambda text, executable: seen.append(executable)):
            rules.set_powershell_executable("/opt/WindowsPowerShell/powershell")
            self.assertIsNone(rules.dangerous_powershell_script("Remove-Item -Force x"))
            rules.set_powershell_executable(None)
            self.assertIsNone(rules.dangerous_powershell_script("Remove-Item -Force x"))
        self.assertEqual(seen, ["/opt/WindowsPowerShell/powershell"])

    @unittest.skipUnless(os.name == "posix", "替身解析器使用 POSIX shell")
    def test_powershell_parser_runs_the_selected_executable(self) -> None:
        # 跑真实子进程，只替换 Windows 解析器；测试不执行传入的 PowerShell 脚本。
        with tempfile.TemporaryDirectory() as directory:
            executable = Path(directory) / "host-selected" / "powershell"
            executable.parent.mkdir()
            executable.write_text(
                '#!/bin/sh\n'
                'IFS= read -r line\n'
                '[ "$line" = "Remove-Item -Force fixture.txt" ] || exit 1\n'
                'printf \'[["Remove-Item","-Force","fixture.txt"]]\\n\'\n',
                encoding="utf-8",
            )
            executable.chmod(0o700)
            with mock.patch.object(rules, "_powershell", str(executable)), mock.patch.dict(os.environ, PATH=directory):
                reason = dangerous_powershell_script("Remove-Item -Force fixture.txt\n")
        self.assertEqual(reason, rules.WINDOWS_DANGEROUS)


class ApprovalTest(unittest.TestCase):
    """拦截规则：只拦危险动作与改动可写范围之外；需要拦截的每次都问，只给批准或中止。"""

    class FakeRequirement:
        def __init__(self, name, args):
            self.tool_execution = type("Tool", (), {"tool_name": name, "tool_args": args})()
            self.outcome = None

        def confirm(self):
            self.outcome = "confirmed"

        def reject(self, reason):
            self.outcome = f"rejected:{reason}"

    class FakeEmitter:
        def __init__(self, answer):
            self.answer, self.asked = answer, []

        def event(self, kind, **data):
            pass

        def ask_approval(self, name, args, description=None, allow_always=True, mandatory=False):
            self.asked.append((name, args, description, allow_always, mandatory))
            return self.answer

    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="aaa-judge-")).resolve()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        # 「可写范围之外」要放在系统临时目录之外：工作区、/tmp 与系统临时目录本来就可写。
        self.outside = Path.home() / ".aaa-judge-outside.txt"
        self.addCleanup(lambda: self.outside.unlink(missing_ok=True))

    def test_judge_never_intercepts_reads(self) -> None:
        for name, args in (("read_file", {"path": "/etc/passwd"}), ("list_files", {"directory": "/etc"}),
                           ("grep", {"path": "/etc"}), ("find", {"path": "/etc"}),
                           ("read_file", {"path": ".git/config"})):
            self.assertEqual(judge(name, args, self.root)[0], JUDGE_ALLOW, (name, args))

    def test_judge_writes_by_writable_roots(self) -> None:
        allowed = (
            ("write_file", {"path": "a.txt"}),
            ("edit_file", {"path": "a.txt", "old_str": "a", "new_str": "b"}),
            ("move_file", {"src": "a", "dst": "b"}),
            ("write_file", {"path": str(Path(tempfile.gettempdir()) / "aaa-judge.txt")}),
        )
        for name, args in allowed:
            self.assertEqual(judge(name, args, self.root)[0], JUDGE_ALLOW, (name, args))

        intercepted = (
            ("write_file", {"path": str(self.outside)}),
            ("edit_file", {"path": str(self.outside), "old_str": "a", "new_str": "b"}),
            ("move_file", {"src": "a", "dst": str(self.outside)}),
            ("move_file", {"src": str(self.outside), "dst": "a"}),
            ("write_file", {"path": ".git/config"}),
            ("write_file", {"path": str(self.root / ".agents" / "x")}),
            ("write_file", {"path": str(self.root / ".aws" / "credentials")}),
        )
        for name, args in intercepted:
            self.assertEqual(judge(name, args, self.root)[0], JUDGE_CONFIRM, (name, args))
        # 理由点名越界的路径。
        self.assertIn(str(self.outside), judge("write_file", {"path": str(self.outside)}, self.root)[1])

    def test_judge_full_access_does_not_intercept_writes(self) -> None:
        self.assertEqual(judge("write_file", {"path": str(self.outside)}, self.root, MODE_FULL)[0], JUDGE_ALLOW)
        self.assertEqual(judge("write_file", {"path": ".git/config"}, self.root, MODE_FULL)[0], JUDGE_ALLOW)

    def test_judge_commands_only_by_danger_list(self) -> None:
        for argv in (["git", "commit", "-m", "fix bug"], ["cat", "/etc/passwd"], ["./script.sh"],
                     ["python3", "-c", "print(1)"], [FORCED, "plain.txt"]):
            self.assertEqual(judge("run_shell_command", {"args": argv}, self.root)[0], JUDGE_ALLOW, argv)
        for argv in ([FORCED, "-f", "x"], ["sudo", FORCED, "-rf", "/"], ["sh", "-c", FORCED + " -f x"],
                     ["sh", "-xc", FORCED + " -f x"], ["/bin/sh", "-c", FORCED + " -f x", "sh"]):
            verdict, reason = judge("run_shell_command", {"args": argv}, self.root)
            self.assertEqual(verdict, JUDGE_CONFIRM, argv)
            self.assertIn("强制删除", reason)
        # 同一条危险命令在完全访问档照样要拦。
        self.assertEqual(judge("run_shell_command", {"args": [FORCED, "-f", "x"]}, self.root, MODE_FULL)[0], JUDGE_CONFIRM)

    def test_judge_powershell_and_unknown_tools(self) -> None:
        # PowerShell 命令只在能解析出危险命令时才拦；解析不了（如本机没有 PowerShell）不触发。
        self.assertEqual(judge("run_powershell", {"command": "Get-ChildItem"}, self.root)[0], JUDGE_ALLOW)
        # 没有判定规则的工具按需要拦截处理，交给通用的确认流程。
        self.assertEqual(judge("some_mcp_tool", {}, self.root)[0], JUDGE_CONFIRM)

    def _approve(self, requirements, emitter, mode=MODE_WRITE, **kwargs):
        return approve_requirements(requirements, kwargs.pop("approved", set()), emitter,
                                   judge_base=self.root, judge_mode=mode, **kwargs)

    def test_actions_that_need_no_interception_run_without_asking(self) -> None:
        emitter = self.FakeEmitter(False)
        for name, args in (
            ("run_shell_command", {"args": ["git", "commit", "-m", "fix bug"]}),
            ("run_shell_command", {"args": [FORCED, "plain.txt"]}),
            ("run_shell_command", {"args": ["cat", "/etc/passwd"]}),
            ("write_file", {"path": "a.txt", "content": "x"}),
            ("move_file", {"src": "a.txt", "dst": "b.txt"}),
        ):
            requirement = self.FakeRequirement(name, args)
            self.assertIsNone(self._approve([requirement], emitter))
            self.assertEqual(requirement.outcome, "confirmed", (name, args))
        self.assertEqual(emitter.asked, [])

    def test_intercepted_actions_ask_every_time_and_are_mandatory(self) -> None:
        emitter = self.FakeEmitter("always")  # 用户每次都选「本会话总是允许」
        approved, allows = set(), set()
        argv = {"args": [FORCED, "-f", "x"]}
        first, second = self.FakeRequirement("run_shell_command", argv), self.FakeRequirement("run_shell_command", argv)
        self.assertIsNone(self._approve([first, second], emitter, approved=approved, tool_allows=allows))
        self.assertEqual([first.outcome, second.outcome], ["confirmed", "confirmed"])
        # 同一条命令第二次仍然问；不进审批缓存，也不进会话放行集。
        self.assertEqual(len(emitter.asked), 2)
        self.assertEqual(approved, set())
        self.assertEqual(allows, set())

        write = self.FakeRequirement("write_file", {"path": str(self.outside), "content": "x"})
        self._approve([write], emitter, approved=approved, tool_allows=allows)
        self.assertEqual(len(emitter.asked), 3)
        name, args, description, allow_always, mandatory = emitter.asked[2]
        self.assertEqual(name, "write_file")
        self.assertIn("可写范围之外", description)
        self.assertFalse(allow_always)  # 不提供「本会话总是允许」
        self.assertTrue(mandatory)  # 必问，不受非交互放行开关影响
        self.assertEqual(approved, set())
        self.assertEqual(allows, set())

    def test_rejection_keeps_asking_the_rest_of_the_batch(self) -> None:
        emitter = self.FakeEmitter(False)
        dangerous = self.FakeRequirement("run_shell_command", {"args": [FORCED, "-f", "x"]})
        outside_write = self.FakeRequirement("write_file", {"path": str(self.outside), "content": "x"})
        self._approve([dangerous, outside_write], emitter)
        self.assertEqual(dangerous.outcome, "rejected:用户拒绝")
        # 拒绝只废这一条：同批其余要求照常询问，用户同样拒绝。
        self.assertEqual(outside_write.outcome, "rejected:用户拒绝")
        self.assertEqual(len(emitter.asked), 2)

    def test_full_access_dangerous_commands_follow_approval_axis(self) -> None:
        emitter = self.FakeEmitter(False)
        dangerous = self.FakeRequirement("run_shell_command", {"args": [FORCED, "-f", "x"]})
        # 永不询问档（never）：全权限下危险命令同样直接拒绝并回填模型，不询问、不中止。
        self.assertIsNone(self._approve([dangerous], emitter, mode=MODE_FULL, approval=APPROVAL_NEVER))
        self.assertEqual(emitter.asked, [])
        self.assertIn("强制删除", dangerous.outcome)

        # 越界才问档（on-request）：询问一次，拒绝只废这次调用。
        dangerous_ask = self.FakeRequirement("run_shell_command", {"args": [FORCED, "-f", "x"]})
        self._approve([dangerous_ask], emitter, mode=MODE_FULL, approval=APPROVAL_ON_REQUEST)
        self.assertEqual(dangerous_ask.outcome, "rejected:用户拒绝")
        self.assertEqual(len(emitter.asked), 1)

        emitter.asked.clear()
        plain = self.FakeRequirement("run_shell_command", {"args": ["git", "status"]})
        self._approve([plain], emitter, mode=MODE_FULL)
        self.assertEqual(plain.outcome, "confirmed")
        self.assertEqual(emitter.asked, [])


class ToolsTest(unittest.TestCase):
    def test_grep_registered_without_legacy_search(self) -> None:
        for mode in (MODE_READ, MODE_WRITE, MODE_FULL):
            names = set(tool_names(tools_for_test(mode)))
            self.assertIn("grep", names)
            self.assertNotIn("search_content", names)

    def test_powershell_registered_only_when_available(self) -> None:
        names = set(tool_names(tools_for_test(MODE_WRITE)))
        self.assertEqual("run_powershell" in names, find_powershell() is not None)
        self.assertIsNone(find_powershell("/nonexistent/powershell"))

    @unittest.skipIf(os.name == "nt", "用 /bin/echo 验证参数传递，Windows 上没有等价的可执行文件")
    def test_powershell_passes_command_as_arguments(self) -> None:
        output = PowerShellTools(executable="/bin/echo").run_powershell("Write-Output hi")
        for flag in ("-NoProfile", "-NonInteractive", "-Command", "Write-Output hi"):
            self.assertIn(flag, output)


def _process_alive(pid: int) -> bool:
    """进程是否还活着；只用系统自带工具，避免引入依赖。"""
    if os.name == "nt":
        result = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True
        )
        return str(pid) in result.stdout
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class ShellJobTest(unittest.TestCase):
    def setUp(self) -> None:
        self.work = Path(tempfile.mkdtemp(prefix="aaa-jobs-"))
        self.addCleanup(shutil.rmtree, self.work, ignore_errors=True)
        self.tools = ProcessTools(base_dir=self.work)

    def tearDown(self) -> None:
        for job in list(self.tools._jobs.values()):
            if job.process.poll() is None:
                self.tools.job_kill(job.id)
            job.process.wait(timeout=5)
            if job.tree is not None:
                job.tree.close()
        self.tools._jobs.clear()

    def _job_id(self, text_value: str) -> str:
        match = re.search(r"job ([0-9a-f]{8}) started", text_value)
        self.assertIsNotNone(match, text_value)
        return match.group(1)

    def _wait_finished(self, job_id: str, timeout: float = 10.0) -> str:
        deadline = time.time() + timeout
        while time.time() < deadline:
            output = self.tools.job_output(job_id)
            if "finished" in output:
                return output
            time.sleep(0.1)
        self.fail(f"job {job_id} 未结束")

    def _long_command(self, seconds: int = 30) -> List[str]:
        return [sys.executable, "-c", f"import time; time.sleep({seconds})"]

    def test_background_job_reports_output_and_exit(self) -> None:
        job_id = self._job_id(
            self.tools.run_shell_command(
                [sys.executable, "-c", "print('job-ok')"], background=True
            )
        )
        output = self._wait_finished(job_id)
        self.assertIn("exit 0", output)
        self.assertIn("job-ok", output)

        bad = self._job_id(
            self.tools.run_shell_command(
                [
                    sys.executable,
                    "-c",
                    "import sys; sys.stderr.write('bad\\n'); sys.exit(3)",
                ],
                background=True,
            )
        )
        self.assertIn("exit 3", self._wait_finished(bad))

    def test_kill_and_illegal_id(self) -> None:
        job_id = self._job_id(self.tools.run_shell_command(self._long_command(), background=True))
        self.assertIn("running", self.tools.job_output(job_id))
        self.assertIn("已终止", self.tools.job_kill(job_id))
        self.assertIn("finished", self._wait_finished(job_id))
        self.assertIn("未知 job id", self.tools.job_output("../etc"))

    def test_job_state_stays_in_process(self) -> None:
        job_id = self._job_id(self.tools.run_shell_command(self._long_command(), background=True))
        self.assertIn("running", self.tools.job_output(job_id))
        # 后台任务不落盘：工作目录里没有 jobs/、meta.json、output.log。
        self.assertEqual(list(self.work.iterdir()), [])
        self.assertIn("已终止", self.tools.job_kill(job_id))

    def test_job_kill_reaps_descendants(self) -> None:
        """杀 job 必须带走它拉起的子进程：POSIX 靠进程组，Windows 靠 Job Object。"""
        pid_file = self.work / "child.pid"
        code = (
            "import subprocess, sys, time\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
            f"open({str(pid_file)!r}, 'w').write(str(child.pid))\n"
            "time.sleep(120)\n"
        )
        job_id = self._job_id(
            self.tools.run_shell_command([sys.executable, "-c", code], background=True)
        )
        deadline = time.time() + 10
        while time.time() < deadline and not pid_file.exists():
            time.sleep(0.05)
        self.assertTrue(pid_file.exists(), "子进程没起来")
        child = int(pid_file.read_text())
        self.assertTrue(_process_alive(child))
        self.assertIn("已终止", self.tools.job_kill(job_id))
        self.assertIn("finished", self._wait_finished(job_id))
        deadline = time.time() + 10
        while time.time() < deadline and _process_alive(child):
            time.sleep(0.05)
        self.assertFalse(_process_alive(child), f"子进程 {child} 仍活着")


class SessionIndexTest(unittest.TestCase):
    def setUp(self) -> None:
        self.db = Path(tempfile.mkdtemp(prefix="aaa-idx-")) / "sessions.db"
        self.addCleanup(shutil.rmtree, self.db.parent, ignore_errors=True)

    def test_latest_per_cwd_and_sequence(self) -> None:
        self.assertIsNone(index.latest(self.db, "/w"))
        index.remember(self.db, "/w", "aaaa1111")
        index.remember(self.db, "/w", "bbbb2222")
        index.remember(self.db, "/x", "cccc3333")
        self.assertEqual(index.latest(self.db, "/w"), "bbbb2222")
        self.assertEqual(index.latest(self.db, "/x"), "cccc3333")
        conn = sqlite3.connect(self.db)
        seq = conn.execute("SELECT seq FROM aaa_cwd_session WHERE cwd = '/w'").fetchone()[0]
        conn.close()
        self.assertGreaterEqual(seq, 2)

    def test_forget_only_matching_session(self) -> None:
        index.remember(self.db, "/w", "aaaa1111")
        index.forget(self.db, "/w", "bbbb2222")  # 不匹配：不动
        self.assertEqual(index.latest(self.db, "/w"), "aaaa1111")
        index.forget(self.db, "/w", "aaaa1111")
        self.assertIsNone(index.latest(self.db, "/w"))


class SettingsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="aaa-cfg-")) / "config.toml"
        self.addCleanup(shutil.rmtree, self.tmp.parent, ignore_errors=True)
        self._patch = mock.patch.object(settings_mod, "CONFIG_FILE", self.tmp)
        self._patch.start()

    def tearDown(self) -> None:
        self._patch.stop()

    def test_defaults_and_validation(self) -> None:
        self.assertEqual(Settings().get("tools.shell_timeout"), 120)
        bad = Settings({"tools.shell_timeout": "abc"})
        self.assertEqual(bad.get("tools.shell_timeout"), 120)
        self.assertTrue(bad.warnings)
        unknown = Settings({"nope.key": 1})
        self.assertTrue(any("未知配置项" in warning for warning in unknown.warnings))

    def test_background_delegation_limit(self) -> None:
        settings = Settings()
        self.assertEqual(settings.get("delegation.background_max_parallel"), 32)
        self.assertEqual(settings.set("delegation.background_max_parallel", 1).apply, settings_mod.APPLY_RESTART)
        with self.assertRaises(ValueError):
            settings.set("delegation.background_max_parallel", 0)
        self.assertEqual(settings.get("delegation.background_max_parallel"), 1)

    def test_confirm_detail_defaults_and_choices(self) -> None:
        self.assertFalse(Settings().get("cli.confirm_detail"))
        accepted = Settings({"cli.confirm_detail": True})
        self.assertTrue(accepted.get("cli.confirm_detail"))
        self.assertFalse(accepted.warnings)
        rejected = Settings({"cli.confirm_detail": "maybe"})
        self.assertFalse(rejected.get("cli.confirm_detail"))
        self.assertTrue(any("cli.confirm_detail" in w for w in rejected.warnings))

    def test_broken_file_falls_back_and_roundtrip(self) -> None:
        self.tmp.write_text("not = [valid\n", encoding="utf-8")
        broken = load_settings()
        self.assertEqual(broken.get("tools.shell_timeout"), 120)
        self.assertTrue(broken.warnings)

        fresh = Settings()
        fresh.set("tools.shell_timeout", 42)
        save(fresh)
        self.assertEqual(load_settings().get("tools.shell_timeout"), 42)

    def test_legacy_memory_keys_migrate_without_warnings(self) -> None:
        self.tmp.write_text(
            '[memory]\nenabled = true\nengine = "agno-native"\nuser_id = "u"\n',
            encoding="utf-8",
        )
        migrated = load_settings()
        self.assertEqual(migrated.get("memory.source"), "builtin")
        self.assertFalse(any("memory.enabled" in w or "memory.engine" in w for w in migrated.warnings))

        self.tmp.write_text('[memory]\nenabled = false\nengine = "agno-native"\n', encoding="utf-8")
        self.assertEqual(load_settings().get("memory.source"), "off")

        self.tmp.write_text('[memory]\nenabled = true\nengine = "external:miniviking"\n', encoding="utf-8")
        self.assertEqual(load_settings().get("memory.source"), "external:miniviking")

        self.tmp.write_text('[memory]\nenabled = true\nengine = "miniviking"\n', encoding="utf-8")
        self.assertEqual(load_settings().get("memory.source"), "external:miniviking")

    def test_explicit_source_wins_over_legacy_keys(self) -> None:
        self.tmp.write_text(
            '[memory]\nsource = "off"\nenabled = true\nengine = "agno-native"\n',
            encoding="utf-8",
        )
        migrated = load_settings()
        self.assertEqual(migrated.get("memory.source"), "off")
        self.assertFalse(any("memory." in w and "未知" in w for w in migrated.warnings))


class SocksProxyTest(unittest.TestCase):
    def test_socks_proxy_backend_present(self) -> None:
        """缺 socksio 时 httpx 会抛 ImportError；连接失败才是预期（本地 9 端口无服务）。"""
        import httpx

        with self.assertRaises(Exception) as ctx:
            httpx.get("http://127.0.0.1:9/", proxy="socks5://127.0.0.1:9", timeout=0.3)
        self.assertNotIn("socksio", str(ctx.exception))


class ContextParamsTest(unittest.TestCase):
    def test_values_and_threshold(self) -> None:
        s = Settings({"context.history_runs": 7, "context.compaction_budget": 1234})
        self.assertEqual(history_runs(s), 7)
        self.assertEqual(compaction_budget(s), 1234)

        s = Settings({"context.threshold_ratio": 0.85, "context.threshold_reserve": 16384})
        self.assertEqual(compact_threshold(1_000_000, s), 850_000)
        # 小窗口下 reserve 受 25% 护栏约束，避免 16k/20k 窗口被固定预留吃空。
        self.assertEqual(compact_threshold(20_000, s), 15_000)
        self.assertEqual(compact_threshold(16_384, s), 12_288)
        self.assertGreaterEqual(compact_threshold(10, Settings({"context.threshold_ratio": 0.01})), 1)


def echo(value: str) -> str:
    """原样回显。

    Args:
        value: 要回显的文本。
    """
    return value


class ConfirmToolkit(Toolkit):
    def __init__(self) -> None:
        super().__init__(
            name="confirm_toolkit", tools=[self.touch], requires_confirmation_tools=["touch"]
        )

    def touch(self, value: str = "x") -> str:
        """写下一个值。

        Args:
            value: 要写入的值。
        """
        return f"touched:{value}"


class AgentLoopTest(unittest.TestCase):
    def setUp(self) -> None:
        self.db = Path(tempfile.mkdtemp(prefix="aaa-loop-")) / "sessions.db"
        self.addCleanup(shutil.rmtree, self.db.parent, ignore_errors=True)
        self._agents: list[Agent] = []

    def tearDown(self) -> None:
        for agent in self._agents:
            agent.db.db_engine.dispose()

    def make(self, script, tools) -> Agent:
        agent = Agent(
            model=FakeModel(script), tools=tools, db=SqliteDb(db_file=str(self.db)), markdown=False
        )
        self._agents.append(agent)
        return agent

    def test_tool_roundtrip(self) -> None:
        agent = self.make([tool_call("echo", {"value": "hi"}), text("done")], [echo])
        output = agent.run("go", session_id="s1")
        self.assertEqual(output.content, "done")
        self.assertEqual([t.result for t in output.tools or [] if t.tool_name == "echo"], ["hi"])

    def test_hitl_confirm_and_reject(self) -> None:
        agent = self.make(
            [tool_call("touch", {"value": "v1"}), text("after-confirm")], [ConfirmToolkit()]
        )
        paused = agent.run("go", session_id="s1")
        requirement = paused.requirements[0]
        requirement.confirm()
        resumed = agent.continue_run(
            run_response=paused, requirements=[requirement], session_id="s1"
        )
        self.assertEqual(resumed.content, "after-confirm")
        self.assertEqual(
            [t.result for t in resumed.tools or [] if t.tool_name == "touch"], ["touched:v1"]
        )

        reject_agent = self.make(
            [tool_call("touch", {"value": "v2"}), text("after-reject")], [ConfirmToolkit()]
        )
        paused = reject_agent.run("go", session_id="s2")
        requirement = paused.requirements[0]
        requirement.reject("用户拒绝")
        resumed = reject_agent.continue_run(
            run_response=paused, requirements=[requirement], session_id="s2"
        )
        self.assertEqual(resumed.content, "after-reject")
        tool_messages = [
            m.content
            for m in reject_agent.model.invocations[-1]["messages"]
            if getattr(m, "role", None) == "tool"
        ]
        self.assertIn("用户拒绝", tool_messages)

    class InterceptionEmitter:
        """主会话的审批通道：记下问过什么、事件顺序与工具结果。"""

        def __init__(self, answer: bool) -> None:
            self.answer, self.asked, self.events, self.results = answer, [], [], {}

        def event(self, kind, **data) -> None:
            self.events.append(kind)
            if kind == "tool_done":
                self.results[data["tool"]] = str(data.get("result"))

        def ask_approval(self, name, args, description=None, allow_always=True, mandatory=False) -> bool:
            self.asked.append((name, description))
            return self.answer

        def close(self) -> None:
            pass

    def enter_workspace(self) -> None:
        # 「可写范围之外」要放在系统临时目录之外：工作区、/tmp 与系统临时目录本来就可写。
        self.outside = Path.home() / ".aaa-loop-outside.txt"
        self.addCleanup(lambda: self.outside.unlink(missing_ok=True))
        self.tmp = Path(tempfile.gettempdir()) / "aaa-loop-tmp.txt"
        self.addCleanup(lambda: self.tmp.unlink(missing_ok=True))
        ext_read_dir = Path(tempfile.mkdtemp(prefix="aaa-loop-read-"))
        self.addCleanup(shutil.rmtree, ext_read_dir, ignore_errors=True)
        self.ext_hosts = ext_read_dir / "hosts.txt"
        self.ext_hosts.write_text("127.0.0.1 localhost\n", encoding="utf-8")
        sandbox = Path(tempfile.mkdtemp(prefix="aaa-loop-"))
        self.addCleanup(shutil.rmtree, sandbox, ignore_errors=True)
        self.workspace = sandbox / "ws"
        (self.workspace / ".git").mkdir(parents=True)
        (self.workspace / ".git" / "config").write_text("[core]\n", encoding="utf-8")
        # 判定用的基准目录必须与工具解析相对路径的目录是同一个。
        previous = os.getcwd()
        os.chdir(self.workspace)
        self.addCleanup(os.chdir, previous)

    def intercept(self, calls, answer, mode=MODE_WRITE, approval=APPROVAL_ON_REQUEST):
        """在工作区内经真实循环跑一轮：返回 (摘要, 发射器, 模型)。"""
        policy = sandbox_policy(mode, self.workspace)
        sandbox = None
        if os.name == "nt":
            from aaa.sandbox import SandboxProbe, SandboxResult

            class _WinStub:
                def probe(self):
                    return SandboxProbe(available=True, backend="test-stub")

                def wrap_argv(self, argv, *, cwd, policy):
                    return list(argv)

                def run(self, argv, *, cwd, policy, env=None, stdin=None, timeout=None, cancel_check=None):
                    completed = subprocess.run(
                        list(argv), cwd=str(cwd), env=env, input=stdin,
                        capture_output=True, timeout=timeout,
                    )
                    return SandboxResult(
                        status="ok", exit_code=completed.returncode,
                        stdout=completed.stdout, stderr=completed.stderr,
                    )

            sandbox = _WinStub()
        agent = self.make(
            [*calls, text("done")],
            tools_for_policy(policy, Settings(), cwd=self.workspace, sandbox=sandbox),
        )
        emitter = self.InterceptionEmitter(answer)
        summary = stream_run(agent, "go", f"s-{len(self._agents)}", emitter=emitter,
                             judge_base=self.workspace, judge_mode=mode,
                             approval=approval, sandbox_policy_obj=policy)
        return summary, emitter, agent.model

    @staticmethod
    def tool_results(model):
        """模型最后一次调用收到的工具消息；被拒绝的工具理由只出现在这里。"""
        if len(model.invocations) < 2:
            return []
        return [str(getattr(message, "content", "")) for message in model.invocations[-1]["messages"]
                if getattr(message, "role", None) == "tool"]

    def test_in_scope_and_non_dangerous_actions_run_without_asking(self) -> None:
        self.enter_workspace()
        _, emitter, _ = self.intercept([tool_call("write_file", {"path": "a.txt", "content": "x"})], True)
        self.assertEqual(emitter.asked, [])
        self.assertEqual((self.workspace / "a.txt").read_text(), "x")

        victim = self.workspace / "dir"
        victim.mkdir()
        (victim / "f.txt").write_text("f", encoding="utf-8")
        # 参数含空格的命令、不带 force 的删除都不问；删除真的执行了。
        delete_argv = (
            [sys.executable, "-c", "import shutil; shutil.rmtree('dir')"]
            if os.name == "nt" else [FORCED, "-r", "dir"]
        )
        for argv in (["git", "commit", "-m", "fix bug"], delete_argv):
            _, emitter, _ = self.intercept([tool_call("run_shell_command", {"args": argv})], True)
            self.assertEqual(emitter.asked, [], argv)
        self.assertFalse(victim.exists())

    def test_reads_run_without_asking_wherever_they_point(self) -> None:
        self.enter_workspace()
        (self.workspace / "a.txt").write_text("x", encoding="utf-8")
        for mode in (MODE_WRITE, MODE_READ):
            _, emitter, _ = self.intercept([tool_call("read_file", {"path": "a.txt"})], True, mode)
            self.assertEqual(emitter.asked, [], mode)
            self.assertIn("x", emitter.results["read_file"])
        # 工作区外、工作区内的只读子目录，读都不问。
        for path, expected in ((str(self.ext_hosts), "localhost"), (".git/config", "[core]")):
            _, emitter, _ = self.intercept([tool_call("read_file", {"path": path})], True)
            self.assertEqual(emitter.asked, [], path)
            self.assertIn(expected, emitter.results["read_file"])

    def test_tmp_is_writable_without_asking(self) -> None:
        self.enter_workspace()
        _, emitter, _ = self.intercept([tool_call("write_file", {"path": str(self.tmp), "content": "t"})], True)
        self.assertEqual(emitter.asked, [])
        self.assertEqual(self.tmp.read_text(), "t")

    def test_readonly_subdirectories_ask_before_writing(self) -> None:
        self.enter_workspace()
        _, emitter, _ = self.intercept([tool_call("write_file", {"path": ".git/inside.txt", "content": "g"})], True)
        self.assertEqual([name for name, _ in emitter.asked], ["write_file"])
        self.assertIn(".git", emitter.asked[0][1])
        self.assertEqual((self.workspace / ".git" / "inside.txt").read_text(), "g")

    def test_write_outside_writable_roots_asks_and_rejection_continues(self) -> None:
        self.enter_workspace()
        write = tool_call("write_file", {"path": str(self.outside), "content": "o"})
        _, emitter, _ = self.intercept([write], True)
        self.assertEqual([name for name, _ in emitter.asked], ["write_file"])
        self.assertIn(str(self.outside), emitter.asked[0][1])
        self.assertEqual(self.outside.read_text(), "o")

        self.outside.unlink()
        summary, emitter, model = self.intercept([write], False)
        self.assertFalse(self.outside.exists())
        # 拒绝只废这一次：理由回填模型，本轮继续。
        self.assertEqual(len(model.invocations), 2)
        self.assertEqual(summary["content"], "done")
        self.assertFalse(summary.get("aborted"), summary)
        self.assertFalse(summary.get("cancelled"))
        self.assertEqual(emitter.events.count("rejected"), 1)
        self.assertNotIn("aborted", emitter.events)

    def test_dangerous_commands_ask_and_refusal_continues(self) -> None:
        self.enter_workspace()
        plain_forced = {"args": [FORCED, "-f", "aaa-loop-not-there"]}
        _, emitter, _ = self.intercept([tool_call("run_shell_command", plain_forced)], True)
        self.assertEqual([name for name, _ in emitter.asked], ["run_shell_command"])
        self.assertIn("强制删除", emitter.asked[0][1])
        # 经 sudo 或脚本解释器包装的同样要问；拒绝后动作不执行，本轮继续。
        for argv in (plain_forced, {"args": ["sudo", FORCED, "-f", "x"]},
                     {"args": ["sh", "-x", "-c", FORCED + " -f aaa-loop-not-there"]}):
            summary, emitter, model = self.intercept([tool_call("run_shell_command", argv)], False)
            self.assertEqual([name for name, _ in emitter.asked], ["run_shell_command"])
            self.assertEqual(len(model.invocations), 2)
            self.assertFalse(summary.get("aborted"), summary)
            self.assertEqual(emitter.events.count("rejected"), 1)

    def test_full_access_dangerous_commands_follow_approval_axis(self) -> None:
        self.enter_workspace()
        dangerous = tool_call("run_shell_command", {"args": [FORCED, "-f", "aaa-full-access-nope"]})
        # 永不询问档（never）：全权限下危险命令不弹窗，直接拒绝并把理由回填模型，本轮继续。
        summary, emitter, model = self.intercept([dangerous], True, MODE_FULL, approval=APPROVAL_NEVER)
        self.assertEqual(emitter.asked, [])
        self.assertTrue(any("强制删除" in result for result in self.tool_results(model)), self.tool_results(model))
        self.assertEqual(len(model.invocations), 2)
        self.assertFalse(summary.get("aborted"))
        # 越界才问档（on-request）：弹窗询问一次；拒绝只废这次调用。
        summary_ask, emitter_ask, _ = self.intercept([dangerous], False, MODE_FULL, approval=APPROVAL_ON_REQUEST)
        self.assertEqual([name for name, _ in emitter_ask.asked], ["run_shell_command"])
        self.assertFalse(summary_ask.get("aborted"))
        _, emitter, _ = self.intercept([tool_call("run_shell_command", {"args": ["git", "status"]})], True, MODE_FULL)
        self.assertEqual(emitter.asked, [])
        _, emitter, _ = self.intercept(
            [tool_call("write_file", {"path": str(self.outside), "content": "o"})], True, MODE_FULL)
        self.assertEqual(emitter.asked, [])
        self.assertEqual(self.outside.read_text(), "o")

    class Stub:
        def event(self, kind, **data):
            pass
        def ask_approval(self, name, args, diff=None):
            return True
        def close(self):
            pass

    def test_stream_continue_regenerate_and_fork(self) -> None:
        # regenerate：重建最后一轮回复。
        agent = self.make([text("one"), text("one-v2")], [])
        first = agent.run("go", session_id="s-c")
        summary = stream_continue(
            agent, "s-c", first.run_id, regenerate=True, emitter=self.Stub(), approved=set()
        )
        self.assertEqual(summary["content"].strip(), "one-v2")
        # 重建时不再回放旧回复：模型收到的 user 序列只有原输入。
        users = [m.content for m in agent.model.invocations[-1]["messages"] if m.role == "user"]
        self.assertEqual(users, ["go"])

        # fork + 新文本：原 run 保留，新 run 从原输入处重发。
        agent2 = self.make([text("one"), text("edited")], [])
        first2 = agent2.run("go", session_id="s-f")
        summary = stream_continue(
            agent2, "s-f", first2.run_id, input="go-edited", fork=True,
            emitter=self.Stub(), approved=set(),
        )
        self.assertEqual(summary["content"].strip(), "edited")
        users = [m.content for m in agent2.model.invocations[-1]["messages"] if m.role == "user"]
        self.assertEqual(users, ["go-edited"])
        runs = agent2.db.get_runs(session_id="s-f") or []
        self.assertEqual(len(runs), 2)

    def test_edit_forks_from_last_user_and_resumes_hitl(self) -> None:
        # 编辑重发只带新文本；分叉后的 HITL 暂停仍能按原生 run_id 续跑。
        agent = self.make(
            [text("one"), tool_call("touch", {"value": "v"}), text("after")], [ConfirmToolkit()]
        )
        first = agent.run("go", session_id="s-edit")
        self.assertEqual(first.content.strip(), "one")

        class Yes:
            def __init__(self):
                self.asked = []

            def event(self, kind, **data):
                pass

            def ask_approval(self, name, args, description=None, allow_always=True, mandatory=False):
                self.asked.append(name)
                return True

            def close(self):
                pass

        emitter = Yes()
        summary = stream_continue(
            agent, "s-edit", first.run_id, input="go-edited", fork=True,
            emitter=emitter, approved=set(),
        )
        self.assertEqual(emitter.asked, ["touch"])
        self.assertEqual(summary["content"].strip(), "after")
        fork_users = [m.content for m in agent.model.invocations[1]["messages"] if m.role == "user"]
        self.assertEqual(fork_users, ["go-edited"])


class ExportCommandTest(unittest.TestCase):
    def setUp(self) -> None:
        self.db = Path(tempfile.mkdtemp(prefix="aaa-export-")) / "sessions.db"
        self.addCleanup(shutil.rmtree, self.db.parent, ignore_errors=True)
        self._agents: list[Agent] = []

    def tearDown(self) -> None:
        for agent in self._agents:
            agent.db.db_engine.dispose()

    def test_session_rename_subcommand_prompts_and_updates(self) -> None:
        agent = self._agent([text("回答")])
        agent.run("问题", session_id="s-m")
        state = self._state(agent, "s-m")
        buf = io.StringIO()
        with mock.patch.object(session_mod, "_ask_value", return_value="改过的标题"), \
                contextlib.redirect_stdout(buf):
            self.assertTrue(handle_command(state, "/session rename"))
        self.assertIn("已改名", buf.getvalue())
        sessions = {s.session_id: s for s in list_sessions(agent, 10)}
        self.assertEqual((sessions["s-m"].session_data or {}).get("session_name"), "改过的标题")

    def test_session_bare_menu_cancel_changes_nothing(self) -> None:
        agent = self._agent([text("回答")])
        agent.run("问题", session_id="s-c")
        state = self._state(agent, "s-c")
        buf = io.StringIO()
        with mock.patch.object(session_mod, "_menu",
                               return_value=session_mod.picker.BACK), \
                contextlib.redirect_stdout(buf):
            self.assertTrue(handle_command(state, "/session"))
        # 菜单取消静默返回：不打印、不改动。
        self.assertEqual(buf.getvalue(), "")

    def test_export_bare_confirms_prefilled_path_and_cancel(self) -> None:
        agent = self._agent([text("回答")])
        agent.run("问题", session_id="s-e2")
        out_dir = Path(tempfile.mkdtemp(prefix="aaa-export2-"))
        self.addCleanup(shutil.rmtree, out_dir, ignore_errors=True)
        state = self._state(agent, "s-e2")
        target = out_dir / "chosen.md"
        buf = io.StringIO()
        with mock.patch.object(export_mod, "_ask_value", return_value=str(target)), \
                contextlib.redirect_stdout(buf):
            self.assertTrue(handle_command(state, "/export"))
        self.assertTrue(target.is_file())
        self.assertIn("已导出", buf.getvalue())
        (out_dir / "chosen.md").unlink()
        with mock.patch.object(export_mod, "_ask_value",
                               return_value=session_mod.picker.BACK), \
                contextlib.redirect_stdout(buf):
            self.assertTrue(handle_command(state, "/export"))
        self.assertIn("已取消", buf.getvalue())
        self.assertFalse(target.exists())

    def _state(self, agent: Agent, session_id: str) -> AppState:
        self._agents.append(agent)
        return AppState(
            config={}, settings=None, catalog=None, provider="p", model_id="m",
            mode=MODE_WRITE, runnable=agent,
            session_id=session_id, completer=None,
            context_tokens=1234,
        )

    def _agent(self, script) -> Agent:
        agent = Agent(
            model=FakeModel(script),
            compaction=Compaction(compact_at_tokens=100_000, uncompacted_runs=3),
            db=SqliteDb(db_file=str(self.db)), markdown=False,
            add_history_to_context=True, num_history_runs=3,
        )
        self._agents.append(agent)
        return agent

    def test_export_writes_markdown_transcript(self) -> None:
        import contextlib as _cl
        import io as _io

        agent = self._agent([text("回答一"), text("回答二")])
        agent.run("问题一", session_id="s-e")
        agent.run("问题二", session_id="s-e")
        out_dir = Path(tempfile.mkdtemp(prefix="aaa-export-"))
        self.addCleanup(shutil.rmtree, out_dir, ignore_errors=True)
        state = self._state(agent, "s-e")
        buf = _io.StringIO()
        with _cl.redirect_stdout(buf):
            self.assertTrue(handle_command(state, f"/export {out_dir / 'out.md'}"))
        text_out = (out_dir / "out.md").read_text(encoding="utf-8")
        self.assertIn("问题一", text_out)
        self.assertIn("回答二", text_out)
        self.assertIn("## user", text_out)
        self.assertIn("已导出", buf.getvalue())


class PluginsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="aaa-plugins-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def test_discover_commands_filters_names(self) -> None:
        d = self.tmp / "commands"
        d.mkdir()
        (d / "review.md").write_text("审查 $ARGUMENTS", encoding="utf-8")
        (d / "Bad Name.md").write_text("x", encoding="utf-8")  # 非法命令名：跳过
        cmds = plugins.discover_commands([d])
        self.assertEqual([c.name for c in cmds], ["review"])
        self.assertEqual(cmds[0].template, "审查 $ARGUMENTS")

    def test_build_skills_flat_and_frontmatter(self) -> None:
        d = self.tmp / "skills"
        (d / "alpha").mkdir(parents=True)
        (d / "alpha" / "SKILL.md").write_text(
            "---\nname: alpha\ndescription: 第一个技能\n---\n正文A", encoding="utf-8"
        )
        (d / "cat" / "beta").mkdir(parents=True)
        (d / "cat" / "beta" / "SKILL.md").write_text(
            "---\nname: beta\ndescription: 嵌套技能\n---\n正文B", encoding="utf-8"
        )
        skills, sources = plugins.build_skills([(d, "user")])
        # 任意深度发现：分类目录下的技能同样进发现结果，包名取第一段目录。
        self.assertEqual(sorted(s.name for s in skills.get_all_skills()), ["alpha", "beta"])
        self.assertEqual(sources, {"alpha": "user", "beta": "user"})
        self.assertEqual(json.loads(skills._get_skill_instructions("alpha"))["instructions"], "正文A")

    def test_mcp_discovery_and_toggle(self) -> None:
        d = self.tmp / "extensions"
        ext = d / "toy"
        ext.mkdir(parents=True)
        (ext / "extension.toml").write_text(
            '[mcp]\ncommand = "python toy.py"\n', encoding="utf-8"
        )
        (d / "empty").mkdir()
        exts = plugins.discover_mcp([d])
        self.assertEqual([e.name for e in exts], ["toy"])
        self.assertTrue(exts[0].enabled)
        self.assertFalse(plugins.toggle_extension(ext))
        self.assertEqual([e.name for e in plugins.discover_mcp([d]) if e.enabled], [])
        self.assertTrue(plugins.toggle_extension(ext))

    def test_skill_tool_known_and_unknown(self) -> None:
        d = self.tmp / "skills"
        (d / "alpha").mkdir(parents=True)
        (d / "alpha" / "SKILL.md").write_text("---\nname: alpha\ndescription: d\n---\n正文A", encoding="utf-8")
        skills, _ = plugins.build_skills([(d, "user")])
        self.assertEqual(json.loads(skills._get_skill_instructions("alpha"))["instructions"], "正文A")
        self.assertIn("not found", skills._get_skill_instructions("nope"))

    def test_skill_references_confined_to_reference_directory(self) -> None:
        skill = self.tmp / "skills" / "alpha"
        references = skill / "references"
        references.mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: alpha\ndescription: d\n---\n技能正文", encoding="utf-8")
        (references / "guide.md").write_text("公开指南", encoding="utf-8")
        private = skill / "private.md"
        private.write_text("目录外内容", encoding="utf-8")
        skills, _ = plugins.build_skills([(skill.parent, "user")])
        # 目录内引用可读；目录外路径不在发现列表里，读不到。
        self.assertEqual(json.loads(skills._get_skill_reference("alpha", "guide.md"))["content"], "公开指南")
        self.assertIn("not found", skills._get_skill_reference("alpha", "../private.md"))
        if os.name != "nt":
            # 发现期就列入的符号链接，若解析到引用目录外，Agno 的路径安全检查拒绝。
            (references / "alias.md").symlink_to(private)
            skills, _ = plugins.build_skills([(skill.parent, "user")])
            self.assertIn("Invalid reference path", skills._get_skill_reference("alpha", "alias.md"))

    @unittest.skipIf(os.name == "nt", "Windows 创建符号链接可能需要额外权限")
    def test_linked_reference_root_is_not_a_second_skill(self) -> None:
        skill = self.tmp / "skills" / "alpha"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: alpha\ndescription: d\n---\n技能正文", encoding="utf-8")
        (skill / "references").symlink_to(".", target_is_directory=True)
        skills, sources = plugins.build_skills([(skill.parent, "user")])
        # references/ 没有 SKILL.md，不会成为第二个技能；来源标签不受符号链接影响。
        self.assertEqual([s.name for s in skills.get_all_skills()], ["alpha"])
        self.assertEqual(sources, {"alpha": "user"})

    def test_always_ask_tools(self) -> None:
        # 安装类工具必问；其余工具不因名字进这道门，走统一审批策略。
        self.assertEqual(ALWAYS_ASK_TOOLS, frozenset({"create_plugin", "create_skill"}))
        self.assertNotIn("run_shell_command", ALWAYS_ASK_TOOLS)
        self.assertNotIn("mcp_echo", ALWAYS_ASK_TOOLS)

    def test_create_tools_validate_and_write(self) -> None:

        home = Path(tempfile.mkdtemp(prefix="aaa-inst-"))
        self.addCleanup(shutil.rmtree, home, ignore_errors=True)
        with mock.patch.object(plugins._base, "COMMANDS_DIR_DEFAULT", home / "commands"), \
             mock.patch.object(plugins._base, "EXTENSIONS_DIR_DEFAULT", home / "extensions"), \
             mock.patch.object(plugins._base, "SKILLS_ROOT_DEFAULT", home / ".agents" / "skills"):
            create_plugin, create_skill = plugins.make_create_tools()
            self.assertTrue(create_plugin.requires_confirmation)
            self.assertTrue(create_skill.requires_confirmation)
            self.assertIn("未知类型", create_plugin.entrypoint(kind="nope", name="x", content="y"))
            self.assertIn("名称不合法", create_plugin.entrypoint(kind="command", name="Bad!", content="y"))
            self.assertIn("创建失败", create_plugin.entrypoint(kind="extension", name="ok", content="hello"))
            self.assertIn("[mcp]", create_plugin.entrypoint(kind="extension", name="ok", content="plain = true"))
            ok = create_plugin.entrypoint(kind="command", name="review", content="审查 $ARGUMENTS")
            self.assertIn("已创建 command:review", ok)
            self.assertEqual(
                (home / "commands" / "review.md").read_text(encoding="utf-8"),
                "审查 $ARGUMENTS",
            )

            skill_md = "---\nname: myskill\ndescription: 什么时候读我\n---\n方法论正文"
            self.assertIn("名称不合法", create_skill.entrypoint(name="Bad!", content=skill_md))
            self.assertIn("name", create_skill.entrypoint(name="myskill", content="无frontmatter"))
            self.assertIn("description", create_skill.entrypoint(
                name="myskill", content="---\nname: myskill\n---\n正文"))
            self.assertIn("已创建 skill:myskill", create_skill.entrypoint(name="myskill", content=skill_md))
            self.assertIn("已存在", create_skill.entrypoint(name="myskill", content=skill_md))
            self.assertIn("已创建", create_skill.entrypoint(name="myskill", content=skill_md, force=True))
            self.assertEqual(
                (home / ".agents" / "skills" / "myskill" / "SKILL.md").read_text(encoding="utf-8"),
                skill_md,
            )

    def test_builtin_skill_discovered(self) -> None:
        skills, sources = plugins.build_skills([(plugins.BUILTIN_SKILLS_DIR, "builtin")])
        self.assertIn("create-extension", [s.name for s in skills.get_all_skills()])
        self.assertEqual(sources.get("create-extension"), "builtin")
        description = next(s.description for s in skills.get_all_skills() if s.name == "create-extension")
        self.assertTrue(description.startswith("为 aaa 创建扩展"), description)


class McpBridgeTest(unittest.TestCase):
    """MCP 真连接：本地 toy stdio server（零网络，mcp/fastmcp 已在依赖里）。"""

    SERVER = str(Path(__file__).parent.parent / "tests" / "toy_mcp_server.py")

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="aaa-mcp-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def tearDown(self) -> None:
        # 显式关掉打开的会话：否则进程退出时 daemon 线程被硬杀，喷 Task destroyed 警告。
        plugins.close_mcp_sessions()

    def test_open_bridge_and_call(self) -> None:
        exts = [plugins.McpExtension(
            name="toy", path=self.tmp / "toy",
            spec={"command": f"{sys.executable} {self.SERVER}"}, enabled=True,
        )]
        functions, failed = plugins.open_mcp_tools(exts, timeout=30)
        self.assertEqual(failed, [])
        names = [f.name for f in functions]
        self.assertEqual(names, ["mcp_echo"])
        self.assertTrue(all(f.requires_confirmation for f in functions))
        entrypoint = functions[0].entrypoint
        original = entrypoint  # entrypoint 已是同步桥；直接调用验证跨 loop 结果
        result = original(**{"text": "hi"})
        self.assertEqual(getattr(result, "content", result), "echo:hi")

    def test_close_mcp_sessions_closes_and_is_idempotent(self) -> None:
        exts = [plugins.McpExtension(
            name="toy", path=self.tmp / "toy",
            spec={"command": f"{sys.executable} {self.SERVER}"}, enabled=True,
        )]
        functions, failed = plugins.open_mcp_tools(exts, timeout=30)
        self.assertEqual(failed, [])
        self.assertEqual(len(plugins._mcp_sessions), 1)
        plugins.close_mcp_sessions()
        self.assertEqual(plugins._mcp_sessions, [])
        # 再关一次安全；会话已关后桥接调用不再可用（子进程已断开）。
        plugins.close_mcp_sessions()

    def test_open_failure_reported(self) -> None:
        exts = [plugins.McpExtension(
            name="bad", path=self.tmp / "bad",
            spec={"command": f"{sys.executable} -c 'import sys; sys.exit(1)'"}, enabled=True,
        )]
        functions, failed = plugins.open_mcp_tools(exts, timeout=10)
        self.assertEqual(functions, [])
        self.assertEqual(failed, ["bad"])


class UsageTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="aaa-usage-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.sessions = self.tmp / "sessions.db"
        self.usage = self.tmp / "usage.db"
        self._create_sessions()

    def _create_sessions(self) -> None:
        conn = sqlite3.connect(self.sessions)
        conn.executescript(
            """
            CREATE TABLE agno_runs (
                run_id TEXT PRIMARY KEY, session_id TEXT, status TEXT,
                created_at INTEGER, updated_at INTEGER, run_data JSON
            );
            CREATE TABLE aaa_cwd_session (cwd TEXT PRIMARY KEY, session_id TEXT, seq INTEGER);
            """
        )
        conn.commit()
        conn.close()

    def _add_run(self, run_id, created_at, updated_at=None, channel="deepseek",
                 model="deepseek-flash", inp=1000, out=500, read=0, status="COMPLETED",
                 role="model", session_id="s1", cwd="/w"):
        metrics = {
            "input_tokens": inp, "output_tokens": out,
            "cache_read_tokens": read, "total_tokens": inp + out,
            "details": {role: [{"id": model, "provider": "OpenAI", "input_tokens": inp,
                                "output_tokens": out, "cache_read_tokens": read,
                                "total_tokens": inp + out}]},
        }
        data = {"run_id": run_id, "model": model, "metrics": metrics,
                "metadata": {"channel": channel} if channel else {}}
        conn = sqlite3.connect(self.sessions)
        conn.execute(
            "INSERT OR REPLACE INTO agno_runs VALUES (?, ?, ?, ?, ?, ?)",
            (run_id, session_id, status, created_at, updated_at or created_at,
             json.dumps(data)),
        )
        conn.execute(
            "INSERT OR REPLACE INTO aaa_cwd_session VALUES (?, ?, ?)", (cwd, session_id, 1)
        )
        conn.commit()
        conn.close()

    def _price(self, channel, model):
        return parse_cost({"input": 0.3, "output": 1.2, "cache_read": 0.006})

    def test_cost_math_and_peak_windows(self) -> None:
        cost = parse_cost({
            "input": 0.3, "output": 1.2, "cache_read": 0.006, "cache_write": 0,
            "off_peak": {"multiplier": 0.5, "windows": [["22:00", "02:00"]]},
        })
        day = datetime(2026, 11, 18, 12, 0)
        night = datetime(2026, 11, 18, 23, 30)
        early = datetime(2026, 11, 18, 1, 59)
        self.assertAlmostEqual(cost_of(cost, 1_000_000, 0, 0, 0, day), 0.3)
        self.assertAlmostEqual(cost_of(cost, 1_000_000, 0, 0, 0, night), 0.15)
        self.assertAlmostEqual(cost_of(cost, 1_000_000, 0, 0, 0, early), 0.15)
        self.assertAlmostEqual(cost_of(cost, 0, 0, 0, 0, day), 0.0)
        self.assertIsNone(cost_of(None, 1000, 0, 0, 0, day))
        self.assertEqual(multiplier(cost, datetime(2026, 11, 18, 2, 0)), 1.0)

    def test_invalid_cost_is_rejected(self) -> None:
        for bad in (
            {"input": -1, "output": 1},
            {"input": "x", "output": 1},
            {"output": 1},
            {"input": 1, "output": 1, "off_peak": {"multiplier": 2}},
            {"input": 1, "output": 1, "off_peak": {"multiplier": 0.5, "windows": [["25:00", "01:00"]]}},
        ):
            with self.assertRaises(ValueError):
                parse_cost(bad)
        config = normalize_config(
            {"version": 2, "providers": {"a": {
                "base_url": "https://x", "api_key": "k",
                "models": [{"id": "m1", "cost": {"input": -1, "output": 1}}]}}},
            Settings(),
        )
        self.assertNotIn("cost", config["providers"]["a"]["models"][0])

    def test_sync_is_idempotent_and_tracks_updates(self) -> None:
        ts = int(datetime(2026, 11, 18, 12, 0).timestamp())
        self._add_run("r1", ts)
        first = ledger.sync(price=self._price, sessions_db=self.sessions, usage_db=self.usage)
        self.assertEqual((first.added, first.updated), (1, 0))

        again = ledger.sync(price=self._price, sessions_db=self.sessions, usage_db=self.usage)
        self.assertEqual((again.added, again.updated), (0, 0))

        self._add_run("r1", ts, updated_at=ts + 5, inp=3000)
        third = ledger.sync(price=self._price, sessions_db=self.sessions, usage_db=self.usage)
        self.assertEqual((third.added, third.updated), (0, 1))

        data = report.report("day", now=datetime(2026, 11, 18, 13, 0), usage_db=self.usage)
        self.assertEqual(len(data.rows), 1)
        self.assertEqual(data.rows[0].channel, "deepseek")
        self.assertEqual(data.rows[0].input_tokens, 3000)
        self.assertEqual(data.rows[0].requests, 1)

    def test_paused_runs_are_not_ingested(self) -> None:
        ts = int(datetime(2026, 11, 18, 12, 0).timestamp())
        self._add_run("paused", ts, status="PAUSED")
        result = ledger.sync(price=self._price, sessions_db=self.sessions, usage_db=self.usage)
        self.assertEqual(result.touched, 0)

    def test_unpriced_rows_are_backfilled_once(self) -> None:
        ts = int(datetime(2026, 11, 18, 12, 0).timestamp())
        self._add_run("r1", ts)
        first = ledger.sync(sessions_db=self.sessions, usage_db=self.usage)
        self.assertEqual(first.added, 1)
        data = report.report("day", now=datetime(2026, 11, 18, 13, 0), usage_db=self.usage)
        self.assertIsNone(data.rows[0].cost)
        self.assertEqual(data.unpriced, 1)

        second = ledger.sync(price=self._price, sessions_db=self.sessions, usage_db=self.usage)
        self.assertEqual(second.backfilled, 1)
        data = report.report("day", now=datetime(2026, 11, 18, 13, 0), usage_db=self.usage)
        self.assertAlmostEqual(data.rows[0].cost, 1000 / 1e6 * 0.3 + 500 / 1e6 * 1.2)
        self.assertEqual(data.unpriced, 0)

        third = ledger.sync(price=self._price, sessions_db=self.sessions, usage_db=self.usage)
        self.assertEqual(third.backfilled, 0)

    def test_unknown_channel_stays_unpriced(self) -> None:
        ts = int(datetime(2026, 11, 18, 12, 0).timestamp())
        self._add_run("r1", ts, channel=None)
        ledger.sync(price=self._price, sessions_db=self.sessions, usage_db=self.usage)
        data = report.report("day", now=datetime(2026, 11, 18, 13, 0), usage_db=self.usage)
        self.assertIsNone(data.rows[0].channel)
        self.assertIsNone(data.rows[0].cost)

    def test_report_sorts_by_tokens_and_windows_by_period(self) -> None:
        base = datetime(2026, 11, 18, 12, 0)
        ts = int(base.timestamp())
        self._add_run("r1", ts, channel="a", model="big", inp=9000, out=1000)
        self._add_run("r2", ts, channel="a", model="small", inp=100, out=100)
        self._add_run("r3", ts, channel="b", model="mid", inp=2000, out=0, role="compaction_model")
        ledger.sync(price=self._price, sessions_db=self.sessions, usage_db=self.usage)

        day = report.report("day", now=base, usage_db=self.usage)
        self.assertEqual([row.model for row in day.rows], ["big", "mid", "small"])
        self.assertEqual(day.tokens, 12_200)

        start, end = report.window("week", base)
        # 近一周：起点为六天前的 0 点（滚动窗口），不再是自然周。
        self.assertEqual(start, base.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=6))
        start, _ = report.window("month", base)
        self.assertEqual(start, base.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=29))

        older = int(datetime(2026, 11, 10, 12, 0).timestamp())
        self._add_run("r4", older, channel="a", model="old", inp=5000, out=0)
        ledger.sync(price=self._price, sessions_db=self.sessions, usage_db=self.usage)
        later = report.report("day", now=datetime(2026, 11, 18, 23, 0), usage_db=self.usage)
        self.assertNotIn("old", [row.model for row in later.rows])

    def test_usage_table_aligns_with_cjk(self) -> None:
        data = report.Report(
            period="day",
            start=datetime(2026, 11, 18, 0, 0),
            end=datetime(2026, 11, 18, 12, 0),
            rows=[
                report.Row(channel="deepseek", model="deepseek-flash",
                           input_tokens=128_000, output_tokens=42_000,
                           cache_read_tokens=96_000, uncached_input=32_000, cost=0.09468, requests=2),
                report.Row(channel=None, model="mystery", input_tokens=900,
                           output_tokens=100, unpriced=1, requests=1),
            ],
        )
        lines = [line for line in output_of_usage(data).splitlines() if line.strip()]
        header_index = next(i for i, line in enumerate(lines) if "输入" in line and "合计" in line)
        table = lines[header_index:header_index + 1 + len(data.rows)]
        self.assertIn("75.0%", table[1])
        self.assertEqual(sum("mystery" in line for line in lines), 1)
        widths = {display_width(line) for line in table}
        self.assertEqual(len(widths), 1, output_of_usage(data))

    def test_usage_unknown_cache_is_not_a_zero_rate(self) -> None:
        data = report.Report(
            period="day",
            start=datetime(2026, 11, 18, 0, 0),
            end=datetime(2026, 11, 18, 12, 0),
            rows=[report.Row(channel="deepseek", model="deepseek-flash",
                             input_tokens=128_000, output_tokens=42_000,
                             cost=0.087, requests=3)],
        )
        self.assertIn("deepseek", output_of_usage(data))
        self.assertIn("—", output_of_usage(data))
        self.assertIn("$0.087", output_of_usage(data))

    def test_usage_table_drops_rules_and_marks_unknown_price(self) -> None:
        data = report.Report(
            period="day",
            start=datetime(2026, 11, 18, 0, 0),
            end=datetime(2026, 11, 18, 12, 0),
            rows=[report.Row(channel=None, model="mystery", input_tokens=900,
                             output_tokens=100, unpriced=1, requests=1)],
        )
        text = output_of_usage(data)
        self.assertNotIn("----", text)
        self.assertIn("—", text)
        self.assertIn("* 1 条记录未定价", text)
        self.assertNotIn("─", text)
        self.assertEqual(text.count("合计"), 1)

    def test_usage_panel_fragment_styles_are_renderable(self) -> None:
        """面板每个 fragment 的样式串都必须能被 prompt_toolkit 解析。

        裸类名（缺 `class:` 前缀）会被当成颜色名，直到终端渲染时才抛错，
        继而触发兜底逐行 print 出 fragments 的 repr。
        """
        from datetime import datetime as _dt

        from prompt_toolkit.styles import Style

        from aaa.cli.commands.usage import _usage_command
        from aaa.cli.ui import PT_STYLES

        now = _dt(2026, 11, 18, 9, 0)
        series = report.TimeSeries(
            period="day", start=now.replace(hour=0), end=now,
            labels=[f"{h:02d}-{h + 4:02d}" for h in range(0, 24, 4)],
            buckets=[[report.BucketEntry("a", "m1", 3000), report.BucketEntry("b", "m2", 1200)],
                     [], [], [], [], [report.BucketEntry("a", "m1", 800)]],
            rows=[report.Row(channel="a", model="m1", input_tokens=3800, output_tokens=0, cost=0.3, requests=2),
                  report.Row(channel="b", model="m2", input_tokens=1200, output_tokens=0, requests=1)],
        )
        rows = _page("day", series, {}, 100, 40, now)

        state = SimpleNamespace(catalog=SimpleNamespace(cost=None), report_lines=[], report_pages=None)
        with mock.patch.object(ledger, "sync"), mock.patch.object(report, "series", return_value=series) as load, \
                mock.patch.object(report, "summary_all", return_value=report.AllSummary()) as summary:
            _usage_command(state, "week")
            self.assertEqual([c.args[0] for c in load.call_args_list], ["week"])
            summary.assert_not_called()
            for page in state.report_pages:
                rows.extend(page(100, 40))
                page(48, 24)
            self.assertEqual([c.args[0] for c in load.call_args_list], ["week", "month", "day", "3d"])
            summary.assert_called_once()

        style = Style.from_dict(PT_STYLES["default"])
        seen = set()
        for row in rows:
            if not isinstance(row, list):
                continue
            for style_str, _text in row:
                style.get_attrs_for_style_str(style_str)
                seen.add(style_str)
        self.assertIn("class:usage_chart_1", seen)
        self.assertIn("class:usage_chart_2", seen)

    def test_usage_panel_dates_totals_and_cache(self) -> None:
        now = datetime(2026, 11, 18, 12)
        ts = int(now.timestamp())
        self._add_run("current", ts, inp=800, out=200, read=600)
        self._add_run("earlier", ts - 2 * 86400, inp=3000, out=200, session_id="s2", channel=None)
        self._add_run("future", ts + 1, inp=5000)
        ledger.sync(price=self._price, sessions_db=self.sessions, usage_db=self.usage)
        for period, count in (("day", 6), ("3d", 6), ("week", 7), ("month", 30)):
            data = report.series(period, now, self.usage)
            self.assertEqual(len(data.buckets), count)
            self.assertEqual(data.tokens, 1000 if period == "day" else 4200)
            self.assertEqual(data.tokens, sum(e.tokens for b in data.buckets for e in b))
        summary = report.summary_all(self.usage, now=now)
        self.assertEqual((summary.active_days, summary.sessions, summary.unpriced), (2, 2, 1))
        self.assertEqual(summary.peak_tokens, ((now - timedelta(days=2)).date(), 3200))
        self.assertEqual(summary.peak_cost[0], now.date())
        self.assertEqual(summary.uncached_input, 3200)
        self.assertEqual(summary.tokens, 4200)
        text = "\n".join("".join(t for _, t in row) for row in _page("all", summary, {}, 100, 40, now))
        self.assertIn("跨度 3 天 · 活跃 2 天", text)
        self.assertIn("2.10K", text)
        self.assertIn("2026-11-16", text)

    def test_usage_equal_daily_cost_and_same_model_across_channels(self) -> None:
        now = datetime(2026, 11, 18, 12)
        ts = int(now.timestamp())
        self._add_run("first", ts - 86400, channel="a", model="shared")
        self._add_run("next", ts, channel="b", model="shared")
        self._add_run("last", ts, channel="b", model="shared")
        ledger.sync(price=self._price, sessions_db=self.sessions, usage_db=self.usage)
        with contextlib.closing(sqlite3.connect(self.usage)) as db, db:
            db.executemany("UPDATE usage_events SET cost_total=? WHERE run_id=?",
                           [(0.3, "first"), (0.1, "next"), (0.2, "last")])
        summary = report.summary_all(self.usage, now=now)
        self.assertEqual(summary.peak_cost[0], (now - timedelta(days=1)).date())
        self.assertEqual(summary.models, 2)
        text = "\n".join("".join(t for _, t in row) for row in _page("all", summary, {}, 100, 40, now))
        self.assertIn("b/shared", text)

    def test_usage_empty_and_resized_pages(self) -> None:
        now = datetime(2026, 11, 18, 12)
        with mock.patch.object(report, "series", return_value=report.series("day", now, self.usage)):
            lines = _pages("day", now)[0](48, 22)
            self.assertIn("该时段暂无用量记录", "".join(t for line in lines for _, t in line))
        for day in range(30):
            self._add_run(str(day), int((now - timedelta(days=day)).timestamp()), model="长模型名" * 4)
        ledger.sync(price=self._price, sessions_db=self.sessions, usage_db=self.usage)
        data = report.series("month", now, self.usage)
        summary = report.summary_all(self.usage, now=now)
        narrow = _page("all", summary, {}, 20, 12, now)
        visible = ["".join(t for _, t in line) for line in narrow]
        self.assertTrue(all(display_width(line) <= 20 for line in visible), visible)
        self.assertIn("活跃30天", "".join(visible).replace(" ", ""))
        for width in (20, 30, 48, 76, 120, 220):
            lines = _page("month", data, {}, width, 22, now, fractional=False)
            visible = ["".join(t for _, t in line) for line in lines]
            self.assertTrue(all(display_width(line) <= width for line in visible), visible)
            self.assertGreaterEqual(sum(line.count("█") for line in visible if "┤" in line or "│" in line
                                        or line.strip().startswith("██")), 30)
            self.assertIn("$", visible[-1])


class UsageStatsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp(prefix="aaa-cmdstats-"))
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.file = self.root / "command_usage.json"
        patcher = mock.patch.object(usage_stats, "COMMAND_USAGE_FILE", self.file)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_note_and_order_by_frequency_then_alphabet(self) -> None:
        usage_stats.note_used("memory")
        usage_stats.note_used("memory")
        usage_stats.note_used("model")
        self.assertEqual(usage_stats.read_counts(), {"memory": 2, "model": 1})
        names = ["/config", "/memory", "/model", "/session"]
        # 次数降序优先；没出现过的按字母 A→Z。
        self.assertEqual(usage_stats.ordered(names), ["/memory", "/model", "/config", "/session"])

    def test_missing_or_corrupt_file_falls_back_to_alphabet(self) -> None:
        self.assertEqual(usage_stats.ordered(["/z", "/a"]), ["/a", "/z"])
        self.file.write_text("not json", encoding="utf-8")
        self.assertEqual(usage_stats.ordered(["/z", "/a"]), ["/a", "/z"])
        self.assertEqual(usage_stats.read_counts(), {})

    def test_completer_orders_by_usage(self) -> None:
        usage_stats.note_used("session")
        completer = SlashCompleter([], Settings())
        texts = [c.text for c in completer.get_completions(Document("/", len("/")), None)]
        self.assertEqual(texts[0], "/session")
        self.assertEqual(texts[1:], sorted(texts[1:]))

    def test_completer_prefers_prefix_over_fuzzy_and_ignores_exit_boost_on_bare_slash(self) -> None:
        for _ in range(10):
            usage_stats.note_used("exit")
        for _ in range(5):
            usage_stats.note_used("help")
        usage_stats.note_used("provide")
        usage_stats.note_used("provide")
        usage_stats.note_used("permissions")
        completer = SlashCompleter([], Settings())

        # 裸 `/` 下高频 `/exit` 不霸占首位，工作命令按使用次数降序在前。
        bare = [c.text for c in completer.get_completions(Document("/", len("/")), None)]
        self.assertEqual(bare[:2], ["/provide", "/permissions"])
        self.assertNotIn("/help", bare)

        # 输入 `/p` 时前缀命中（`/provide`、`/permissions` 等）必须排在模糊命中（`/help`）之前，
        # 且前缀命中内部按使用频次降序排列。
        prefixed = [c.text for c in completer.get_completions(Document("/p", len("/p")), None)]
        self.assertEqual(prefixed[:2], ["/provide", "/permissions"])
        self.assertGreater(prefixed.index("/help"), prefixed.index("/plugin"))

    def test_note_used_ignores_write_failures(self) -> None:
        readonly = self.root / "ro.json"
        readonly.write_text("{}", encoding="utf-8")
        readonly.chmod(0o444)
        with mock.patch.object(usage_stats, "COMMAND_USAGE_FILE", readonly):
            usage_stats.note_used("memory")  # 不抛异常
        readonly.chmod(0o644)


class TerminalCleanupAndReportEraseTest(unittest.TestCase):
    def test_clear_terminal_writes_csi_only_on_tty(self) -> None:
        from aaa.cli.ui import clear_terminal

        non_tty = io.StringIO()
        with mock.patch("sys.stdout", non_tty):
            clear_terminal()
        self.assertEqual(non_tty.getvalue(), "")

        class FakeTty(io.StringIO):
            def isatty(self) -> bool:
                return True

        tty = FakeTty()
        with mock.patch("sys.stdout", tty):
            clear_terminal()
        self.assertEqual(tty.getvalue(), "\x1b[2J\x1b[H")

    def test_new_command_clears_terminal_before_confirmation(self) -> None:
        from aaa.cli.commands import handle_command

        state = SimpleNamespace(
            session_id="new-sid",
            select_session=mock.Mock(),
        )
        buf = io.StringIO()
        with mock.patch("aaa.cli.commands.dispatch.clear_terminal") as clear_mock, \
             contextlib.redirect_stdout(buf):
            self.assertTrue(handle_command(state, "/new"))
        state.select_session.assert_called_once_with(None)
        clear_mock.assert_called_once()
        self.assertIn("已新建会话", buf.getvalue())

    def test_report_and_settings_apps_enable_erase_when_done(self) -> None:
        from aaa.cli import report as report_mod
        from aaa.cli import settings_view as sv

        captured = []

        class FakeApp:
            def __init__(self, **kwargs):
                captured.append(kwargs)

            def run(self, **kwargs):
                return None

        with mock.patch.object(report_mod, "FullScreenApplication", FakeApp):
            report_mod.show("/usage", [("合计 10", "")])
        self.assertTrue(captured[-1]["full_screen"])
        self.assertTrue(captured[-1]["erase_when_done"])

        state = SimpleNamespace(settings=Settings())
        with mock.patch.object(sv, "FullScreenApplication", FakeApp):
            sv.run(state, lambda *_: (True, "ok"))
        self.assertTrue(captured[-1]["full_screen"])
        self.assertTrue(captured[-1]["erase_when_done"])

    def test_full_screen_panel_exit_skips_erase_down(self) -> None:
        from prompt_toolkit.layout import Layout, Window
        from prompt_toolkit.layout.controls import FormattedTextControl
        from prompt_toolkit.output import DummyOutput

        from aaa.cli.ui import FullScreenApplication

        class RecordingOutput(DummyOutput):
            def __init__(self):
                super().__init__()
                self.calls = []

            def reset_attributes(self):
                self.calls.append("reset_attributes")

            def enable_autowrap(self):
                self.calls.append("enable_autowrap")

            def erase_down(self):
                self.calls.append("erase_down")

            def quit_alternate_screen(self):
                self.calls.append("quit_alternate_screen")

            def flush(self):
                self.calls.append("flush")

            def reset_cursor_shape(self):
                self.calls.append("reset_cursor_shape")

            def show_cursor(self):
                self.calls.append("show_cursor")

        output = RecordingOutput()
        app = FullScreenApplication(
            layout=Layout(Window(FormattedTextControl("panel"))),
            output=output,
        )
        app.renderer._in_alternate_screen = True
        app.renderer.erase()
        self.assertNotIn("erase_down", output.calls)
        self.assertIn("quit_alternate_screen", output.calls)
        self.assertIn("enable_autowrap", output.calls)

    def test_build_restart_argv_preserves_launcher_and_trust_repo_and_resumes(self) -> None:
        from aaa.cli.app import build_restart_argv

        # python -m aaa（开发入口）保留 -m aaa，剥离旧的 -c / -m <model> / 首条消息，追加 -r。
        dev_argv = build_restart_argv(
            orig_argv=["/venv/bin/python", "-m", "aaa", "-c", "-m", "deep", "--trust-repo", "hi"],
            cli_argv=["/repo/src/aaa/__main__.py", "-c", "-m", "deep", "--trust-repo", "hi"],
            resume_session_id="abc12345",
        )
        self.assertEqual(dev_argv, ["/venv/bin/python", "-m", "aaa", "--trust-repo", "-r", "abc12345"])

        # 安装入口 aaa，且当前为空会话时，不带 -r，也不保留旧的 -r。
        bin_argv = build_restart_argv(
            orig_argv=["/py/python", "/bin/aaa", "-r", "old-id"],
            cli_argv=["/bin/aaa", "-r", "old-id"],
            resume_session_id=None,
        )
        self.assertEqual(bin_argv, ["/py/python", "/bin/aaa"])

    def test_force_exit_kills_managed_jobs_closes_mcp_restores_tty_and_exits_130(self) -> None:
        from aaa.cli import app as app_mod

        order = []
        model = SimpleNamespace(api_key="secret-token")
        state = SimpleNamespace(runnable=SimpleNamespace(model=model))

        with (
            mock.patch.object(app_mod, "shutdown_all_managed_jobs", side_effect=lambda: order.append("jobs")),
            mock.patch.object(app_mod.plugins, "force_close_mcp_sessions", side_effect=lambda timeout=0.5: order.append("mcp")),
            mock.patch.object(app_mod, "restore_terminal_keys", side_effect=lambda: order.append("keys")),
            mock.patch.object(app_mod, "reset_cursor_color", side_effect=lambda: order.append("cursor")),
        ):
            app_mod.force_exit(state, exit_fn=lambda code: order.append(f"exit:{code}"))

        self.assertIsNone(model.api_key)
        self.assertEqual(order, ["jobs", "mcp", "keys", "cursor", "exit:0"])

    def test_disable_builtin_completion_menus_removes_single_and_multi_column(self) -> None:
        from prompt_toolkit import PromptSession
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.layout import FloatContainer
        from prompt_toolkit.layout.menus import (
            CompletionsMenu,
            MultiColumnCompletionsMenu,
        )
        from prompt_toolkit.output import DummyOutput

        from aaa.cli.app import _disable_builtin_completion_menus

        with create_pipe_input() as inp:
            session = PromptSession(input=inp, output=DummyOutput())
            count = _disable_builtin_completion_menus(session.layout.container)
        self.assertGreaterEqual(count, 2)

        def collect_menus(node, seen=None):
            seen = seen if seen is not None else set()
            if node is None or id(node) in seen:
                return []
            seen.add(id(node))
            found = []
            if isinstance(node, FloatContainer):
                for item in node.floats:
                    if isinstance(item.content, (CompletionsMenu, MultiColumnCompletionsMenu)):
                        found.append(item.content)
            if hasattr(node, "get_children"):
                for child in node.get_children():
                    found.extend(collect_menus(child, seen))
            return found

        self.assertEqual(collect_menus(session.layout.container), [])

    def test_shutdown_all_managed_jobs_terminates_live_background_process(self) -> None:
        import sys

        from aaa.tools.builtin.processes import ProcessTools, shutdown_all_managed_jobs

        tools = ProcessTools(base_dir=Path.cwd())
        res = tools.run_shell_command([sys.executable, "-c", "import time; time.sleep(30)"], background=True)
        self.assertIn("job_id=", res)
        job = next(iter(tools._jobs.values()))
        self.assertIsNone(job.process.poll())
        shutdown_all_managed_jobs()
        self.assertIsNotNone(job.process.wait(timeout=3))


if __name__ == "__main__":
    unittest.main()


class UiVisualKeysTest(unittest.TestCase):
    """视觉规格的配置键：枚举校验、默认值与即时生效语义。"""

    def test_ui_visual_keys(self) -> None:
        tool_detail = BY_PATH["ui.tool_detail"]
        self.assertEqual(tool_detail.default, "compact")
        self.assertEqual(tool_detail.apply, APPLY_IMMEDIATE)
        self.assertEqual(coerce(tool_detail, "verbose"), "verbose")
        with self.assertRaises(ValueError):
            coerce(tool_detail, "chatty")
        motion = BY_PATH["ui.motion"]
        self.assertEqual(motion.default, "full")
        self.assertEqual(motion.apply, APPLY_IMMEDIATE)
        self.assertEqual(coerce(motion, "none"), "none")
        with self.assertRaises(ValueError):
            coerce(motion, "turbo")
        theme = BY_PATH["ui.theme"]
        self.assertEqual(theme.apply, APPLY_IMMEDIATE)
        for name in ("default", "contrast", "neon", "light", "ansi"):
            self.assertEqual(coerce(theme, name), name)
        with self.assertRaises(ValueError):
            coerce(theme, "solarized")
