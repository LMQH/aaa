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

    async def test_cancel_aborts_cancel_scope_even_before_run_id(self) -> None:
        release = threading.Event()
        self.controller.start(lambda emitter, handle: (release.wait(2), {"cancelled": True})[1], "hi")
        scope = self.controller.handle["cancel_scope"]
        self.assertFalse(scope.aborted)
        with mock.patch("aaa.cli.controller.shutdown_all_managed_jobs"):
            self.controller.cancel()
        self.assertTrue(scope.aborted)
        await self._finish(release)

    async def test_stopping_label_reflects_stage_and_gentle_mode(self) -> None:
        release = threading.Event()
        self.controller.start(lambda emitter, handle: (release.wait(2), {"cancelled": True})[1], "hi")
        self.controller.stage = "prefill"
        with mock.patch("aaa.cli.controller.shutdown_all_managed_jobs"):
            self.controller.cancel()
        self.assertEqual(self.controller.stopping_label(), "正在停止（断开模型连接）…")

        self.controller.stage = "tooling"
        self.controller.current_tool = "run_shell_command"
        self.assertEqual(self.controller.stopping_label(), "正在停止（终止 run_shell_command）…")

        self.controller.handle["cancel_gentle"] = True
        self.assertEqual(
            self.controller.stopping_label(),
            "等待 run_shell_command 结束后打断并发送…（Esc 立即打断）",
        )
        self.controller.stage = "prefill"
        self.controller.current_tool = None
        self.assertEqual(
            self.controller.stopping_label(),
            "等待当前步骤结束后打断并发送…（Esc 立即打断）",
        )
        await self._finish(release)


class AbortableModelTransportTests(unittest.TestCase):
    """可中止模型传输层：消灭双重重试、亚秒级断连、连接池复用与并发隔离。"""

    def test_build_model_disables_sdk_retries_and_injects_sync_http_client(self) -> None:
        import httpx

        from aaa.config.settings import Settings
        from aaa.model.provider import (
            Channel,
            ChannelModel,
            build_model,
            build_title_model,
        )

        settings = Settings()
        openai_channel = Channel(
            id="local",
            name="Local",
            api="openai-completions",
            base_url="http://127.0.0.1:11434/v1",
            api_key="local",
            models=(ChannelModel(id="m1", context_window=32768),),
        )
        sync_model = build_model(openai_channel, openai_channel.models[0], settings)
        self.assertEqual(sync_model.max_retries, 0)
        self.assertIsInstance(sync_model.http_client, httpx.Client)
        sync_model.http_client.close()

        async_model = build_model(openai_channel, openai_channel.models[0], settings, http_mode="async")
        self.assertEqual(async_model.max_retries, 0)
        self.assertIsNone(async_model.http_client)

        title_model = build_title_model(openai_channel, openai_channel.models[0])
        self.assertEqual(title_model.max_retries, 0)
        self.assertIsInstance(title_model.http_client, httpx.Client)
        title_model.http_client.close()

        anthropic_channel = Channel(
            id="anthropic",
            name="Anthropic",
            api="anthropic",
            base_url="https://api.anthropic.com",
            api_key="sk-ant-test",
            models=(ChannelModel(id="claude-sonnet-4-5", context_window=200000),),
        )
        claude_model = build_model(anthropic_channel, anthropic_channel.models[0], settings)
        self.assertEqual((claude_model.client_params or {}).get("max_retries"), 0)
        self.assertIsInstance(claude_model.http_client, httpx.Client)
        claude_model.http_client.close()

    def test_abort_in_flight_prefill_and_mid_stream_with_zero_retry_and_pool_recovery(self) -> None:
        import http.server

        from agno.agent import Agent
        from agno.run.cancel import cancel_run

        from aaa.cli.run import PlainEmitter, stream_run
        from aaa.config.settings import Settings
        from aaa.model.provider import Channel, ChannelModel, build_model
        from aaa.model.transport import CancelScope

        state = {"mode": "ok", "requests": 0}
        entered = threading.Event()
        release_server = threading.Event()

        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                return

            def do_POST(self):
                state["requests"] += 1
                length = int(self.headers.get("Content-Length", "0"))
                if length:
                    self.rfile.read(length)
                mode = state["mode"]
                chunk1 = (
                    b'data: {"id":"1","object":"chat.completion.chunk","choices":'
                    b'[{"index":0,"delta":{"role":"assistant","content":"hi "}}]}\n\n'
                )
                chunk2 = (
                    b'data: {"id":"1","object":"chat.completion.chunk","choices":'
                    b'[{"index":0,"delta":{"content":"done"},"finish_reason":"stop"}]}\n\n'
                    b"data: [DONE]\n\n"
                )
                if mode == "hang_prefill":
                    entered.set()
                    release_server.wait(8.0)
                    return
                if mode == "hang_mid_stream":
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    self.wfile.write(f"{len(chunk1):x}\r\n".encode() + chunk1 + b"\r\n")
                    self.wfile.flush()
                    entered.set()
                    release_server.wait(8.0)
                    return
                body = chunk1 + chunk2
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                self.wfile.flush()

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()

        settings = Settings()
        settings.set("model.retries", "2")
        settings.set("model.retry_delay", "2.0")
        channel = Channel(
            id="local",
            name="Local",
            api="openai-completions",
            base_url=f"http://127.0.0.1:{port}/v1",
            api_key="local",
            models=(ChannelModel(id="mock-model", context_window=32768),),
        )
        model = build_model(channel, channel.models[0], settings)
        agent = Agent(model=model, telemetry=False)

        try:
            def run_once(mode: str, *, abort_on_enter: bool = False) -> tuple[dict, float]:
                state["mode"] = mode
                state["requests"] = 0
                entered.clear()
                release_server.clear()
                scope = CancelScope()
                handle = {
                    "run_id": None,
                    "cancel_requested": False,
                    "cancel_gentle": False,
                    "cancel_native": False,
                    "cancel_scope": scope,
                }
                result_box: dict = {}

                def worker() -> None:
                    result_box["summary"] = stream_run(
                        agent,
                        "hello",
                        session_id="s-transport",
                        approved=set(),
                        emitter=PlainEmitter(),
                        handle=handle,
                    )

                started = time.monotonic()
                thread = threading.Thread(target=worker)
                thread.start()
                if abort_on_enter:
                    self.assertTrue(entered.wait(3.0), f"server did not receive request for {mode}")
                    handle["cancel_requested"] = True
                    if handle["run_id"]:
                        cancel_run(handle["run_id"])
                    scope.abort()
                thread.join(timeout=4.0)
                elapsed = time.monotonic() - started
                release_server.set()
                self.assertFalse(thread.is_alive(), f"worker hung on mode={mode}")
                return result_box["summary"], elapsed

            ok1, _ = run_once("ok")
            self.assertEqual(ok1["content"], "hi done")
            self.assertFalse(ok1.get("error"))

            prefill_summary, prefill_dt = run_once("hang_prefill", abort_on_enter=True)
            self.assertTrue(prefill_summary.get("cancelled"), prefill_summary)
            self.assertEqual(state["requests"], 1)
            self.assertLess(prefill_dt, 1.5)

            # 取消后同一连接池立刻发正常请求必须成功
            ok2, _ = run_once("ok")
            self.assertEqual(ok2["content"], "hi done")
            self.assertFalse(ok2.get("error"))

            mid_summary, mid_dt = run_once("hang_mid_stream", abort_on_enter=True)
            self.assertTrue(mid_summary.get("cancelled"), mid_summary)
            self.assertEqual(state["requests"], 1)
            self.assertLess(mid_dt, 1.5)

            ok3, _ = run_once("ok")
            self.assertEqual(ok3["content"], "hi done")
            self.assertFalse(ok3.get("error"))
        finally:
            release_server.set()
            server.shutdown()
            server.server_close()
            if model.http_client is not None:
                model.http_client.close()

    def test_cancel_scope_isolates_concurrent_requests_on_shared_client(self) -> None:
        import http.server

        from aaa.model.transport import (
            CancelScope,
            build_abortable_http_client,
            use_cancel_scope,
        )

        a_entered = threading.Event()
        b_entered = threading.Event()
        release_a = threading.Event()
        release_b = threading.Event()

        class _Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                return

            def do_GET(self):
                if self.path == "/a":
                    a_entered.set()
                    release_a.wait(5.0)
                    body = b"A"
                else:
                    b_entered.set()
                    release_b.wait(5.0)
                    body = b"B"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()

        client = build_abortable_http_client(timeout=10.0)
        scope_a = CancelScope()
        scope_b = CancelScope()
        outcomes: dict[str, object] = {}

        def call(name: str, path: str, scope: CancelScope) -> None:
            try:
                with use_cancel_scope(scope):
                    resp = client.get(f"http://127.0.0.1:{port}{path}")
                    outcomes[name] = resp.text
            except BaseException as exc:
                outcomes[name] = type(exc).__name__

        try:
            ta = threading.Thread(target=call, args=("a", "/a", scope_a))
            tb = threading.Thread(target=call, args=("b", "/b", scope_b))
            ta.start()
            tb.start()
            self.assertTrue(a_entered.wait(3.0))
            self.assertTrue(b_entered.wait(3.0))

            scope_a.abort()
            ta.join(timeout=2.0)
            self.assertFalse(ta.is_alive())
            self.assertEqual(outcomes.get("a"), "KeyboardInterrupt")

            release_b.set()
            tb.join(timeout=2.0)
            self.assertFalse(tb.is_alive())
            self.assertEqual(outcomes.get("b"), "B")
        finally:
            release_a.set()
            release_b.set()
            server.shutdown()
            server.server_close()
            client.close()

    def test_windows_select_slice_wakes_blocked_read_without_socket_shutdown_wakeup(self) -> None:
        import socket

        import httpcore

        from aaa.model import transport as transport_mod
        from aaa.model.transport import (
            CancelScope,
            _TrackedSyncStream,
            use_cancel_scope,
        )

        # 模拟 Windows Winsock：shutdown 不会唤醒阻塞 recv，全靠 _wait_readable_with_cancel 切片退出。
        sock_a, sock_b = socket.socketpair()
        try:
            class _FakeStream(httpcore.NetworkStream):
                def read(self, max_bytes: int, timeout=None) -> bytes:
                    return sock_a.recv(max_bytes)

                def write(self, buffer: bytes, timeout=None) -> None:
                    sock_a.sendall(buffer)

                def close(self) -> None:
                    sock_a.close()

                def start_tls(self, ssl_context, server_hostname=None, timeout=None):
                    return self

                def get_extra_info(self, info: str):
                    return sock_a if info == "socket" else None

            tracked = _TrackedSyncStream(_FakeStream())
            scope = CancelScope()
            result: dict[str, object] = {}

            def reader() -> None:
                try:
                    with use_cancel_scope(scope):
                        result["data"] = tracked.read(16, timeout=5.0)
                except BaseException as exc:
                    result["exc"] = type(exc).__name__

            with (
                mock.patch.object(transport_mod.os, "name", "nt"),
                mock.patch.object(transport_mod, "_shutdown_socket", lambda _s: None),
            ):
                t = threading.Thread(target=reader)
                started = time.monotonic()
                t.start()
                time.sleep(0.12)
                scope.abort()
                t.join(timeout=2.0)
                elapsed = time.monotonic() - started

            self.assertFalse(t.is_alive())
            self.assertLess(elapsed, 1.0)
            self.assertEqual(result.get("exc"), "ReadError")
        finally:
            sock_a.close()
            sock_b.close()


if __name__ == "__main__":
    unittest.main()
