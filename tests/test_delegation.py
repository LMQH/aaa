"""Offline native Agno round trips through aaa delegation tools."""

import asyncio
import contextlib
import io
import json
import re
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest import mock

from agno.agent import Agent
from agno.db.sqlite import SqliteDb
from agno.run.background import await_background_runs
from agno.run.base import RunStatus
from agno.run.concurrency import (
    get_background_max_concurrency,
    set_background_max_concurrency,
)
from agno.tools.function import Function
from fixtures import FakeModel, text, tool_call

from aaa.boundary.policy import APPROVAL_HITL, sandbox_policy
from aaa.cli.app import run_once
from aaa.cli.run import stream_run
from aaa.config.settings import Settings
from aaa.model.catalog import ModelRef, Resolved
from aaa.runtime import delegation as delegation_mod
from aaa.runtime.agent import tools_for_policy
from aaa.runtime.delegation import make_delegation_tools
from aaa.runtime.delegation_background import BackgroundDelegation
from aaa.runtime.delegation_registry import DelegationRegistry


class Emitter:
    def __init__(self, grant=False):
        self.grant = grant
        self.asked = []
        self.shown = []  # 每次询问展示给用户的 (工具名, 描述, 是否提供「本会话总是允许」)

    def event(self, kind, **data):
        pass

    def close(self):
        pass

    def ask_approval(self, name, args, description=None, allow_always=True, mandatory=False):
        self.asked.append((name, args))
        self.shown.append((name, description, allow_always))
        return self.grant


def bundle(name, entry=None, **deps):
    return {"entry": name, "definitions": {name: entry or actor(), **deps}}


def actor(model="worker", **kwargs):
    return dict(kind="agent", instructions="Do the task", model=model, **kwargs)


def register(spec):
    return tool_call("register_delegation", {"definition": spec})


def delegate(*refs):
    return tool_call("delegate_task", {"tasks": [{"ref": ref, "input": "Work on the delegated subtask"} for ref in refs]})


def delegate_tasks(inputs, ref="worker"):
    return tool_call("delegate_task", {"tasks": [{"ref": ref, "input": value} for value in inputs]})


class BackgroundLimitTest(unittest.IsolatedAsyncioTestCase):
    async def test_limit_applies_on_start_and_change_waits_for_restart(self):
        entered = [asyncio.Event(), asyncio.Event()]
        release = [asyncio.Event(), asyncio.Event()]

        class HeldModel(FakeModel):
            def __init__(self, index):
                super().__init__([text(f"result-{index}")])
                self.index = index

            async def ainvoke(self, **kwargs):
                entered[self.index].set()
                await release[self.index].wait()
                return self.invoke(**kwargs)

        settings = Settings({"delegation.background_max_parallel": 1})
        with TemporaryDirectory() as directory:
            db = SqliteDb(db_file=str(Path(directory) / "runs.db"))
            BackgroundDelegation(settings, Path(directory) / "runs.db")
            settings.set("delegation.background_max_parallel", 2)
            agents = [Agent(model=HeldModel(index), db=db, telemetry=False) for index in range(2)]
            try:
                first = await agents[0].arun("first", background=True, session_id="first")
                await asyncio.wait_for(entered[0].wait(), 2)
                second = await agents[1].arun("second", background=True, session_id="second")
                self.assertEqual(second.status, RunStatus.pending)
                with self.assertRaises(TimeoutError):
                    await asyncio.wait_for(entered[1].wait(), 0.1)
                release[0].set()
                await asyncio.wait_for(entered[1].wait(), 2)
                release[1].set()
                await await_background_runs(timeout=2)
                self.assertEqual(db.get_run(first.run_id).status, RunStatus.completed)
                self.assertEqual(db.get_run(second.run_id).status, RunStatus.completed)
                BackgroundDelegation(settings, Path(directory) / "runs.db")
                self.assertEqual(get_background_max_concurrency(), 2)
            finally:
                release[0].set()
                release[1].set()
                set_background_max_concurrency(None)
                db.db_engine.dispose()


def _windows_passthrough_sandbox():
    """Windows 无真实 OS 沙箱时供编排/审批单测注入的透传替身（POSIX 仍用真实 OS 沙箱）。"""
    import subprocess

    from aaa.sandbox import SandboxProbe, SandboxResult

    class _PassthroughSandbox:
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

    return _PassthroughSandbox()


class DelegationTest(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.db = SqliteDb(db_file=str(self.root / "main.db"))
        self.addCleanup(self.db.db_engine.dispose)
        self.registry = DelegationRegistry(self.root / "saved")
        self.settings = Settings({"delegation.summary_max_chars": 600, "delegation.wait_min_ms": 10})
        self.background = BackgroundDelegation(self.settings, self.root / "delegations.db")
        self.addCleanup(lambda: self.background.dispose())
        # 实时日志与摘要落盘都写到这里，不碰真实的 ~/.aaa/logs。
        self.logs = self.root / "logs"
        patcher = mock.patch.object(delegation_mod, "LOGS_ROOT", self.logs)
        patcher.start()
        self.addCleanup(patcher.stop)

    def main(self, script, models, mode="read-only", registry=None):
        import os
        refs = [ModelRef("offline", name) for name in models]
        catalog = SimpleNamespace(build=lambda _, name: models[name](), resolve=lambda name, pool: next(
            (Resolved(ref) for ref in pool if name in (ref.model_id, ref.display)), None))
        sandbox = _windows_passthrough_sandbox() if os.name == "nt" else None
        return Agent(model=FakeModel([*script, text("parent done")]), db=self.db, telemetry=False,
                     tools=make_delegation_tools(registry or self.registry, catalog, refs, refs[0],
                                                 lambda changed=None, vision=None, child_policy=None: tools_for_policy(
                                                     child_policy or sandbox_policy(mode, self.root),
                                                     self.settings, cwd=self.root,
                                                     sandbox=sandbox,
                                                     changed=changed, vision=vision),
                                                 self.settings,
                                                 mode=mode, base=self.root, background_runner=self.background,
                                                 sandbox=sandbox))

    def run_main(self, main, session="first", emitter=None, **kwargs):
        async def execute():
            self.background.attach(asyncio.get_running_loop(), None)
            try:
                result = await asyncio.to_thread(stream_run, main, "parent task", session,
                                                 user_id="user", emitter=emitter or Emitter(), **kwargs)
                await self.background.drain()
                return result, self.background.take(("user", session))
            finally:
                await self.background.close()

        result, delivered = asyncio.run(execute())
        self.background.dispose()
        self.background = BackgroundDelegation(self.settings, self.root / "delegations.db")
        finished = {row["run_id"]: row for row in delivered}
        self.assertFalse(result.get("error"), result)
        messages = main.model.invocations[-1]["messages"]
        responses = []
        for m in messages:
            if m.role == "tool":
                try:
                    payload = json.loads(m.content)
                    if payload.get("status") == "submitted" and finished:
                        rows = [finished.get(row.get("run_id"), row) for row in payload["tasks"]]
                        payload["tasks"] = rows
                        payload["changed_files"] = sorted({p for row in rows for p in row.get("changed_files", ())})
                        logs = [row["live_log"] for row in rows if "live_log" in row]
                        if logs:
                            payload["live_logs"] = logs
                    responses.append(payload)
                except json.JSONDecodeError:
                    responses.append(m.content)
        return responses

    def test_legacy_workflow_bundles_are_rejected_at_register_and_discovery(self):
        legacy = bundle("flow", {"kind": "workflow", "steps": [
            {"kind": "agent", "name": "check", "ref": "member"},
        ]}, member=actor())
        models = {"worker": lambda: FakeModel([text("unused")])}
        output = self.run_main(self.main([register(legacy)], models))
        self.assertIn("旧 Workflow 委派包不再支持", output[0]["error"])
        self.registry.path.mkdir(parents=True, exist_ok=True)
        (self.registry.path / "flow.json").write_text(json.dumps(legacy), encoding="utf-8")
        output = self.run_main(self.main([tool_call("list_delegations")], models))
        self.assertIn("旧 Workflow 委派包不再支持", output[0]["error"])

    def test_four_native_team_modes(self):
        for mode in ("coordinate", "route", "broadcast", "tasks"):
            with self.subTest(mode=mode):
                calls = []

                class Member(FakeModel):
                    def invoke(model, **kwargs):
                        calls.append(model.marker)
                        return text(model.marker)

                def member(marker):
                    model = Member([])
                    model.marker = marker
                    return model

                class TasksLeader(FakeModel):
                    def invoke(model, **kwargs):
                        tools = [str(m.content) for m in kwargs["messages"] if m.role == "tool"]
                        if not tools:
                            return tool_call("create_task", {"title": "first"})
                        created = [re.search(r"Task created: \[([^]]+)]", value) for value in tools]
                        ids = [match[1] for match in created if match]
                        if len(tools) == 1:
                            return tool_call("create_task", {"title": "second", "depends_on": [ids[0]]})
                        if len(tools) == 2:
                            return tool_call("execute_task", {"task_id": ids[0], "member_id": "one"})
                        if len(tools) == 3:
                            self.assertIn("Result: one", tools[2])
                            return tool_call("update_task_status", {"task_id": ids[0], "status": "completed"})
                        if len(tools) == 4:
                            return tool_call("execute_task", {"task_id": ids[1], "member_id": "two"})
                        if len(tools) == 5:
                            self.assertIn("Result: two", tools[4])
                            return tool_call("mark_all_complete", {"summary": "tasks done"})
                        return text("tasks done")

                first = tool_call("delegate_task_to_members", {"task": "check"}) if mode == "broadcast" else tool_call(
                    "delegate_task_to_member", {"task": "check", "member_id": "one"})
                leader = (lambda: TasksLeader([])) if mode == "tasks" else (lambda: FakeModel([first, text("summary")]))
                spec = bundle(mode, dict(kind="team", instructions="Lead", model="lead", mode=mode, members=["one", "two"]),
                              one=actor("one"), two=actor("two"))
                out = self.run_main(self.main([register(spec), delegate(mode)], {
                    "lead": leader, "one": lambda: member("one"), "two": lambda: member("two")}), session=mode)
                self.assertEqual(out[-1]["tasks"][0]["status"], "completed", out)
                self.assertCountEqual(calls, ["one", "two"] if mode in {"broadcast", "tasks"} else ["one"])
                self.assertEqual(out[-1]["tasks"][0]["content"], {"route": "one", "tasks": "tasks done"}.get(mode, "summary"))

    def test_repeated_pause_does_not_reask_resolved_delegate_batch(self):
        first, second = bundle("first"), bundle("second")
        emitter = Emitter(True)
        out = self.run_main(
            self.main(
                [register(first), register(second), delegate("first"), delegate("second")],
                {"worker": lambda: FakeModel([text("ok")])},
                "workspace-write",
            ),
            emitter=emitter,
            session="two-batches",
            approval=APPROVAL_HITL,
        )
        # 同一 run 的第二个暂停会再次带上前一批的 requirement；每批只问一次。
        self.assertEqual([name for name, _ in emitter.asked], ["delegate_task", "delegate_task"])
        self.assertEqual([row["status"] for row in out[-1]["tasks"]], ["completed"])

    def test_batch_confirmation_shows_overview_or_detail(self):
        """委派批确认给用户看的是概览（任务数、入口名、工具名、输入摘录），详情档摘录更长；
        不提供「本会话总是允许」。"""
        long_input = "整理模块甲的接口清单并标注未覆盖的测试 " * 6
        spec = bundle("first", actor(tools=["read_file"]))
        for detail, shown_chars in ((False, 80), (True, len(long_input))):
            emitter = Emitter(True)
            out = self.run_main(
                self.main([register(spec), delegate_tasks([long_input], ref="first")],
                          {"worker": lambda: FakeModel([text("ok")])}, "workspace-write"),
                session=f"describe-{detail}", emitter=emitter, confirm_detail=detail,
                approval=APPROVAL_HITL)
            self.assertEqual([(name, allow_always) for name, _, allow_always in emitter.shown],
                             [("delegate_task", False)])
            summary, entry = emitter.shown[0][1].splitlines()
            self.assertEqual(
                summary, "共 1 个子任务；批准后本批子代理按主会话的拦截规则执行，需要拦截的动作直接拒绝")
            self.assertTrue(entry.startswith("- first：read_file；输入：" + long_input[:shown_chars]), entry)
            self.assertEqual(entry.endswith("…"), shown_chars < len(long_input), entry)
            self.assertEqual([row["status"] for row in out[-1]["tasks"]], ["completed"], out[-1])

    def test_batch_quality_gate_rejects_malformed_fanout(self):
        """批量质量门：占位、未展开模板、过短的 input 在派出任何子任务前整批拒绝并说明是哪一种；
        重复 input 放行；单项不设门。"""
        spec = bundle("g", actor(tools=["read_file"]))
        for index, (bad, reason) in enumerate((
            (["todo", "inspect module alpha"], "占位符"),
            (["fix {the thing}", "inspect module alpha"], "模板占位"),
            (["short", "inspect module alpha"], "过短"),
        )):
            model = FakeModel([text("should not run")])
            out = self.run_main(
                self.main([register(spec), delegate_tasks(bad, ref="g")], {"worker": lambda: model}, "workspace-write"),
                session=f"gate-{index}", emitter=Emitter(True))
            self.assertIn("质量门", out[1]["error"], out[1])
            self.assertIn(reason, out[1]["error"], out[1])
            self.assertEqual(model.invocations, [])
        out = self.run_main(self.main(
            [register(spec), delegate_tasks(["inspect module alpha", "inspect module alpha"], ref="g")],
            {"worker": lambda: FakeModel([text("done")])}, "workspace-write"),
            session="gate-ok", emitter=Emitter(True))
        self.assertEqual([row["status"] for row in out[-1]["tasks"]], ["completed", "completed"], out[-1])
        # 只有一项时不设门：过短的 input 照常派出。
        out = self.run_main(self.main(
            [register(spec), delegate_tasks(["short"], ref="g")],
            {"worker": lambda: FakeModel([text("done")])}, "workspace-write"),
            session="gate-single", emitter=Emitter(True))
        self.assertEqual([row["status"] for row in out[-1]["tasks"]], ["completed"], out[-1])

    def test_summary_budget_spills_full_text_and_live_log_records_tools(self):
        """结果超出预算时按头 75% 尾 25% 行对齐截断、全文落盘且页脚给出回读路径；
        每个子任务一份实时日志，只记结果首行，被拒绝的调用同样留痕。"""
        numbered = [f"第 {index:03d} 行的结论\n" for index in range(200)]
        outside = Path.home() / ".aaa-delegation-test-budget-outside.txt"
        self.addCleanup(lambda: outside.unlink(missing_ok=True))
        note = str(self.root / "notes.txt")
        spec = bundle("loud", actor(tools=["write_file", "read_file"]))
        model = FakeModel([
            tool_call("write_file", {"path": note, "content": "第一行内容\n第二行内容\n"}),
            tool_call("write_file", {"path": str(outside), "content": "x"}),
            tool_call("read_file", {"path": note}),
            text("".join(numbered).strip()),
        ])
        out = self.run_main(
            self.main([register(spec), delegate("loud")], {"worker": lambda: model}, "workspace-write"),
            session="loud", emitter=Emitter(True))
        row = out[-1]["tasks"][0]
        self.assertEqual(out[-1]["live_logs"], [row["live_log"]])
        self.assertEqual(len(row["refusals"]), 1, row)
        self.assertFalse(outside.exists())

        body, footer = row["content"].rsplit("\n[结果超出", 1)
        line = lambda index: f"第 {index:03d} 行的结论"  # noqa: E731
        # 每行 11 字符、预算 600：头 450 字符、尾 150 字符，按整行对齐后是前 40 行与后 13 行。
        self.assertEqual(body.split("\n"), [line(index) for index in range(40)] + [line(index) for index in range(187, 200)])
        spill = Path(row["summary_spill"])
        self.assertTrue(spill.is_relative_to(self.logs))
        self.assertIn(str(spill), footer)
        self.assertIn("已截断", footer)
        self.assertEqual(spill.read_text(encoding="utf-8"), "".join(numbered).strip())

        live = Path(row["live_log"])
        self.assertTrue(live.is_relative_to(self.logs))
        lines = live.read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines[0], "goal: Work on the delegated subtask")
        kinds = [line.split(" ", 1)[0] for line in lines[1:]]
        self.assertEqual(kinds, ["[submitted]", "[tool]", "[result]", "[tool]", "[result]", "[tool]", "[result]", "[completed]"])
        self.assertTrue(lines[2].startswith('[tool] write_file {"path": '), lines[2])
        self.assertTrue(lines[4].startswith("[tool] write_file"), lines[4])
        self.assertIn("未执行", lines[5])
        # 结果只记首行：读到的是两行内容，日志里不出现第二行。
        self.assertIn("第一行内容", lines[7])
        self.assertNotIn("第二行内容", lines[7])
        self.assertTrue(lines[8].startswith("[completed] · 第 000 行的结论"), lines[8])

    def test_summary_separates_a_truncated_first_line_from_the_tail(self):
        cases = (
            ("尾部结论\n" * 40 + "末行", 450, "尾部结论\n" * 29 + "末行"),
            ("Z" * 300, 449, "Z" * 150),  # 截取已占满预算，换行需要让出一个字符。
        )
        for index, (suffix, head_length, expected_tail) in enumerate(cases):
            with self.subTest(suffix=suffix[:5]):
                content = "A" * 2000 + "\n" + suffix
                spec = bundle("long-line")
                out = self.run_main(self.main(
                    [register(spec), delegate("long-line")],
                    {"worker": lambda: FakeModel([text(content)])}), session=f"long-line-{index}")

                body = out[-1]["tasks"][0]["content"].split("\n[结果超出", 1)[0]
                self.assertEqual(body, "A" * head_length + "\n" + expected_tail)

    def test_live_log_failures_degrade_without_touching_the_batch(self):
        """实时日志建不出来、写不进去时只是没有日志：委派照常完成，不抛错。"""
        from aaa.runtime.delegation_live_log import LiveLogWriter

        blocker = self.root / "not-a-directory"
        blocker.write_text("x", encoding="utf-8")
        # 创建失败即停用；写失败一次后停用，之后不再写也不抛。
        self.assertTrue(LiveLogWriter(blocker / "task-0.log", "goal").disabled)
        writer = LiveLogWriter(self.root / "writable.log", "goal")
        writer.path = self.root  # 换成目录，追加必然失败
        writer.write("first")
        self.assertTrue(writer.disabled)
        writer.write("second")

        spec = bundle("quiet", actor(tools=["read_file"]))
        with mock.patch.object(delegation_mod, "LOGS_ROOT", blocker):
            out = self.run_main(
                self.main([register(spec), delegate("quiet")],
                          {"worker": lambda: FakeModel([text("结论\n" * 400)])}, "workspace-write"),
                session="quiet", emitter=Emitter(True))
        row = out[-1]["tasks"][0]
        self.assertEqual(row["status"], "completed", row)
        self.assertNotIn("live_log", row)
        self.assertNotIn("live_logs", out[-1])
        self.assertIn("已截断", row["content"])
        self.assertNotIn("summary_spill", row)  # 批次目录建不出来，全文无处可放，只留截断后的正文

    def test_full_summary_survives_live_log_creation_failure(self):
        content = "\n".join(f"第 {index:03d} 行的结论" for index in range(100))
        open_path = Path.open

        def open_without_live_log(path, mode="r", *args, **kwargs):
            if mode == "w" and path.name == "task-0.log":
                raise OSError("live log is unavailable")
            return open_path(path, mode, *args, **kwargs)

        spec = bundle("without-log")
        with mock.patch.object(Path, "open", open_without_live_log):
            out = self.run_main(self.main(
                [register(spec), delegate("without-log")],
                {"worker": lambda: FakeModel([text(content)])}))

        row = out[-1]["tasks"][0]
        self.assertEqual(row["status"], "completed", row)
        self.assertNotIn("live_log", row)
        spill = Path(row["summary_spill"])
        self.assertIn(str(spill), row["content"])
        self.assertEqual(spill.read_text(encoding="utf-8"), content)

    def test_tool_that_needs_confirmation_is_not_run_by_a_subagent(self):
        """子代理没有审批通道：需要用户确认的非判定类工具不执行，理由回填主 Agent。"""
        calls = []

        def ping(host: str) -> str:
            """Ping a host."""
            calls.append(host)
            return "pong"

        guarded = Function.from_callable(ping)
        guarded.requires_confirmation = True
        ref = ModelRef("offline", "worker")
        spec = bundle("pinger", actor(tools=["read_file", "ping"]))
        catalog = SimpleNamespace(
            build=lambda *_: FakeModel([tool_call("ping", {"host": "example.com"}), text("done")]),
            resolve=lambda *_: Resolved(ref))

        def build(changed=None, vision=None, child_policy=None):
            return [*tools_for_policy(child_policy or sandbox_policy("workspace-write", self.root),
                                      self.settings, cwd=self.root,
                                      changed=changed, vision=vision), guarded]

        main = Agent(model=FakeModel([register(spec), delegate("pinger"), text("parent done")]), db=self.db,
                     telemetry=False,
                     tools=make_delegation_tools(self.registry, catalog, [ref], ref, build, self.settings,
                                                 mode="workspace-write", base=self.root, background_runner=self.background))
        out = self.run_main(main, session="guarded", emitter=Emitter(True))
        self.assertEqual(calls, [])
        row = out[-1]["tasks"][0]
        self.assertEqual(row["status"], "completed", row)
        self.assertTrue(row["refusals"] and "需要用户确认" in row["refusals"][0], row)

    def test_nested_confirm_action_is_refused_and_partial_batch_still_runs(self):
        # 「工作区外」要放在系统临时目录之外：那里按规则本来就可写。
        target = Path.home() / ".aaa-delegation-test-must-not-write"
        self.addCleanup(lambda: target.unlink(missing_ok=True))
        spec = bundle("guard", actor(tools=["write_file"]))
        def model():
            return FakeModel([tool_call("write_file", {"path": str(target), "content": "unsafe"}), text("worker done")])
        emitter = Emitter(True)
        out = self.run_main(self.main([register(spec), delegate("missing", "guard")], {"worker": model}, "workspace-write"),
                            emitter=emitter)
        self.assertEqual([row["status"] for row in out[-1]["tasks"]], ["error", "completed"])
        self.assertIn("可写范围之外", out[-1]["tasks"][1]["refusals"][0])
        self.assertFalse(target.exists())
        # 有沙箱且默认 on-request 档下，delegate_task 直接派发不弹窗。
        self.assertEqual([name for name, _ in emitter.asked], [])

    def test_subagents_have_no_approval_channel(self):
        """子任务没有审批通道：读一律放行；工作区内放行；越界写与危险命令直接拒绝。"""
        outside = Path.home() / ".aaa-delegation-test-outside.txt"
        self.addCleanup(lambda: outside.unlink(missing_ok=True))
        forced = "r" + "m"
        serial = [0]

        def script(mode, calls, tools):
            serial[0] += 1
            # 入口名每次不同：同一会话里重名注册会被拒绝，委派会悄悄用回第一次的定义。
            name = f"actor{serial[0]}"
            spec = bundle(name, actor(tools=tools))
            model = FakeModel([*calls, text("worker done")])
            models = {"worker": lambda: model}
            emitter = Emitter(True)
            out = self.run_main(self.main([register(spec), delegate(name)], models, mode), emitter=emitter)
            self.assertEqual([row["status"] for row in out[-1]["tasks"]], ["completed"], out[-1])
            # 有沙箱且默认 on-request 档下，委派批直接派发不弹窗。
            self.assertEqual([name for name, _ in emitter.asked], [])
            # 子代理实际收到的工具结果：放行的动作必须真的执行了，而不是工具不存在或报错。
            results = [str(m.content) for m in model.invocations[-1]["messages"] if m.role == "tool"]
            self.assertEqual(len(results), len(calls), results)
            return out[-1]["tasks"][0]["refusals"], out[-1]["changed_files"], results

        import os
        previous = os.getcwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, previous)

        READER = ["read_file"]
        WRITER = ["write_file", "run_shell_command"]

        # 读：workspace-write 下不限位置，且真的读到了内容。
        # （read-only 档的文件工具根仍是启动目录，读工作区外由工具层拒绝，不在本规格内。）
        ext_dir = TemporaryDirectory()
        self.addCleanup(ext_dir.cleanup)
        ext_hosts = Path(ext_dir.name) / "hosts.txt"
        ext_hosts.write_text("127.0.0.1 localhost\n", encoding="utf-8")
        refusals, _, results = script("workspace-write", [tool_call("read_file", {"path": str(ext_hosts)})], READER)
        self.assertEqual(refusals, [])
        self.assertIn("localhost", results[0])

        # workspace-write：工作区内放行，改动进汇总。
        refusals, changed, results = script(
            "workspace-write", [tool_call("write_file", {"path": "inside.txt", "content": "x"})], WRITER)
        self.assertEqual(refusals, [])
        self.assertNotIn("Error", results[0])
        self.assertEqual((self.root / "inside.txt").read_text(), "x")
        self.assertEqual(changed, [str((self.root / "inside.txt").resolve())])
        refusals, _, results = script("workspace-write", [tool_call("run_shell_command", {"args": ["git", "--version"]})], WRITER)
        self.assertEqual(refusals, [])
        self.assertIn("git version", results[0])

        # workspace-write：越界写与危险命令直接拒绝，动作没有发生。
        refusals, _, _ = script("workspace-write", [tool_call("write_file", {"path": str(outside), "content": "x"})], WRITER)
        self.assertEqual(len(refusals), 1)
        self.assertIn("可写范围之外", refusals[0])
        self.assertFalse(outside.exists())
        refusals, _, results = script("workspace-write", [tool_call("run_shell_command", {"args": [forced, "-f", "."]})], WRITER)
        self.assertEqual(len(refusals), 1)
        self.assertIn("删除关键路径", refusals[0])
        self.assertIn("删除关键路径", results[0])

        # danger-full-access：写不拦，危险命令照样拒绝。
        refusals, _, results = script("danger-full-access", [tool_call("run_shell_command", {"args": [forced, "-f", "."]})], WRITER)
        self.assertEqual(len(refusals), 1)
        self.assertIn("删除关键路径", results[0])
        refusals, _, _ = script("danger-full-access", [tool_call("write_file", {"path": str(outside), "content": "x"})], WRITER)
        self.assertEqual(refusals, [])
        self.assertEqual(outside.read_text(), "x")

    def test_wait_timeout_then_result_arrives_in_same_turn_once(self):
        release = Event()
        check = self

        class Child(FakeModel):
            async def ainvoke(self, **kwargs):
                await asyncio.to_thread(release.wait, 2)
                return text("child result")

        class Parent(FakeModel):
            def invoke(self, **kwargs):
                messages = [json.loads(m.content) for m in kwargs["messages"] if m.role == "tool"]
                if len(messages) == 3:
                    check.assertEqual(messages[-1]["status"], "timed_out")
                    check.assertEqual(messages[-1]["timeout_ms"], 10)
                    release.set()
                return super().invoke(**kwargs)

        main = self.main([], {"worker": lambda: Child([])})
        main.model = Parent([register(bundle("worker")), delegate("worker"),
                             tool_call("wait_agent", {"timeout_ms": 1}),
                             tool_call("wait_agent", {"timeout_ms": 150_000}),
                             tool_call("wait_agent", {"timeout_ms": 1000}),
                             tool_call("wait_agent", {"timeout_ms": 10}), text("parent done")])
        out = self.run_main(main)
        self.assertEqual(out[1]["tasks"][0]["status"], "submitted")
        self.assertEqual(out[2]["status"], "timed_out")
        self.assertIn("120000", out[3]["error"])
        self.assertEqual(out[4]["tasks"][0]["content"], "child result")
        self.assertEqual(out[5]["status"], "timed_out")

    def test_print_json_delivers_unclaimed_results_before_final_record(self):
        parent = self.main([], {"worker": lambda: FakeModel([text("stock available")])})

        class Parent(FakeModel):
            def invoke(self, **kwargs):
                if len(self.script) == 1:
                    prompt = "\n".join(str(m.content) for m in kwargs["messages"])
                    if "stock available" in prompt:
                        self.script.clear()
                        return text("quote with stock")
                return super().invoke(**kwargs)

        parent.model = Parent([register(bundle("worker")), delegate("worker"),
                               text("checking stock"), text("missing stock result")])
        self.settings.set("memory.user_id", "user")
        state = SimpleNamespace(
            runnable=parent, background_delegation=self.background, session_id="print",
            delegation_owner=("user", "print"), approved={}, settings=self.settings,
            catalog=None, provider="offline", model_id="worker", memory=None,
        )
        output = io.StringIO()
        with (mock.patch("aaa.cli.app.remember_session"),
              mock.patch("aaa.cli.app.vision_of", return_value=False),
              mock.patch("aaa.cli.app.max_images_of", return_value=5),
              contextlib.redirect_stdout(output)):
            self.assertEqual(run_once(state, "price please", "json"), 0)
        records = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([row["content"] for row in records if row["type"] == "result"], ["quote with stock"])

    def test_print_json_keeps_finished_results_if_another_never_settles(self):
        class Held(FakeModel):
            async def ainvoke(self, **kwargs):
                await asyncio.Event().wait()

        self.settings.set("delegation.timeout", 0.5)
        parent = self.main([], {"worker": lambda: FakeModel([text("stock available")]), "held": lambda: Held([])})
        check = self

        class Parent(FakeModel):
            def invoke(self, **kwargs):
                if not self.script:
                    prompt = "\n".join(str(m.content) for m in kwargs["messages"])
                    check.assertIn("stock available", prompt)
                    check.assertIn("未取得子任务终态", prompt)
                    return text("partial quote")
                return super().invoke(**kwargs)

        parent.model = Parent([register(bundle("worker")), register(bundle("held", actor("held"))),
                               delegate("worker", "held"), text("checking stock")])
        self.settings.set("memory.user_id", "user")
        state = SimpleNamespace(
            runnable=parent, background_delegation=self.background, session_id="print",
            delegation_owner=("user", "print"), approved={}, settings=self.settings,
            catalog=None, provider="offline", model_id="worker", memory=None,
        )
        output = io.StringIO()
        with (mock.patch("aaa.cli.app.remember_session"),
              mock.patch("aaa.cli.app.vision_of", return_value=False),
              mock.patch("aaa.cli.app.max_images_of", return_value=5),
              contextlib.redirect_stdout(output)):
            self.assertEqual(run_once(state, "price please", "json"), 0)
        records = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual([row["content"] for row in records if row["type"] == "result"], ["partial quote"])

    def test_child_run_is_attributed_to_the_parent_session(self):
        """子任务 run 的 metadata 带主会话与渠道归因，账本据此把它并入主会话；模型看到的行没有这些内部键。"""
        import sqlite3

        from agno.metrics import MessageMetrics
        from agno.models.response import ModelResponse

        from aaa.usage import ledger

        spec = bundle("worker", actor())
        model = FakeModel([ModelResponse(
            content="worker done",
            response_usage=MessageMetrics(
                input_tokens=300, output_tokens=20, cache_read_tokens=100, total_tokens=320,
            ),
        )])
        out = self.run_main(self.main([register(spec), delegate("worker")], {"worker": lambda: model}))

        rows = [row for payload in out for row in payload.get("tasks", [])]
        self.assertTrue(rows, out)
        self.assertEqual([key for row in rows for key in row if key.startswith("aaa_")], [])

        run = self.background._database().get_run(rows[-1]["run_id"])
        self.assertEqual(run.metadata["aaa_parent_session_id"], "first")
        self.assertEqual(run.metadata["aaa_model_channels"], {"worker": "offline"})

        usage_db = self.root / "usage.db"
        ledger.sync(None, self.root / "no-main.db", usage_db, self.root / "delegations.db")
        with contextlib.closing(sqlite3.connect(usage_db)) as conn:
            stored = conn.execute(
                "SELECT session_id, parent_session_id, input_tokens, output_tokens, cache_read_tokens"
                " FROM usage_events"
            ).fetchall()
        self.assertEqual(stored, [(run.session_id, "first", 300, 20, 100)])

