"""Offline lifecycle checks for the public CLI stream entry points."""

import contextlib
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from unittest.mock import patch

from agno.models.response import ToolExecution
from agno.run import agent as agent_events
from agno.run.agent import (
    RunCancelledEvent,
    RunCompletedEvent,
    RunContentEvent,
    RunPausedEvent,
    RunStartedEvent,
    ToolCallCompletedEvent,
    ToolCallErrorEvent,
    ToolCallStartedEvent,
)
from fixtures import FakeModel, text

from aaa.cli.args import parse_args
from aaa.cli.run import (
    HumanEmitter,
    JsonEmitter,
    PlainEmitter,
    _RunContextScopes,
    approve_requirements,
    stream_continue,
    stream_run,
)


class Emitter:
    def __init__(self):
        self.events = []
        self.closed = False

    def event(self, kind, **data):
        self.events.append((kind, data))

    def ask_approval(self, name, args, description=None, allow_always=True, mandatory=False):
        return False

    def close(self):
        self.closed = True


class Agent:
    def __init__(self, events, cancel_error=None):
        self.events = events
        self.cancel_error = cancel_error
        self.cancelled = []
        self.calls = []

    def run(self, text, **kwargs):
        self.calls.append(("run", text, kwargs))
        return iter(self.events)

    def continue_run(self, **kwargs):
        self.calls.append(("continue", kwargs))
        return iter(self.events)

    def cancel_run(self, run_id):
        self.cancelled.append(run_id)
        if self.cancel_error:
            raise self.cancel_error
        return False  # Agno can store intent even if registration is not yet visible.


class LifecycleTests(unittest.TestCase):
    def test_cancel_before_first_id_uses_native_event_not_completed(self):
        handle = {"run_id": None, "cancel_requested": True}
        agent = Agent([
            RunStartedEvent(run_id="r1"),
            RunContentEvent(run_id="r1", content="partial"),
            RunCancelledEvent(run_id="r1"),
            RunCompletedEvent(run_id="r1"),
        ])
        emitter = Emitter()
        result = stream_run(agent, "hello", "s1", emitter=emitter, user_id="u1", handle=handle)
        self.assertEqual(handle["run_id"], "r1")
        self.assertEqual(agent.cancelled, ["r1"])
        self.assertEqual(agent.calls[0][2]["user_id"], "u1")
        self.assertTrue(result["cancelled"])
        self.assertEqual(result["content"], "partial")
        self.assertTrue(any(kind == "warning" and "未确认保存" in data["message"]
                            for kind, data in emitter.events))
        self.assertTrue(emitter.closed)

    def test_late_cancel_does_not_invent_cancelled_terminal(self):
        handle = {"run_id": None, "cancel_requested": False}
        agent = Agent([])

        def events():
            yield RunStartedEvent(run_id="r2")
            self.assertEqual(handle["run_id"], "r2")
            handle["cancel_requested"] = True
            agent.cancel_run(run_id=handle["run_id"])
            yield RunContentEvent(run_id="r2", content="visible")

        agent.events = events()
        emitter = Emitter()
        result = stream_run(agent, "hello", "s", emitter=emitter, handle=handle)
        self.assertEqual(agent.cancelled, ["r2"])
        self.assertTrue(result["error"])
        self.assertFalse(result.get("cancelled", False))
        self.assertIn("未收到运行终态", [d["message"] for k, d in emitter.events if k == "error"][0])

    def test_completion_after_request_remains_completion(self):
        handle = {"run_id": None, "cancel_requested": True}
        agent = Agent([RunCompletedEvent(run_id="r")])
        result = stream_run(agent, "hello", "s", emitter=Emitter(), handle=handle)
        self.assertEqual(agent.cancelled, ["r"])
        self.assertFalse(result.get("cancelled", False))
        self.assertFalse(result.get("error", False))

    def test_cancel_failure_is_visible_and_not_cancellation(self):
        handle = {"run_id": None, "cancel_requested": True}
        agent = Agent([RunStartedEvent(run_id="r")], RuntimeError("cancel failed"))
        emitter = Emitter()
        result = stream_run(agent, "hello", "s", emitter=emitter, handle=handle)
        self.assertTrue(result["error"])
        self.assertFalse(result.get("cancelled", False))
        self.assertIn(("error", {"message": "cancel failed",
                                 "error_type": "RuntimeError", "error_id": None}), emitter.events)
        self.assertTrue(emitter.closed)

    def test_cancel_before_approval_does_not_continue_or_approve(self):
        handle = {"run_id": None, "cancel_requested": True}
        agent = Agent([RunPausedEvent(run_id="r", requirements=[])])
        result = stream_run(agent, "hello", "s", emitter=Emitter(), handle=handle)
        self.assertEqual(agent.cancelled, ["r"])
        self.assertEqual(len(agent.calls), 1)
        self.assertTrue(result["error"])
        self.assertFalse(result.get("cancelled", False))

    def test_gentle_cancel_defers_native_cancel_to_tool_boundary(self):
        handle = {"run_id": None, "cancel_requested": True, "cancel_gentle": True, "cancel_native": False}
        tool = ToolExecution(tool_call_id="one", tool_name="read", tool_args={"path": "a"})
        events = [RunStartedEvent(run_id="r"), RunContentEvent(run_id="r", content="…"),
                  ToolCallStartedEvent(run_id="r", tool=tool), RunCancelledEvent(run_id="r")]
        agent = Agent(events)
        emitter = Emitter()
        result = stream_run(agent, "hello", "s", emitter=emitter, handle=handle)
        # 捕获点未发原生取消，工具边界才发：run_id 已知但取消只在工具事件时请求。
        self.assertEqual(agent.cancelled, ["r"])
        self.assertTrue(handle["cancel_native"])
        self.assertTrue(result["cancelled"])

    def test_gentle_cancel_without_tool_events_completes_normally(self):
        handle = {"run_id": None, "cancel_requested": True, "cancel_gentle": True, "cancel_native": False}
        agent = Agent([RunStartedEvent(run_id="r"), RunCompletedEvent(run_id="r")])
        emitter = Emitter()
        result = stream_run(agent, "hello", "s", emitter=emitter, handle=handle)
        self.assertEqual(agent.cancelled, [])
        self.assertFalse(result.get("error", False))
        self.assertFalse(result.get("cancelled", False))

    def test_cancel_during_approval_does_not_resume(self):
        handle = {"run_id": None, "cancel_requested": False}
        agent = Agent([])

        class Requirement:
            tool_execution = ToolExecution(tool_name="run_shell_command", tool_args={"command": "echo hi"})

            def confirm(self):
                raise AssertionError("cancelled approval must not be confirmed")

            def reject(self, reason):
                self.reason = reason

        class CancellingEmitter(Emitter):
            def ask_approval(self, name, args, description=None, allow_always=True, mandatory=False):
                handle["cancel_requested"] = True
                agent.cancel_run(run_id=handle["run_id"])
                return False

        agent.events = [RunPausedEvent(run_id="r", requirements=[Requirement()])]
        result = stream_run(agent, "hello", "s", emitter=CancellingEmitter(), handle=handle)
        self.assertEqual(agent.cancelled, ["r"])
        self.assertEqual(len(agent.calls), 1)
        self.assertTrue(result["error"])
        self.assertFalse(result.get("cancelled", False))

    def test_continue_uses_new_event_id_and_preserves_identity(self):
        handle = {"run_id": None, "cancel_requested": True}
        agent = Agent([RunCancelledEvent(run_id="new")])
        result = stream_continue(agent, "s", "old", regenerate=True, user_id="user",
                                 emitter=Emitter(), handle=handle)
        self.assertEqual(agent.cancelled, ["new"])
        self.assertTrue(result["cancelled"])
        self.assertEqual(agent.calls[0][1]["run_id"], "old")
        self.assertEqual(agent.calls[0][1]["user_id"], "user")

    def test_continue_propagates_channel_through_hitl_resume(self):
        class PausingAgent(Agent):
            def continue_run(self, **kwargs):
                self.calls.append(("continue", kwargs))
                if len(self.calls) == 1:
                    return iter([RunPausedEvent(run_id="new", requirements=[])])
                return iter([RunCompletedEvent(run_id="new")])

        for options in ({"regenerate": True}, {"fork": True, "input": "revised"}):
            with self.subTest(options=options):
                agent = PausingAgent([])
                result = stream_continue(agent, "session", "old", emitter=Emitter(),
                                         user_id="user", channel="provider", **options)
                self.assertFalse(result.get("error", False))
                self.assertEqual(len(agent.calls), 2)
                for _, kwargs in agent.calls:
                    self.assertEqual(kwargs["metadata"], {"channel": "provider"})
                    self.assertEqual(kwargs["session_id"], "session")
                    self.assertEqual(kwargs["user_id"], "user")
                self.assertEqual(agent.calls[1][1]["run_id"], "new")

    def test_continue_without_channel_preserves_initial_arguments(self):
        agent = Agent([RunCompletedEvent(run_id="new")])
        stream_continue(agent, "session", "old", emitter=Emitter())
        self.assertNotIn("metadata", agent.calls[0][1])

    def test_edit_truncates_at_last_user_message(self):
        class Run:
            messages = [
                SimpleNamespace(role="user", content="old"),
                SimpleNamespace(role="assistant", content="answer"),
            ]

        agent = Agent([RunCompletedEvent(run_id="new")])
        agent.db = SimpleNamespace(get_run=lambda run_id: Run())
        stream_continue(agent, "s", "old", input="new text", fork=True, emitter=Emitter())
        self.assertEqual(agent.calls[0][1]["continue_from"], 0)

    def test_redo_does_not_force_truncation(self):
        def explode(run_id):
            raise AssertionError("regenerate must not load the run")

        agent = Agent([RunCompletedEvent(run_id="new")])
        agent.db = SimpleNamespace(get_run=explode)
        stream_continue(agent, "s", "old", regenerate=True, emitter=Emitter())
        self.assertNotIn("continue_from", agent.calls[0][1])

    def test_initial_invocation_failure_emits_error_and_closes(self):
        class FailingAgent(Agent):
            def run(self, text, **kwargs):
                raise RuntimeError("run start failed")

            def continue_run(self, **kwargs):
                raise RuntimeError("continue start failed")

        for invoke, message in (
            (lambda agent, emitter: stream_run(agent, "hi", "s", emitter=emitter), "run start failed"),
            (lambda agent, emitter: stream_continue(agent, "s", "old", emitter=emitter),
             "continue start failed"),
        ):
            with self.subTest(message=message):
                emitter = Emitter()
                result = invoke(FailingAgent([]), emitter)
                self.assertTrue(result["error"])
                self.assertEqual(result["content"], "")
                self.assertIn(("error", {"message": message,
                                         "error_type": "RuntimeError", "error_id": None}), emitter.events)
                self.assertTrue(emitter.closed)

    def test_initial_run_failure_produces_json_result_and_failure_exit(self):
        from aaa.cli.app import run_once

        class FailingAgent(Agent):
            def run(self, text, **kwargs):
                raise RuntimeError("start failed")

        state = SimpleNamespace(
            runnable=FailingAgent([]), session_id="session", approved=set(),
            settings={"memory.user_id": "user", "cli.confirm_detail": False,
                      "images.max_per_request": 5},
            provider="provider", review_root=lambda: None, memory=None,
            catalog=SimpleNamespace(), model_id="m",
        )
        out = io.StringIO()
        with patch("aaa.cli.app.remember_session"), contextlib.redirect_stdout(out):
            code = run_once(state, "hi", "json")
        records = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual(code, 1)
        self.assertEqual(records[0], {
            "type": "error", "message": "start failed",
            "error_type": "RuntimeError", "error_id": None,
        })
        self.assertEqual(records[-1], {
            "type": "result", "session_id": "session", "content": "", "tokens": 0,
            "duration_s": 0.0, "error": True, "cancelled": False,
            "error_type": "RuntimeError", "error_id": None,
        })

    def test_empty_final_output_is_reported_as_failure_not_success(self):
        """空输出重试一次后仍为空：非交互按运行失败处理，不让空结果静默通过。"""
        from aaa.cli.app import run_once

        class EmptyAgent(Agent):
            def __init__(self):
                super().__init__([RunCompletedEvent(run_id="r")])

        def make_state():
            return SimpleNamespace(
                runnable=EmptyAgent(), session_id="session", approved=set(),
                settings={"memory.user_id": "user", "cli.confirm_detail": False,
                          "images.max_per_request": 5},
                provider="provider", review_root=lambda: None, memory=None,
                catalog=SimpleNamespace(), model_id="m",
            )

        out = io.StringIO()
        with patch("aaa.cli.app.remember_session"), contextlib.redirect_stdout(out):
            code = run_once(make_state(), "hi", "json")
        records = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual(code, 1)
        self.assertEqual(records[0], {
            "type": "warning", "message": "模型返回空输出；重试一次",
        })
        self.assertEqual(records[1], {
            "type": "error", "message": "模型返回空输出；结果不可作为完成依据",
            "error_type": "EmptyFinalResponse", "error_id": None,
        })
        self.assertEqual(records[-1], {
            "type": "result", "session_id": "session", "content": "", "tokens": 0,
            "duration_s": 0.0, "error": True, "cancelled": False,
            "error_type": "EmptyFinalResponse", "error_id": None,
        })

        err = io.StringIO()
        out2 = io.StringIO()
        with patch("aaa.cli.app.remember_session"), \
                contextlib.redirect_stdout(out2), contextlib.redirect_stderr(err):
            code = run_once(make_state(), "hi", "print")
        self.assertEqual(code, 1)
        self.assertIn("重试一次", err.getvalue())
        self.assertIn("结果不可作为完成依据", err.getvalue())
        # stdout 只有 PlainEmitter.close() 的收尾换行，没有正文输出。
        self.assertEqual(out2.getvalue().strip(), "")

    def test_empty_final_output_retries_once_and_recovers(self):
        """第一次空、重试有内容：重试恰好一次，按正常成功收尾。"""
        from aaa.cli.app import run_once

        empty = [RunCompletedEvent(run_id="r")]
        content = [RunContentEvent(run_id="r", content="ok"), RunCompletedEvent(run_id="r")]

        class ScriptedAgent(Agent):
            def __init__(self, scripts):
                super().__init__([])
                self.scripts = [list(s) for s in scripts]

            def run(self, text, **kwargs):
                self.calls.append(("run", text, kwargs))
                return iter(self.scripts.pop(0))

        def make_state(agent):
            return SimpleNamespace(
                runnable=agent, session_id="session", approved=set(),
                settings={"memory.user_id": "user", "cli.confirm_detail": False,
                          "images.max_per_request": 5},
                provider="provider", review_root=lambda: None, memory=None,
                catalog=SimpleNamespace(), model_id="m",
            )

        agent = ScriptedAgent([empty, content])
        out = io.StringIO()
        with patch("aaa.cli.app.remember_session"), contextlib.redirect_stdout(out):
            code = run_once(make_state(agent), "hi", "json")
        records = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual(code, 0)
        self.assertEqual(len(agent.calls), 2)
        self.assertTrue(any(r["type"] == "warning" and "重试一次" in r["message"] for r in records))
        self.assertEqual(records[-1], {
            "type": "result", "session_id": "session", "content": "ok", "tokens": 0,
            "duration_s": 0.0, "error": False, "cancelled": False,
            "error_type": None, "error_id": None,
        })

        # 正常有内容：不触发重试
        agent = ScriptedAgent([content])
        out = io.StringIO()
        with patch("aaa.cli.app.remember_session"), contextlib.redirect_stdout(out):
            code = run_once(make_state(agent), "hi", "json")
        records = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual(code, 0)
        self.assertEqual(len(agent.calls), 1)
        self.assertEqual(records[-1]["content"], "ok")
        self.assertNotIn("重试一次", out.getvalue())

    def test_tool_projection_distinguishes_calls_and_preserves_json_protocol(self):
        first = ToolExecution(tool_call_id="one", tool_name="read", tool_args={"path": "a"}, result="A")
        second = ToolExecution(tool_call_id="two", tool_name="read", tool_args={"path": "b"})
        events = [ToolCallStartedEvent(run_id="r", tool=first),
                  ToolCallStartedEvent(run_id="r", tool=second),
                  ToolCallCompletedEvent(run_id="r", tool=first),
                  ToolCallErrorEvent(run_id="r", tool=second, error="denied"),
                  RunCompletedEvent(run_id="r")]
        emitter = Emitter()
        stream_run(Agent(events), "hello", "s", emitter=emitter)
        projected = [(kind, data) for kind, data in emitter.events if kind.startswith("tool_")]
        self.assertEqual([data["call_id"] for _, data in projected], ["one", "two", "one", "two"])
        self.assertEqual(projected[2][1]["result"], "A")
        self.assertEqual(projected[3][1]["error"], "denied")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            stream_run(Agent(events), "hello", "s", emitter=JsonEmitter())
        records = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual([set(record) for record in records], [
            {"type", "tool", "args"}, {"type", "tool", "args"},
            {"type", "tool", "duration_s"}, {"type", "tool", "duration_s", "error"},
        ])

    def test_file_error_result_is_reported_as_failure_to_interactive_view(self):
        tool = ToolExecution(tool_call_id="one", tool_name="edit_file",
                             tool_args={"path": "x"}, result="Error: old_str not found")
        emitter = Emitter()
        stream_run(Agent([ToolCallStartedEvent(run_id="r", tool=tool),
                          ToolCallCompletedEvent(run_id="r", tool=tool),
                          RunCompletedEvent(run_id="r")]), "hello", "s", emitter=emitter)
        done = next(data for kind, data in emitter.events if kind == "tool_done")
        self.assertEqual(done["error"], "Error: old_str not found")


    def test_real_rate_limit_event_reports_generic_provider_type(self):
        from agno.agent import Agent as RealAgent
        from agno.exceptions import ModelRateLimitError
        from fixtures import FakeModel

        class Boom(FakeModel):
            def __init__(self, error):
                super().__init__([])
                self.error = error

            def invoke(self, **kwargs):
                raise self.error

            def invoke_stream(self, **kwargs):
                raise self.error

        emitter = Emitter()
        result = stream_run(
            RealAgent(model=Boom(ModelRateLimitError("429 Too Many Requests")), telemetry=False),
            "hello", "s", emitter=emitter,
        )
        self.assertTrue(result["error"])
        self.assertEqual(result["error_type"], "model_provider_error")
        self.assertIsNone(result["error_id"])
        errors = [data for kind, data in emitter.events if kind == "error"]
        self.assertEqual(errors[0]["message"], "429 Too Many Requests")
        self.assertEqual(errors[0]["error_type"], "model_provider_error")
        self.assertIsNone(errors[0]["error_id"])

    def test_real_auth_event_keeps_specific_type(self):
        from agno.agent import Agent as RealAgent
        from agno.exceptions import ModelAuthenticationError
        from fixtures import FakeModel

        class Boom(FakeModel):
            def __init__(self, error):
                super().__init__([])
                self.error = error

            def invoke(self, **kwargs):
                raise self.error

            def invoke_stream(self, **kwargs):
                raise self.error

        result = stream_run(
            RealAgent(model=Boom(ModelAuthenticationError("invalid api key")), telemetry=False),
            "hello", "s", emitter=Emitter(),
        )
        self.assertTrue(result["error"])
        self.assertEqual(result["error_type"], "model_authentication_error")
        self.assertIsNone(result["error_id"])

    def test_usage_callback_reports_every_model_request(self):
        agent = Agent([
            RunStartedEvent(run_id="r"),
            agent_events.ModelRequestCompletedEvent(
                model="m", model_provider="DeepSeek", input_tokens=94085, output_tokens=1628, cache_read_tokens=93120,
            ),
            agent_events.ModelRequestCompletedEvent(model="m", input_tokens=1000, output_tokens=50),
            RunContentEvent(run_id="r", content="ok"),
            RunCompletedEvent(run_id="r"),
        ])
        seen = []
        result = stream_run(
            agent, "hello", "s", emitter=Emitter(), on_usage=lambda usage, provider: seen.append((usage, provider)))
        self.assertEqual(seen, [((94085, 1628, 93120, 0), "DeepSeek"), ((1000, 50, 0, 0), None)])
        self.assertEqual(result["content"], "ok")

    def test_usage_callback_failure_never_breaks_the_run(self):
        def broken(_usage, _provider):
            raise RuntimeError("hud gone")

        agent = Agent([
            RunStartedEvent(run_id="r"),
            agent_events.ModelRequestCompletedEvent(model="m", input_tokens=10, output_tokens=1),
            RunContentEvent(run_id="r", content="ok"),
            RunCompletedEvent(run_id="r"),
        ])
        with self.assertLogs("aaa", level="ERROR") as logs:
            result = stream_run(agent, "hello", "s", emitter=Emitter(), on_usage=broken)
        self.assertEqual(result["content"], "ok")
        self.assertFalse(result.get("error", False))
        self.assertIn("usage callback failed", logs.output[0])


class StartupErrorJsonTest(unittest.TestCase):
    def test_config_error_emits_json_line_and_exits_2(self):
        from aaa.cli.app import main
        from aaa.config.loader import ConfigError

        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                mock.patch("aaa.cli.app.legacy_layout_present", return_value=False), \
                mock.patch("aaa.cli.app.instances_mod.ensure_default_agent"), \
                mock.patch("aaa.cli.app.load_config", side_effect=ConfigError("broken config")):
            with self.assertRaises(SystemExit) as ctx:
                main(["--mode", "json", "hi"])
        self.assertEqual(ctx.exception.code, 2)
        records = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual(records, [{
            "type": "error", "message": "broken config",
            "error_type": "ConfigError", "error_id": None,
        }])
        self.assertIn("配置错误：broken config", err.getvalue())

    def test_missing_config_emits_json_line_and_exits_2(self):
        from aaa.cli.app import main

        out = io.StringIO()
        with contextlib.redirect_stdout(out), \
                mock.patch("aaa.cli.app.legacy_layout_present", return_value=False), \
                mock.patch("aaa.cli.app.instances_mod.ensure_default_agent"), \
                mock.patch("aaa.cli.app.load_config", return_value=None):
            with self.assertRaises(SystemExit) as ctx:
                main(["--mode", "json", "hi"])
        self.assertEqual(ctx.exception.code, 2)
        records = [json.loads(line) for line in out.getvalue().splitlines()]
        self.assertEqual(records, [{
            "type": "error", "message": "尚未配置渠道，先运行 aaa 进入配置向导。",
            "error_type": "ConfigError", "error_id": None,
        }])


class MemoryToolApprovalTest(unittest.TestCase):
    """引擎显式请求的工具确认不由命令审批策略自动放行。"""

    def _memory_host(self, *specs):
        from aaa.config.settings import Settings
        from aaa.memory import MemoryHost

        engine = SimpleNamespace(tools=lambda: list(specs), call_tool=lambda *a: "ok")
        return MemoryHost(engine, "fake", Settings())

    def test_declared_confirm_tool_asks_regardless_of_boundary(self):
        from aaa.memory import MemoryTool

        requirement = SimpleNamespace(
            tool_execution=ToolExecution(tool_name="forget", tool_args={"what": "blue"}),
            confirm=mock.Mock(), reject=mock.Mock(),
        )
        approved = set()
        host = self._memory_host(MemoryTool(name="forget", description="删除", requires_confirmation=True))
        self.addCleanup(host.close)
        emitter = SimpleNamespace(ask_approval=mock.Mock(return_value=True))
        root = Path(tempfile.mkdtemp(prefix="aaa-judge-"))
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        approve_requirements([requirement], approved, emitter, judge_base=root, judge_mode="workspace-write", memory=host)
        emitter.ask_approval.assert_called_once()
        requirement.confirm.assert_called_once()
        self.assertIn("forget:{\"what\": \"blue\"}", approved)

    def test_registry_covers_memory_tools_without_threaded_host(self):
        """漏传宿主时，注册表兜底：声明需要确认的工具仍会被询问。"""
        from aaa.memory import MemoryTool

        host = self._memory_host(MemoryTool(name="forget", description="删除", requires_confirmation=True))
        self.addCleanup(host.close)
        requirement = SimpleNamespace(
            tool_execution=ToolExecution(tool_name="forget", tool_args={"what": "blue"}),
            confirm=mock.Mock(), reject=mock.Mock(),
        )
        emitter = SimpleNamespace(ask_approval=mock.Mock(return_value=True))
        approve_requirements([requirement], set(), emitter)
        emitter.ask_approval.assert_called_once()
        requirement.confirm.assert_called_once()

    def test_continue_path_gates_declared_memory_tools(self):
        """/edit、/redo 走 stream_continue：暂停要求必须先过确认门。"""
        from aaa.memory import MemoryTool

        requirement = SimpleNamespace(
            tool_execution=ToolExecution(tool_name="forget", tool_args={"what": "blue"}),
            confirm=mock.Mock(), reject=mock.Mock(),
        )
        host = self._memory_host(MemoryTool(name="forget", description="删除", requires_confirmation=True))
        self.addCleanup(host.close)
        def events():
            yield RunStartedEvent(run_id="r")
            yield RunPausedEvent(run_id="r", requirements=[requirement])
            yield RunCompletedEvent(run_id="r")

        agent = Agent([])
        agent.events = events()

        class ApprovingEmitter(Emitter):
            def ask_approval(self, name, args, description=None, allow_always=True, mandatory=False):
                return True

        result = stream_continue(
            agent, "s", "r", fork=True, emitter=ApprovingEmitter(), memory=host,
        )
        # 一次开启分叉（暂停于确认门），一次批准后续跑。
        emitter_calls = [c for c in agent.calls if c[0] == "continue"]
        self.assertEqual(len(emitter_calls), 2)
        self.assertFalse(result.get("error"))

        requirement_rejecting = SimpleNamespace(
            tool_execution=ToolExecution(tool_name="forget", tool_args={"what": "red"}),
            confirm=mock.Mock(), reject=mock.Mock(),
        )
        def rejecting_events():
            yield RunStartedEvent(run_id="r2")
            yield RunPausedEvent(run_id="r2", requirements=[requirement_rejecting])
            yield RunCompletedEvent(run_id="r2")

        agent = Agent([])
        agent.events = rejecting_events()
        result = stream_continue(
            agent, "s", "r2", fork=True, emitter=Emitter(), memory=host,
        )
        requirement_rejecting.reject.assert_called_once()
        self.assertEqual(result["content"], "")

    def test_replayed_resolved_requirement_does_not_crash(self):
        """/redo 重放已决议要求：批准时的重复决议不再抛错，跳过并继续。"""
        requirement = SimpleNamespace(
            tool_execution=ToolExecution(tool_name="write_file", tool_args={"path": "a"}),
            confirm=mock.Mock(side_effect=ValueError("This requirement does not require confirmation")),
            reject=mock.Mock(side_effect=ValueError("This requirement does not require confirmation")),
        )
        emitter = SimpleNamespace(ask_approval=mock.Mock(return_value=True))
        approve_requirements([requirement], set(), emitter)
        emitter.ask_approval.assert_called_once()
        requirement.confirm.assert_called_once()
        requirement.reject.assert_not_called()

    def test_startup_exits_cleanly_on_memory_engine_error(self):
        """重名等记忆装配失败：干净报错退出（2），不吐 traceback。"""
        from aaa.cli import state as state_mod
        from aaa.cli.app import EXIT_USAGE, main
        from aaa.config.settings import Settings

        settings = Settings({"memory.source": "off"})
        config = {"default": {"provider": "probe", "model": "probe-model"}}
        catalog = SimpleNamespace(
            require=lambda p, m: (None, SimpleNamespace(context_window=100000)),
            scope=lambda *_: [],
            build=lambda p, m: FakeModel([text("ok")]),
            fallbacks=lambda p, m: [],
        )

        def build_with_conflict(*args, **kwargs):
            from aaa.memory import MemoryHost, MemoryTool
            from aaa.runtime.agent import build_agent

            host = MemoryHost(
                SimpleNamespace(
                    tools=lambda: [MemoryTool(name="read_file", description="冲突", read_only=True)],
                    call_tool=lambda *a: "ok",
                    recall=lambda query: [],
                ),
                "conflict", settings,
            )
            kwargs["memory"] = host
            return build_agent(*args, **kwargs)

        # 直接走 main 的失败路径：AppState.start 抛 MemoryEngineError → exit 2
        err = io.StringIO()
        with contextlib.redirect_stderr(err), \
                mock.patch("aaa.cli.app.legacy_layout_present", return_value=False), \
                mock.patch("aaa.cli.app.instances_mod.ensure_default_agent"), \
                mock.patch("aaa.cli.app.instances_mod.acquire_lock", return_value=None), \
                mock.patch("aaa.cli.app.instances_mod.release_lock"), \
                mock.patch("aaa.cli.app.load_config", return_value=config), \
                mock.patch.object(state_mod, "from_config", return_value=catalog), \
                mock.patch.object(state_mod, "build_agent", side_effect=build_with_conflict):
            with self.assertRaises(SystemExit) as ctx:
                main(["-p", "hi"])
        self.assertEqual(ctx.exception.code, EXIT_USAGE)
        self.assertIn("记忆工具与现有工具重名", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())


class NonInteractiveShellTest(unittest.TestCase):
    """非交互没有放行开关：参数不存在，emitter 一律拒绝。"""

    def test_removed_allow_shell_flag_is_rejected(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(SystemExit) as caught:
                parse_args("workspace-write", ["--allow-shell", "-p", "hi"])
        self.assertEqual(2, caught.exception.code)
        self.assertIn("--allow-shell", err.getvalue())

    def test_plain_emitter_never_approves_shell(self):
        emitter = PlainEmitter()
        self.assertFalse(emitter.ask_approval("run_shell_command", {"args": ["rm", "-f", "x"]}))


class _CustomNonInteractiveAdapter:
    """不继承 PlainEmitter/JsonEmitter，仅通过能力接口声明非交互行为的第三方 adapter。"""

    interactive_events = False
    supports_approval_prompt = False

    def __init__(self):
        self.events = []
        self.approval_notices = []
        self.partial_warnings = []
        self.closed = False

    def event(self, kind, **data):
        self.events.append((kind, data))

    def ask_approval(self, name, args, description=None, allow_always=True, mandatory=False):
        self.approval_notices.append({
            "name": name,
            "args": args,
            "description": description,
            "allow_always": allow_always,
            "mandatory": mandatory,
        })
        # 故意返回 True，验证 supports_approval_prompt=False 仍强制走非交互拒绝。
        return True

    def emit_partial_warning(self, message: str) -> None:
        self.partial_warnings.append(message)

    def close(self):
        self.closed = True


class EmitterCapabilitySeamTest(unittest.TestCase):
    """三 adapter 能力契约与无 isinstance 特判的第三方 Emitter seam 验证。"""

    def test_builtin_emitters_declare_explicit_capabilities(self):
        self.assertIs(HumanEmitter.interactive_events, True)
        self.assertIs(HumanEmitter.supports_approval_prompt, True)
        self.assertTrue(callable(HumanEmitter.emit_partial_warning))

        for cls in (PlainEmitter, JsonEmitter):
            self.assertIs(cls.interactive_events, False)
            self.assertIs(cls.supports_approval_prompt, False)
            self.assertTrue(callable(cls.emit_partial_warning))

    def test_custom_non_interactive_adapter_uses_capability_seam_without_isinstance(self):
        adapter = _CustomNonInteractiveAdapter()
        self.assertNotIsInstance(adapter, (PlainEmitter, JsonEmitter, HumanEmitter))

        tool = ToolExecution(
            tool_call_id="c1",
            tool_name="read_file",
            tool_args={"path": "a.py"},
            result="Error: file not found",
        )
        events = [
            agent_events.PreHookStartedEvent(run_id="r1", pre_hook_name="recall"),
            agent_events.PreHookCompletedEvent(run_id="r1", pre_hook_name="recall"),
            agent_events.ModelRequestStartedEvent(run_id="r1", model="fallback-m", model_provider="p"),
            agent_events.RunContentEvent(run_id="r1", content=None, reasoning_content="内部推理"),
            ToolCallStartedEvent(run_id="r1", tool=tool),
            ToolCallCompletedEvent(run_id="r1", tool=tool),
            agent_events.RunContentEvent(run_id="r1", content="部分正文"),
            agent_events.ModelRequestCompletedEvent(run_id="r1", model="fallback-m", input_tokens=50, output_tokens=10),
            agent_events.MemoryUpdateCompletedEvent(run_id="r1", memories=["记住一条"]),
            RunCancelledEvent(run_id="r1"),
        ]
        agent = Agent(events)
        agent.model = SimpleNamespace(id="primary-m")

        result = stream_run(agent, "hello", "s1", emitter=adapter)
        self.assertTrue(result["cancelled"])
        self.assertTrue(adapter.closed)

        kinds = [kind for kind, _ in adapter.events]
        self.assertEqual(kinds, ["model_start", "tool_start", "tool_done", "content", "cancelled"])
        # 非交互能力关闭交互私有字段与细粒度活动事件。
        self.assertEqual(adapter.events[0][1], {})
        self.assertEqual(set(adapter.events[1][1]), {"tool", "args"})
        self.assertEqual(set(adapter.events[2][1]), {"tool", "duration"})

        # 部分输出告警经 emit_partial_warning 能力方法派发，而非塞进事件流。
        self.assertEqual(len(adapter.partial_warnings), 1)
        self.assertIn("未确认保存", adapter.partial_warnings[0])
        self.assertFalse(any(kind == "warning" for kind, _ in adapter.events))

        # 非交互拒绝 seam：APPROVAL_NEVER 与 APPROVAL_ON_REQUEST 下均不因未继承内置类而漏通知或放行。
        from aaa.boundary.policy import APPROVAL_NEVER, APPROVAL_ON_REQUEST, MODE_FULL

        req_never = SimpleNamespace(
            tool_execution=ToolExecution(tool_name="run_shell_command", tool_args={"args": ["rm", "-rf", "x"]}),
            confirm=mock.Mock(),
            reject=mock.Mock(),
        )
        approve_requirements(
            [req_never],
            approved=set(),
            emitter=adapter,
            judge_base=Path.cwd(),
            judge_mode=MODE_FULL,
            approval=APPROVAL_NEVER,
        )
        req_never.confirm.assert_not_called()
        req_never.reject.assert_called_once()
        self.assertEqual(len(adapter.approval_notices), 1)
        self.assertEqual(adapter.approval_notices[0]["name"], "run_shell_command")
        self.assertFalse(adapter.approval_notices[0]["allow_always"])
        self.assertTrue(adapter.approval_notices[0]["mandatory"])

        req_confirm = SimpleNamespace(
            tool_execution=ToolExecution(tool_name="create_skill", tool_args={"name": "s"}),
            confirm=mock.Mock(),
            reject=mock.Mock(),
        )
        approve_requirements(
            [req_confirm],
            approved=set(),
            emitter=adapter,
            approval=APPROVAL_ON_REQUEST,
        )
        req_confirm.confirm.assert_not_called()
        req_confirm.reject.assert_called_once()
        self.assertEqual(len(adapter.approval_notices), 2)
        self.assertEqual(adapter.approval_notices[1]["name"], "create_skill")

    def test_duck_typed_interactive_adapter_defaults_remain_compatible(self):
        # 模拟 controller.InteractiveEmitter：不声明能力属性与 emit_partial_warning。
        emitter = Emitter()
        events = [
            agent_events.RunContentEvent(run_id="r1", content=None, reasoning_content="先分析"),
            agent_events.RunContentEvent(run_id="r1", content="部分输出"),
            RunCancelledEvent(run_id="r1"),
        ]
        result = stream_run(Agent(events), "hi", "s1", emitter=emitter)
        self.assertTrue(result["cancelled"])
        kinds = [kind for kind, _ in emitter.events]
        self.assertIn("reasoning_start", kinds)
        self.assertIn("reasoning_done", kinds)
        self.assertTrue(any(kind == "warning" and "未确认保存" in data["message"] for kind, data in emitter.events))


class RunContextScopesTest(unittest.TestCase):
    """_RunContextScopes 异常退出与半途进入失败时，所有 ContextVar 干净复位。"""

    def test_all_contextvars_reset_after_exception(self):
        from contextvars import ContextVar

        from aaa.boundary.policy import approved_overrides
        from aaa.model.transport import (
            CancelScope,
            current_cancel_scope,
            reset_cancel_scope,
            set_cancel_scope,
        )
        from aaa.runtime.delegation import batch_owner, parent_run_id, save_approvals
        from aaa.runtime.workflow_tools import workflow_save_approvals

        continued_var: ContextVar = ContextVar("test_continued_run_id", default="outer-continued")
        fake_memory = SimpleNamespace(continued_run_id=continued_var)

        outer_save = {"outer": 1}
        outer_wf = {"outer_wf": 1}
        outer_override = {"outer_ov": 1}
        outer_scope = CancelScope()
        inner_scope = CancelScope()

        t_save = save_approvals.set(outer_save)
        t_wf = workflow_save_approvals.set(outer_wf)
        t_ov = approved_overrides.set(outer_override)
        t_parent = parent_run_id.set("outer-run")
        t_owner = batch_owner.set(("outer-user", "outer-session"))
        t_scope = set_cancel_scope(outer_scope)
        t_mem = continued_var.set("outer-continued")
        try:
            with self.assertRaisesRegex(RuntimeError, "boom"):
                with _RunContextScopes(
                    session_id="inner-session",
                    user_id="inner-user",
                    memory=fake_memory,
                    cancel_scope=inner_scope,
                ) as scopes:
                    self.assertIsNot(save_approvals.get(), outer_save)
                    self.assertIsNot(workflow_save_approvals.get(), outer_wf)
                    self.assertIsNot(approved_overrides.get(), outer_override)
                    self.assertIsNone(parent_run_id.get())
                    self.assertEqual(batch_owner.get(), ("inner-user", "inner-session"))
                    self.assertIs(current_cancel_scope(), inner_scope)

                    save_approvals.get()["inner"] = 2
                    workflow_save_approvals.get()["inner"] = 2
                    approved_overrides.get()["inner"] = 2
                    scopes.bind_run_id("inner-run", continued=True)
                    self.assertEqual(parent_run_id.get(), "inner-run")
                    self.assertEqual(continued_var.get(), "inner-run")
                    raise RuntimeError("boom")

            self.assertIs(save_approvals.get(), outer_save)
            self.assertIs(workflow_save_approvals.get(), outer_wf)
            self.assertIs(approved_overrides.get(), outer_override)
            self.assertEqual(parent_run_id.get(), "outer-run")
            self.assertEqual(batch_owner.get(), ("outer-user", "outer-session"))
            self.assertIs(current_cancel_scope(), outer_scope)
            self.assertEqual(continued_var.get(), "outer-continued")
        finally:
            continued_var.reset(t_mem)
            reset_cancel_scope(t_scope)
            batch_owner.reset(t_owner)
            parent_run_id.reset(t_parent)
            approved_overrides.reset(t_ov)
            workflow_save_approvals.reset(t_wf)
            save_approvals.reset(t_save)

    def test_partial_enter_failure_rolls_back_acquired_contextvars(self):
        from aaa.boundary.policy import approved_overrides
        from aaa.runtime.delegation import batch_owner, parent_run_id, save_approvals
        from aaa.runtime.workflow_tools import workflow_save_approvals

        outer_save = {"keep": 1}
        outer_wf = {"keep": 2}
        outer_ov = {"keep": 3}
        t_save = save_approvals.set(outer_save)
        t_wf = workflow_save_approvals.set(outer_wf)
        t_ov = approved_overrides.set(outer_ov)
        t_parent = parent_run_id.set("keep-run")
        t_owner = batch_owner.set(("keep-u", "keep-s"))
        try:
            with patch("aaa.cli.run.set_cancel_scope", side_effect=RuntimeError("scope setup failed")):
                with self.assertRaisesRegex(RuntimeError, "scope setup failed"):
                    with _RunContextScopes(
                        session_id="inner-s",
                        user_id="inner-u",
                        cancel_scope=object(),
                    ):
                        pass

            self.assertIs(save_approvals.get(), outer_save)
            self.assertIs(workflow_save_approvals.get(), outer_wf)
            self.assertIs(approved_overrides.get(), outer_ov)
            self.assertEqual(parent_run_id.get(), "keep-run")
            self.assertEqual(batch_owner.get(), ("keep-u", "keep-s"))
        finally:
            batch_owner.reset(t_owner)
            parent_run_id.reset(t_parent)
            approved_overrides.reset(t_ov)
            workflow_save_approvals.reset(t_wf)
            save_approvals.reset(t_save)


if __name__ == "__main__":
    unittest.main()
