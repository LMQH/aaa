"""统一前台子进程与沙箱执行 seam（run_managed_subprocess / kill_process_tree / run_foreground_command / workflow）。"""

import asyncio
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agno.run import RunContext
from agno.run.cancel import cancel_run, cleanup_run, register_run
from agno.workflow import StepInput

from aaa.boundary.policy import MODE_FULL, MODE_WRITE, sandbox_policy
from aaa.config.settings import Settings
from aaa.sandbox import SandboxProbe, SandboxResult
from aaa.sandbox._process import (
    _CREATE_NEW_PROCESS_GROUP,
    kill_process_tree,
    run_managed_subprocess,
)
from aaa.tools.builtin._sandbox_exec import CANCELLED_ERROR, run_foreground_command
from aaa.tools.builtin.powershell import PowerShellTools
from aaa.workflow.assembly import assemble_workflow
from aaa.workflow.registry import WorkflowRegistry


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _wait_pid_gone(pid: int, timeout: float = 2.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return True
        time.sleep(0.02)
    return not _pid_alive(pid)


class ManagedSubprocessTest(unittest.TestCase):
    def test_normal_output_stdin_env_and_nonzero_exit(self) -> None:
        with tempfile.TemporaryDirectory(prefix="aaa-fg-ok-") as tmp:
            res = run_managed_subprocess(
                [
                    sys.executable,
                    "-c",
                    "import os, sys; data = sys.stdin.read().strip(); print(f'{os.environ.get(\"AAA_TEST_ENV\")}:{data}')",
                ],
                cwd=Path(tmp),
                timeout=10,
                max_output_bytes=4096,
                stdin_data=b"hello-in\n",
                env={**os.environ, "AAA_TEST_ENV": "env-ok"},
            )
            self.assertEqual(res.status, "ok")
            self.assertEqual(res.exit_code, 0)
            self.assertEqual(res.stdout.decode("utf-8").strip(), "env-ok:hello-in")

            bad = run_managed_subprocess(
                [sys.executable, "-c", "import sys; sys.stderr.write('boom\\n'); sys.exit(5)"],
                cwd=Path(tmp),
                timeout=10,
                max_output_bytes=4096,
            )
            self.assertEqual(bad.status, "ok")
            self.assertEqual(bad.exit_code, 5)
            self.assertIn(b"boom", bad.stderr)

    @unittest.skipIf(os.name == "nt", "POSIX 进程树超时清理用例")
    def test_timeout_kills_process_tree_without_orphans(self) -> None:
        with tempfile.TemporaryDirectory(prefix="aaa-fg-timeout-") as tmp:
            child_pid_file = Path(tmp) / "child.pid"
            script = (
                "import subprocess, sys, time\n"
                "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
                f"open({str(child_pid_file)!r}, 'w').write(str(p.pid))\n"
                "time.sleep(60)\n"
            )
            started = time.monotonic()
            res = run_managed_subprocess(
                [sys.executable, "-c", script],
                cwd=Path(tmp),
                timeout=0.35,
                max_output_bytes=4096,
            )
            elapsed = time.monotonic() - started
            self.assertEqual(res.status, "failed")
            self.assertIn("timeout", (res.reason or "").lower())
            self.assertLess(elapsed, 3.0)
            self.assertTrue(child_pid_file.exists(), "子进程未成功启动")
            child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
            self.assertTrue(_wait_pid_gone(child_pid), f"超时后孤儿进程 {child_pid} 仍存活")

    @unittest.skipIf(os.name == "nt", "POSIX 协作取消与 SIGKILL 兜底用例")
    def test_cancel_kills_process_tree_even_when_ignoring_sigterm(self) -> None:
        with tempfile.TemporaryDirectory(prefix="aaa-fg-cancel-") as tmp:
            grandchild_pid_file = Path(tmp) / "grandchild.pid"
            grandchild_code = (
                "import signal, time; "
                "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                "time.sleep(60)"
            )
            script = (
                "import signal, subprocess, sys, time\n"
                "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                f"p = subprocess.Popen([sys.executable, '-c', {grandchild_code!r}])\n"
                f"open({str(grandchild_pid_file)!r}, 'w').write(str(p.pid))\n"
                "time.sleep(60)\n"
            )
            cancel = threading.Event()

            def trigger() -> None:
                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline and not grandchild_pid_file.exists():
                    time.sleep(0.02)
                cancel.set()

            watcher = threading.Thread(target=trigger, daemon=True)
            watcher.start()
            started = time.monotonic()
            res = run_managed_subprocess(
                [sys.executable, "-c", script],
                cwd=Path(tmp),
                timeout=30,
                max_output_bytes=4096,
                cancel_check=cancel.is_set,
            )
            elapsed = time.monotonic() - started
            watcher.join(timeout=2.0)

            self.assertEqual(res.status, "cancelled")
            self.assertLess(elapsed, 3.0)
            self.assertTrue(grandchild_pid_file.exists(), "孙进程未成功启动")
            grandchild_pid = int(grandchild_pid_file.read_text(encoding="utf-8").strip())
            self.assertTrue(
                _wait_pid_gone(grandchild_pid),
                f"取消后忽略 SIGTERM 的孙进程 {grandchild_pid} 未被 SIGKILL 清理",
            )

    def test_max_output_bytes_truncates_stdout_and_stderr(self) -> None:
        with tempfile.TemporaryDirectory(prefix="aaa-fg-trunc-") as tmp:
            res = run_managed_subprocess(
                [
                    sys.executable,
                    "-c",
                    "import sys; sys.stdout.write('A' * 3000); sys.stderr.write('B' * 3000)",
                ],
                cwd=Path(tmp),
                timeout=10,
                max_output_bytes=200,
            )
            self.assertEqual(res.status, "ok")
            self.assertEqual(res.exit_code, 0)
            self.assertEqual(res.stdout, b"A" * 200 + b"\n[output truncated]")
            self.assertEqual(res.stderr, b"B" * 200 + b"\n[output truncated]")

    def test_windows_kill_process_tree_calls_taskkill_and_falls_back_to_kill(self) -> None:
        proc_ok = mock.MagicMock()
        proc_ok.pid = 4321
        proc_ok.poll.return_value = None

        with (
            mock.patch("aaa.sandbox._process.os.name", "nt"),
            mock.patch(
                "aaa.sandbox._process.subprocess.run",
                return_value=SimpleNamespace(returncode=0),
            ) as run_mock,
        ):
            kill_process_tree(proc_ok)
            run_mock.assert_called_once()
            self.assertEqual(run_mock.call_args.args[0], ["taskkill", "/PID", "4321", "/T", "/F"])
            proc_ok.kill.assert_not_called()

        proc_fallback = mock.MagicMock()
        proc_fallback.pid = 9876
        proc_fallback.poll.return_value = None

        with (
            mock.patch("aaa.sandbox._process.os.name", "nt"),
            mock.patch(
                "aaa.sandbox._process.subprocess.run",
                side_effect=FileNotFoundError("taskkill missing"),
            ) as run_mock,
        ):
            kill_process_tree(proc_fallback)
            run_mock.assert_called_once()
            self.assertEqual(run_mock.call_args.args[0], ["taskkill", "/PID", "9876", "/T", "/F"])
            proc_fallback.kill.assert_called_once()


class PowerShellForegroundSeamTest(unittest.TestCase):
    def test_powershell_windows_timeout_uses_unified_kill_process_tree(self) -> None:
        fake_proc = mock.MagicMock()
        fake_proc.pid = 5511
        fake_proc.returncode = 1
        fake_proc.poll.return_value = None
        fake_proc.communicate.side_effect = [
            subprocess.TimeoutExpired(["pwsh"], 1),
            (b"", b""),
        ]

        with tempfile.TemporaryDirectory(prefix="aaa-ps-win-") as tmp:
            tools = PowerShellTools(
                executable=sys.executable,
                base_dir=Path(tmp),
                timeout_seconds=1,
            )
            with (
                mock.patch("aaa.sandbox._process.os.name", "nt"),
                mock.patch("aaa.sandbox._process.subprocess.Popen", return_value=fake_proc) as popen_mock,
                mock.patch(
                    "aaa.sandbox._process.subprocess.run",
                    return_value=SimpleNamespace(returncode=0),
                ) as taskkill_mock,
            ):
                out = tools.run_powershell("Start-Sleep -Seconds 30")

            self.assertEqual(out, "Error: timeout after 1s")
            popen_kwargs = popen_mock.call_args.kwargs
            self.assertTrue(popen_kwargs.get("creationflags", 0) & _CREATE_NEW_PROCESS_GROUP)
            taskkill_mock.assert_called_once()
            self.assertEqual(
                taskkill_mock.call_args.args[0],
                ["taskkill", "/PID", "5511", "/T", "/F"],
            )

    def test_powershell_windows_cancel_uses_unified_kill_process_tree(self) -> None:
        released = threading.Event()
        fake_proc = mock.MagicMock()
        fake_proc.pid = 6622
        fake_proc.returncode = 1
        fake_proc.poll.side_effect = lambda: None if not released.is_set() else 1

        def fake_communicate(input=None, timeout=None):
            released.wait(timeout=3.0)
            return b"", b""

        fake_proc.communicate.side_effect = fake_communicate

        def fake_taskkill(argv, **kwargs):
            released.set()
            return SimpleNamespace(returncode=0)

        run_id = f"ps-win-cancel-{time.time_ns()}"
        register_run(run_id)
        self.addCleanup(cleanup_run, run_id)
        timer = threading.Timer(0.1, cancel_run, args=(run_id,))
        timer.start()
        try:
            with tempfile.TemporaryDirectory(prefix="aaa-ps-win-cancel-") as tmp:
                tools = PowerShellTools(
                    executable=sys.executable,
                    base_dir=Path(tmp),
                    timeout_seconds=10,
                )
                with (
                    mock.patch("aaa.sandbox._process.os.name", "nt"),
                    mock.patch("aaa.sandbox._process.subprocess.Popen", return_value=fake_proc),
                    mock.patch(
                        "aaa.sandbox._process.subprocess.run",
                        side_effect=fake_taskkill,
                    ) as taskkill_mock,
                ):
                    out = tools.run_powershell(
                        "Start-Sleep -Seconds 30",
                        run_context=RunContext(run_id=run_id, session_id="s1", user_id="u1"),
                    )
        finally:
            timer.cancel()

        self.assertEqual(out, CANCELLED_ERROR)
        taskkill_mock.assert_called_once()
        self.assertEqual(
            taskkill_mock.call_args.args[0],
            ["taskkill", "/PID", "6622", "/T", "/F"],
        )

    def test_run_foreground_command_deduplicates_truncation_marker_and_applies_tail(self) -> None:
        with tempfile.TemporaryDirectory(prefix="aaa-fg-fmt-") as tmp:
            out = run_foreground_command(
                "run_shell_command",
                {"args": ["python"]},
                [sys.executable, "-c", "for i in range(50): print(f'line-{i:02d}-' + 'x' * 20)"],
                cwd=Path(tmp),
                policy=sandbox_policy(MODE_FULL, Path(tmp)),
                sandbox=None,
                timeout_seconds=10,
                max_output_bytes=120,
                tail=3,
            )
            self.assertEqual(out.count("[output truncated]"), 1)
            self.assertLessEqual(len(out.split("\n")), 3)


class WorkflowCommandCancellationTest(unittest.TestCase):
    def _make_factory(self, base: Path, *, sandbox=None, sandbox_available: bool = True):
        return SimpleNamespace(
            base=base,
            settings=Settings({"tools.shell_timeout": 30, "tools.shell_output_bytes": 4096, "tools.shell_tail": 50}),
            sandbox=sandbox,
            sandbox_available=sandbox_available,
            approval="never",
            ask_approval=None,
        )

    @unittest.skipIf(os.name == "nt", "POSIX workflow 命令步骤取消用例")
    def test_workflow_command_step_cancels_in_flight_via_cancel_id_and_run_context(self) -> None:
        with tempfile.TemporaryDirectory(prefix="aaa-wf-cancel-") as tmp:
            base = Path(tmp).resolve()
            registry = WorkflowRegistry(base / "workflows")
            factory = self._make_factory(base)
            policy = sandbox_policy(MODE_FULL, base)

            for via in ("cancel_id", "run_context"):
                pid_file = base / f"wf-{via}.pid"
                py_code = (
                    "import os, time; "
                    f"open({str(pid_file)!r}, 'w').write(str(os.getpid())); "
                    "time.sleep(30)"
                )
                definition = {
                    "name": f"wf_{via}",
                    "steps": [
                        {
                            "kind": "command",
                            "name": "wait_step",
                            "command": f'"{sys.executable}" -c "{py_code}"',
                        }
                    ],
                }
                run_id = f"wf-cancel-{via}-{time.time_ns()}"
                register_run(run_id)
                self.addCleanup(cleanup_run, run_id)

                wf, cleanup = assemble_workflow(
                    definition,
                    registry=registry,
                    saved_entry=None,
                    factory=factory,
                    parent_policy=policy,
                    reasons=[],
                    channels={},
                    cancel_id=run_id if via == "cancel_id" else None,
                )
                try:
                    step = wf.steps[0]
                    run_ctx = (
                        RunContext(run_id=run_id, session_id="s-wf", user_id="u1")
                        if via == "run_context"
                        else None
                    )

                    def trigger(target_file=pid_file, rid=run_id) -> None:
                        deadline = time.monotonic() + 3.0
                        while time.monotonic() < deadline and not target_file.exists():
                            time.sleep(0.02)
                        cancel_run(rid)

                    watcher = threading.Thread(target=trigger, daemon=True)
                    watcher.start()
                    started = time.monotonic()
                    if run_ctx is not None:
                        out = asyncio.run(step.executor(StepInput(input="go"), run_context=run_ctx))
                    else:
                        out = asyncio.run(step.executor(StepInput(input="go")))
                    elapsed = time.monotonic() - started
                    watcher.join(timeout=2.0)

                    self.assertFalse(out.success, via)
                    self.assertEqual(out.error, "cancelled", via)
                    self.assertTrue(out.stop, via)
                    self.assertLess(elapsed, 3.0, via)
                    self.assertTrue(pid_file.exists(), f"{via}: 命令子进程未启动")
                    pid = int(pid_file.read_text(encoding="utf-8").strip())
                    self.assertTrue(_wait_pid_gone(pid), f"{via}: 取消后子进程 {pid} 仍存活")
                finally:
                    if cleanup:
                        cleanup()

    def test_workflow_command_step_passes_cancel_check_to_sandbox_run(self) -> None:
        seen_cancel_checks = []

        class _CancelAwareSandbox:
            def probe(self) -> SandboxProbe:
                return SandboxProbe(available=True, backend="stub")

            def wrap_argv(self, argv, *, cwd, policy):
                return list(argv)

            def run(self, argv, *, cwd, policy, env=None, stdin=None, timeout=None, cancel_check=None):
                seen_cancel_checks.append(cancel_check)
                return SandboxResult(status="cancelled", reason="cancelled by user")

        with tempfile.TemporaryDirectory(prefix="aaa-wf-sb-cancel-") as tmp:
            base = Path(tmp).resolve()
            registry = WorkflowRegistry(base / "workflows")
            factory = self._make_factory(base, sandbox=_CancelAwareSandbox(), sandbox_available=True)
            policy = sandbox_policy(MODE_WRITE, base)
            definition = {
                "name": "wf_sb_cancel",
                "steps": [{"kind": "command", "name": "sb_step", "command": "echo hi"}],
            }
            run_id = f"wf-sb-{time.time_ns()}"
            register_run(run_id)
            self.addCleanup(cleanup_run, run_id)

            wf, cleanup = assemble_workflow(
                definition,
                registry=registry,
                saved_entry=None,
                factory=factory,
                parent_policy=policy,
                reasons=[],
                channels={},
            )
            try:
                step = wf.steps[0]
                run_ctx = RunContext(run_id=run_id, session_id="s-sb", user_id="u1")
                out = asyncio.run(step.executor(StepInput(input="go"), run_context=run_ctx))
                self.assertEqual(len(seen_cancel_checks), 1)
                self.assertTrue(callable(seen_cancel_checks[0]))
                self.assertFalse(seen_cancel_checks[0]())
                cancel_run(run_id)
                self.assertTrue(seen_cancel_checks[0]())
                self.assertFalse(out.success)
                self.assertEqual(out.error, "cancelled")
                self.assertTrue(out.stop)
            finally:
                if cleanup:
                    cleanup()


if __name__ == "__main__":
    unittest.main()
