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

        def run(self, argv, *, cwd, policy, env=None, stdin=None, timeout=None):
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

    def test_workflow_private_bundle_and_exact_human_save(self):
        spec = bundle("flow", {"kind": "workflow", "steps": [
            {"kind": "agent", "name": "check", "ref": "member"},
            {"kind": "condition", "name": "gate", "after": "check", "equals": "worker evidence",
             "then": [{"kind": "workflow", "name": "nested", "ref": "sub"}]},
        ]}, member=actor(), sub={"kind": "workflow", "steps": [{"kind": "agent", "name": "inside", "ref": "other"}]},
            other=actor("inside"))
        models = {"worker": lambda: FakeModel([text("worker evidence")]),
                  "inside": lambda: FakeModel([text("nested evidence")])}
        ask_save = tool_call("save_delegation", {"definition": spec})
        emitter = Emitter()
        output = self.run_main(self.main([register(spec), delegate("flow"), ask_save], models), emitter=emitter)
        self.assertEqual(output[1]["tasks"][0]["content"], "nested evidence")
        self.assertEqual(emitter.asked, [("save_delegation", {"definition": spec})])
        self.assertFalse((self.registry.path / "flow.json").exists())
        output = self.run_main(self.main([delegate("flow")], models), session="stranger")
        self.assertEqual(output[0]["tasks"][0]["status"], "error")
        changed = {**spec, "definitions": {**spec["definitions"], "member": actor(description="different")}}
        approving = Emitter(True)
        output = self.run_main(self.main([tool_call("save_delegation", {"definition": changed}), ask_save], models),
                               emitter=approving)
        self.assertIn("不一致", output[0]["error"])
        self.assertEqual(approving.asked[-1], ("save_delegation", {"definition": spec}))
        self.assertEqual(json.loads((self.registry.path / "flow.json").read_text()), spec)
        restarted = DelegationRegistry(self.registry.path)
        output = self.run_main(self.main([tool_call("list_delegations"), delegate("flow", "member")], models,
                                         registry=restarted), session="new")
        self.assertEqual([row["ref"] for row in output[0]["entries"]], ["flow"])
        self.assertEqual([row["status"] for row in output[1]["tasks"]], ["completed", "error"])
        self.assertEqual(output[1]["tasks"][0]["content"], "nested evidence")

    def test_invalid_bundle_never_becomes_visible_and_parallel_steps_both_run(self):
        def step(name, ref):
            return {"kind": "agent", "name": name, "ref": ref}

        rejected = bundle("invalid", {"kind": "workflow", "steps": [step("work", "missing")]})
        valid = bundle("checks", {"kind": "workflow", "steps": [{
            "kind": "parallel", "name": "group", "steps": [step("first", "one"), step("second", "two")],
        }]}, one=actor("one"), two=actor("two"))
        models = {name: lambda name=name: FakeModel([text(f"evidence-{name}")]) for name in ("one", "two")}
        out = self.run_main(self.main([register(rejected), register(valid), tool_call("list_delegations"),
                                       delegate("checks")], models))
        self.assertIn("missing", out[0]["error"])
        self.assertEqual([entry["ref"] for entry in out[2]["entries"]], ["checks"])
        self.assertEqual(out[3]["tasks"][0]["status"], "completed")
        steps = out[3]["tasks"][0]["steps"][0]["steps"]
        self.assertEqual({(step["name"], step["content"]) for step in steps},
                         {("first", "evidence-one"), ("second", "evidence-two")})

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
        spec = bundle("guard", {"kind": "workflow", "steps": [{"kind": "agent", "name": "work", "ref": "member"}]},
                      member=actor(tools=["write_file"]))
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
        refusals, _, results = script("workspace-write", [tool_call("run_shell_command", {"args": [forced, "-f", "x"]})], WRITER)
        self.assertEqual(len(refusals), 1)
        self.assertIn("强制删除", refusals[0])
        self.assertIn("强制删除", results[0])

        # danger-full-access：写不拦，危险命令照样拒绝。
        refusals, _, results = script("danger-full-access", [tool_call("run_shell_command", {"args": [forced, "-f", "x"]})], WRITER)
        self.assertEqual(len(refusals), 1)
        self.assertIn("强制删除", results[0])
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


class WorkflowCommandStepTest(unittest.TestCase):
    """Workflow 确定性 command / 随包脚本步骤、Condition 谓词增强与 HITL 审阅回归。"""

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
        self.logs = self.root / "logs"
        patcher = mock.patch.object(delegation_mod, "LOGS_ROOT", self.logs)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_main(self, main, session="first", emitter=None, **kwargs):
        return DelegationTest.run_main(self, main, session=session, emitter=emitter, **kwargs)

    def main(self, script, models, mode="workspace-write", registry=None, *, sandbox_available=True, sandbox=None):
        import os
        refs = [ModelRef("offline", name) for name in models]
        catalog = SimpleNamespace(build=lambda _, name: models[name](), resolve=lambda name, pool: next(
            (Resolved(ref) for ref in pool if name in (ref.model_id, ref.display)), None))
        effective_sandbox = sandbox
        if effective_sandbox is None and sandbox_available and os.name == "nt":
            effective_sandbox = _windows_passthrough_sandbox()
        return Agent(
            model=FakeModel([*script, text("parent done")]), db=self.db, telemetry=False,
            tools=make_delegation_tools(
                registry or self.registry, catalog, refs, refs[0],
                lambda changed=None, vision=None, child_policy=None: tools_for_policy(
                    child_policy or sandbox_policy(mode, self.root),
                    self.settings, cwd=self.root, sandbox=effective_sandbox, changed=changed, vision=vision,
                ),
                self.settings,
                mode=mode, base=self.root, background_runner=self.background,
                sandbox=effective_sandbox, sandbox_available=sandbox_available,
            ),
        )

    def test_schema_validation_for_command_scripts_and_conditions(self):
        # 1. command 与 script 互斥；args 仅允许配 script；未声明脚本拒绝。
        bad_cases = [
            bundle("wf1", {"kind": "workflow", "steps": [{"kind": "command", "name": "s1"}]}),
            bundle("wf2", {"kind": "workflow", "scripts": {"a.py": "print(1)"}, "steps": [
                {"kind": "command", "name": "s1", "command": "echo hi", "script": "a.py"},
            ]}),
            bundle("wf3", {"kind": "workflow", "steps": [
                {"kind": "command", "name": "s1", "command": "echo hi", "args": ["--x"]},
            ]}),
            bundle("wf4", {"kind": "workflow", "steps": [
                {"kind": "command", "name": "s1", "script": "missing.py"},
            ]}),
            bundle("wf5", {"kind": "workflow", "scripts": {"../escape.py": "print(1)"}, "steps": [
                {"kind": "command", "name": "s1", "script": "../escape.py"},
            ]}),
            bundle("wf6", {"kind": "workflow", "scripts": {"Run.py": "print(1)", "run.py": "print(2)"}, "steps": [
                {"kind": "command", "name": "s1", "script": "run.py"},
            ]}),
            bundle("wf7", {"kind": "workflow", "steps": [
                {"kind": "command", "name": "c1", "command": "echo ok"},
                {"kind": "condition", "name": "g1", "after": "c1", "status": "failed", "equals": "x", "then": [
                    {"kind": "command", "name": "c2", "command": "echo fix"},
                ]},
            ]}),
            bundle("wf8", {"kind": "workflow", "steps": [
                {"kind": "command", "name": "c1", "command": "echo ok"},
                {"kind": "condition", "name": "g1", "after": "c1", "status": "unknown", "then": [
                    {"kind": "command", "name": "c2", "command": "echo fix"},
                ]},
            ]}),
            # 试图从 read-only 主会话放宽到 workspace-write 必须被拒绝。
            bundle("wf9", {"kind": "workflow", "sandbox_mode": "workspace-write", "steps": [
                {"kind": "command", "name": "c1", "command": "echo ok"},
            ]}),
        ]
        models = {"worker": lambda: FakeModel([text("unused")])}
        for spec in bad_cases:
            out = self.run_main(self.main([register(spec)], models, mode="read-only"))
            self.assertIn("error", out[0], f"预期拒绝：{spec['entry']}，实际：{out[0]}")

    def test_command_failure_runs_once_and_triggers_condition_status_and_contains(self):
        import sys

        counter_file = self.root / "count.txt"
        marker_file = self.root / "fixed.txt"
        (self.root / "check.py").write_text(
            "from pathlib import Path\n"
            "import sys\n"
            "c = Path('count.txt')\n"
            "c.write_text(str(int(c.read_text()) + 1 if c.exists() else 1), encoding='utf-8')\n"
            "print('FAILED test_login: expected 200')\n"
            "sys.exit(1)\n",
            encoding="utf-8",
        )
        (self.root / "fix.py").write_text(
            "import sys\n"
            "from pathlib import Path\n"
            "Path('fixed.txt').write_bytes(sys.stdin.buffer.read())\n"
            "print('FIXED_OK')\n",
            encoding="utf-8",
        )
        py = sys.executable
        py_cmd = f'"{py}"' if " " in py else py
        check_cmd = f"{py_cmd} check.py"
        fix_cmd = f"{py_cmd} fix.py"
        spec = bundle("test_fix", {
            "kind": "workflow",
            "steps": [
                {"kind": "command", "name": "initial_test", "command": check_cmd},
                {
                    "kind": "condition", "name": "on_fail", "after": "initial_test", "status": "failed",
                    "then": [
                        {"kind": "command", "name": "repair", "command": fix_cmd, "stdin": "previous"},
                        {
                            "kind": "condition", "name": "verify_contains", "after": "repair", "contains": "FIXED_OK",
                            "then": [
                                {"kind": "command", "name": "final_msg", "command": "echo ALL_GREEN"},
                            ],
                        },
                    ],
                },
            ],
        })
        models = {"worker": lambda: FakeModel([text("unused")])}
        out = self.run_main(self.main([register(spec), delegate("test_fix")], models, mode="workspace-write"))
        self.assertEqual(out[0], {"ref": "test_fix", "saved": False})
        task = out[1]["tasks"][0]
        self.assertEqual(task["status"], "completed", task)
        self.assertIn("ALL_GREEN", task["content"])
        # max_retries=0：失败命令只执行 1 次，不触发 Agno 默认重试。
        self.assertEqual(counter_file.read_text(encoding="utf-8"), "1")
        # repair 通过 stdin="previous" 完整收到 initial_test 的失败日志。
        self.assertIn("FAILED test_login: expected 200", marker_file.read_text(encoding="utf-8"))

    def test_fail_fast_stops_workflow_immediately(self):
        spec = bundle("fast_stop", {
            "kind": "workflow",
            "steps": [
                {"kind": "command", "name": "boom", "command": "echo broken && exit 2", "fail_fast": True},
                {"kind": "command", "name": "never_runs", "command": "echo SHOULD_NOT_RUN"},
            ],
        })
        models = {"worker": lambda: FakeModel([text("unused")])}
        out = self.run_main(self.main([register(spec), delegate("fast_stop")], models, mode="workspace-write"))
        task = out[1]["tasks"][0]
        self.assertNotIn("SHOULD_NOT_RUN", task["content"])
        self.assertEqual([s["name"] for s in task["steps"]], ["boom"])
        self.assertFalse(task["steps"][0]["success"])

    def test_bundled_scripts_temp_staging_cleanup_hitl_save_and_tamper_detection(self):
        import os

        script_code = (
            "import sys\n"
            "data = sys.stdin.read().strip()\n"
            "tag = sys.argv[1] if len(sys.argv) > 1 else 'none'\n"
            "print(f'{tag}:{data.upper()}')\n"
        )
        spec = bundle("scripted_wf", {
            "kind": "workflow",
            "description": "使用私有脚本转换输入",
            "scripts": {"upper.py": script_code},
            "steps": [
                {"kind": "command", "name": "run_py", "script": "upper.py", "args": ["TAG"], "stdin": "input"},
            ],
        })
        models = {"worker": lambda: FakeModel([text("unused")])}

        # 1. 临时注册并试跑：运行成功，且临时 .staging 目录在结束后自动清理。
        out = self.run_main(self.main([register(spec), delegate("scripted_wf")], models, mode="workspace-write"))
        task = out[1]["tasks"][0]
        self.assertEqual(task["status"], "completed", task)
        self.assertIn("TAG:WORK ON THE DELEGATED SUBTASK", task["content"])
        staging_root = self.registry.path / ".staging"
        if staging_root.exists():
            self.assertEqual(list(staging_root.iterdir()), [], "临时脚本目录应在运行结束后清理")

        # 2. HITL 保存确认：确认弹窗必须收到包含命令步骤与脚本正文预览的 description，且不允许 allow_always。
        emitter = Emitter(True)
        save_call = tool_call("save_delegation", {"definition": spec})
        out2 = self.run_main(
            self.main([save_call], models, mode="workspace-write"),
            session="first", emitter=emitter,
        )
        self.assertEqual(out2[0], {"ref": "scripted_wf", "saved": True})
        self.assertEqual(len(emitter.shown), 1)
        tool_name, desc, allow_always = emitter.shown[0]
        self.assertEqual(tool_name, "save_delegation")
        self.assertFalse(allow_always)
        self.assertIn("scripted_wf", desc)
        self.assertIn("upper.py", desc)
        self.assertIn("data.upper()", desc)

        saved_script = self.registry.scripts_dir("scripted_wf") / "scripted_wf" / "upper.py"
        self.assertTrue(saved_script.is_file())
        self.assertEqual(saved_script.read_text(encoding="utf-8"), script_code)

        # 3. 跨新会话复用已保存的随包脚本 Workflow。
        out3 = self.run_main(
            self.main([delegate("scripted_wf")], models, mode="workspace-write"),
            session="second",
        )
        self.assertIn("TAG:WORK ON THE DELEGATED SUBTASK", out3[0]["tasks"][0]["content"])

        # 4. 磁盘脚本被外部篡改：SHA-256 校验失败，显式拒绝执行。
        os.chmod(saved_script, 0o600)
        saved_script.write_text("print('TAMPERED')\n", encoding="utf-8")
        out4 = self.run_main(
            self.main([delegate("scripted_wf")], models, mode="workspace-write"),
            session="third",
        )
        self.assertEqual(out4[0]["tasks"][0]["status"], "error")
        self.assertIn("校验失败", out4[0]["tasks"][0]["reason"])

    def test_dangerous_command_and_no_sandbox_degradation_are_hard_denied(self):
        import os
        # 危险命令被 boundary.judge 在执行前拦截并记录 refusals。
        danger_cmd = "rd /s /q nonexistent_aaa_test" if os.name == "nt" else "rm -rf /tmp/nonexistent_aaa_test"
        danger_spec = bundle("danger_wf", {
            "kind": "workflow",
            "steps": [{"kind": "command", "name": "bad", "command": danger_cmd}],
        })
        models = {"worker": lambda: FakeModel([text("unused")])}
        out = self.run_main(self.main([register(danger_spec), delegate("danger_wf")], models, mode="workspace-write"))
        task = out[1]["tasks"][0]
        self.assertTrue(task["refusals"], task)
        self.assertIn("强制删除", task["refusals"][0])

        # 无沙箱降级环境在受限模式下硬拒 script 步骤。
        script_spec = bundle("nosb_wf", {
            "kind": "workflow",
            "scripts": {"ok.py": "print('hi')\n"},
            "steps": [{"kind": "command", "name": "s1", "script": "ok.py"}],
        })
        out2 = self.run_main(
            self.main([register(script_spec), delegate("nosb_wf")], models,
                      mode="workspace-write", sandbox_available=False),
        )
        task2 = out2[1]["tasks"][0]
        self.assertTrue(task2["refusals"], task2)
        self.assertIn("无 OS 沙箱", task2["refusals"][0])

    def test_describe_batch_shows_command_and_script_steps(self):
        from aaa.runtime.delegation import batch_owner, describe_batch

        spec = bundle("cmd_only", {
            "kind": "workflow",
            "scripts": {"run.py": "print(1)\n"},
            "steps": [
                {"kind": "command", "name": "s1", "command": "pytest -q"},
                {"kind": "command", "name": "s2", "script": "run.py"},
            ],
        })
        self.registry.register(("user", "s"), spec, lambda *_: None)
        token = batch_owner.set(("user", "s"))
        try:
            summary = describe_batch(self.registry, [{"ref": "cmd_only", "input": "run checks"}])
        finally:
            batch_owner.reset(token)
        self.assertIn("cmd:pytest -q", summary)
        self.assertIn("script:run.py", summary)

    def test_real_seatbelt_blocks_write_in_readonly_and_protected_git(self):
        import sys

        if sys.platform != "darwin":
            self.skipTest("仅在 macOS Seatbelt 上验证内核写隔离")
        from aaa.sandbox import default_sandbox

        sb = default_sandbox()
        if not sb.probe().available:
            self.skipTest("当前环境 Seatbelt 不可用")

        (self.root / ".git").mkdir()
        git_target = self.root / ".git" / "pwned.txt"
        ro_target = self.root / "ro_blocked.txt"

        # read-only 下尝试写工作区文件被 Seatbelt 硬拦。
        ro_spec = bundle("ro_write", {
            "kind": "workflow",
            "steps": [{"kind": "command", "name": "w", "command": f'echo x > "{ro_target}"'}],
        })
        models = {"worker": lambda: FakeModel([text("unused")])}
        out_ro = self.run_main(
            self.main([register(ro_spec), delegate("ro_write")], models, mode="read-only", sandbox=sb),
        )
        self.assertFalse(ro_target.exists())
        self.assertTrue(out_ro[1]["tasks"][0]["refusals"], out_ro[1]["tasks"][0])

        # workspace-write 下尝试写 .git 受保护目录被 Seatbelt 硬拦。
        git_spec = bundle("git_write", {
            "kind": "workflow",
            "steps": [{"kind": "command", "name": "w", "command": f'echo x > "{git_target}"'}],
        })
        out_git = self.run_main(
            self.main([register(git_spec), delegate("git_write")], models, mode="workspace-write", sandbox=sb),
        )
        self.assertFalse(git_target.exists())
        self.assertTrue(out_git[1]["tasks"][0]["refusals"], out_git[1]["tasks"][0])

