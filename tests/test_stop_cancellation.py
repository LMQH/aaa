"""第 16 项：彻底停止——工具子进程协作取消与后台任务取消。"""

import asyncio
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agno.agent import Agent
from agno.run import RunContext
from agno.run.cancel import cancel_run, cleanup_run, register_run
from fixtures import FakeModel, text, tool_call

from aaa.boundary.policy import MODE_FULL, sandbox_policy
from aaa.cli.controller import Controller
from aaa.cli.run import stream_run
from aaa.sandbox._posix import run_sandboxed_posix
from aaa.sandbox.types import SandboxProbe
from aaa.tools.builtin.powershell import PowerShellTools, find_powershell
from aaa.tools.builtin.processes import ProcessTools

_SLEEP_SCRIPT = "import os,time;open({path!r},'w').write(str(os.getpid()));time.sleep(30)"


def _pid_running(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


@unittest.skipIf(os.name == "nt", "POSIX 进程组取消用例")
class PosixToolCancellationTest(unittest.TestCase):
    def test_sandboxed_posix_cancel_kills_process_group_and_returns_cancelled(self) -> None:
        with tempfile.TemporaryDirectory(prefix="aaa-cancel-") as tmp:
            pid_file = Path(tmp) / "pid"
            cancel = threading.Event()
            timer = threading.Timer(0.25, cancel.set)
            timer.start()
            try:
                started = time.monotonic()
                result = run_sandboxed_posix(
                    probe_fn=lambda: SandboxProbe(available=True, backend="test"),
                    wrap_fn=lambda argv, *, cwd, policy: list(argv),
                    unavailable_stderr_fn=lambda err: False,
                    argv=[sys.executable, "-c", _SLEEP_SCRIPT.format(path=str(pid_file))],
                    cwd=Path(tmp),
                    policy=sandbox_policy(MODE_FULL, Path(tmp)),
                    timeout=30,
                    cancel_check=cancel.is_set,
                )
                elapsed = time.monotonic() - started
            finally:
                timer.cancel()
            self.assertEqual(result.status, "cancelled")
            self.assertLess(elapsed, 2.0)
            pid = int(pid_file.read_text().strip())
            self.assertFalse(_pid_running(pid), "取消后不应留下子进程")

    def test_shell_tool_cancel_via_injected_run_context(self) -> None:
        run_id = f"cancel-{time.time_ns()}"
        register_run(run_id)
        self.addCleanup(cleanup_run, run_id)
        cancel = threading.Timer(0.25, cancel_run, args=(run_id,))
        cancel.start()
        try:
            with tempfile.TemporaryDirectory(prefix="aaa-cancel-tool-") as tmp:
                tools = ProcessTools(base_dir=Path(tmp), timeout_seconds=30)
                started = time.monotonic()
                result = tools.run_shell_command(
                    [sys.executable, "-c", "import time; time.sleep(30)"],
                    run_context=RunContext(run_id=run_id, session_id="s1", user_id="u1"),
                )
                elapsed = time.monotonic() - started
            self.assertIn("已取消", result)
            self.assertLess(elapsed, 2.0)
        finally:
            cancel.cancel()

    @unittest.skipUnless(find_powershell() is not None, "需要 PowerShell")
    def test_powershell_tool_cancel_via_injected_run_context(self) -> None:
        run_id = f"cancel-ps-{time.time_ns()}"
        register_run(run_id)
        self.addCleanup(cleanup_run, run_id)
        cancel = threading.Timer(0.25, cancel_run, args=(run_id,))
        cancel.start()
        try:
            with tempfile.TemporaryDirectory(prefix="aaa-cancel-ps-") as tmp:
                tools = PowerShellTools(base_dir=Path(tmp), timeout_seconds=30)
                started = time.monotonic()
                result = tools.run_powershell(
                    "Start-Sleep -Seconds 30",
                    run_context=RunContext(run_id=run_id, session_id="s1", user_id="u1"),
                )
                elapsed = time.monotonic() - started
            self.assertIn("已取消", result)
            self.assertLess(elapsed, 2.0)
        finally:
            cancel.cancel()


@unittest.skipIf(os.name == "nt", "POSIX 进程组取消用例")
class AgnoToolCancellationIntegrationTest(unittest.TestCase):
    def test_cancelling_agent_run_stops_foreground_shell_tool_quickly(self) -> None:
        with tempfile.TemporaryDirectory(prefix="aaa-cancel-agent-") as tmp:
            pid_file = Path(tmp) / "pid"
            script = _SLEEP_SCRIPT.format(path=str(pid_file))
            tools = ProcessTools(base_dir=Path(tmp), timeout_seconds=30)
            agent = Agent(
                model=FakeModel([
                    tool_call("run_shell_command", {"args": [sys.executable, "-c", script]}),
                    text("done"),
                ]),
                tools=[tools],
                telemetry=False,
            )
            handle = {}
            tool_started = threading.Event()
            outcome = {}

            class Emitter:
                def event(self, kind, **data):
                    if kind == "tool_start" and data.get("tool") == "run_shell_command":
                        tool_started.set()

                def ask_approval(self, *args, **kwargs):
                    return False

                def close(self):
                    pass

            def worker():
                outcome["summary"] = stream_run(
                    agent, "run", "s-cancel", emitter=Emitter(), handle=handle,
                )

            thread = threading.Thread(target=worker, daemon=True)
            thread.start()
            self.assertTrue(tool_started.wait(5), "工具未开始执行")
            started = time.monotonic()
            agent.cancel_run(handle["run_id"])
            thread.join(timeout=5)
            elapsed = time.monotonic() - started
            self.assertFalse(thread.is_alive(), "取消后运行线程未结束")
            self.assertLess(elapsed, 2.0)
            self.assertTrue(outcome["summary"].get("cancelled"))
            pid = int(pid_file.read_text().strip())
            self.assertFalse(_pid_running(pid), "取消后不应留下工具子进程")


class _FakeBackground:
    def __init__(self):
        self.interrupted = 0
        self.cancelled_owners = []

    def reset_wait(self):
        pass

    def interrupt_wait(self):
        self.interrupted += 1

    def cancel_owner(self, owner):
        self.cancelled_owners.append(owner)


class ControllerBackgroundCancelTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.background = _FakeBackground()
        self.state = SimpleNamespace(
            session_id="s1",
            delegation_owner=("u1", "s1"),
            background_delegation=self.background,
            runnable=SimpleNamespace(cancel_run=lambda **kwargs: None),
        )
        self.controller = Controller(
            self.state, asyncio.get_running_loop(), lambda summary: None,
            lambda *args: None, lambda: None,
        )

    async def _finish(self, release):
        release.set()
        await asyncio.wait_for(self.controller.done.wait(), 2)

    async def test_cancel_stops_background_delegations_and_managed_jobs(self) -> None:
        release = threading.Event()
        self.controller.start(lambda emitter, handle: (release.wait(2), {"cancelled": True})[1], "old")
        with mock.patch("aaa.cli.controller.shutdown_all_managed_jobs") as shutdown:
            self.controller.cancel()
        self.assertEqual(self.background.cancelled_owners, [("u1", "s1")])
        self.assertGreaterEqual(self.background.interrupted, 1)
        self.assertTrue(shutdown.called)
        await self._finish(release)

    async def test_stop_and_send_also_cancels_background_work(self) -> None:
        release = threading.Event()
        self.controller.start(lambda emitter, handle: (release.wait(2), {"cancelled": True})[1], "old")
        with mock.patch("aaa.cli.controller.shutdown_all_managed_jobs") as shutdown:
            self.assertTrue(self.controller.stop_and_send("new direction"))
        self.assertEqual(self.background.cancelled_owners, [("u1", "s1")])
        self.assertGreaterEqual(self.background.interrupted, 1)
        self.assertTrue(shutdown.called)
        await self._finish(release)


if __name__ == "__main__":
    unittest.main()
