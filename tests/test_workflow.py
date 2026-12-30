"""独立 Workflow 资产：定义、装配、后台/前台运行、HITL、脚本与账本回归。"""

import asyncio
import contextlib
import io
import json
import os
import sqlite3
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import mock

from agno.agent import Agent
from agno.db.sqlite import SqliteDb
from agno.metrics import MessageMetrics
from agno.models.response import ModelResponse
from agno.run import RunContext
from agno.tools.function import Function
from fixtures import FakeModel, text, tool_call

from aaa.boundary.policy import sandbox_policy
from aaa.cli.run import stream_run
from aaa.config.settings import Settings
from aaa.model.catalog import ModelRef, Resolved
from aaa.runtime import delegation as delegation_mod
from aaa.runtime import workflow_runtime as workflow_runtime_mod
from aaa.runtime.agent import tools_for_policy
from aaa.runtime.delegation import batch_owner, describe_batch, make_delegation_tools
from aaa.runtime.delegation_background import BackgroundDelegation, _usage_events
from aaa.runtime.delegation_registry import DelegationRegistry
from aaa.runtime.workflow_runtime import make_workflow_runtime
from aaa.runtime.workflow_tools import make_workflow_tools, workflow_save_approvals
from aaa.usage import ledger
from aaa.workflow.definition import (
    compile_input_schema,
    describe_definition,
    has_human_review,
    validate_inputs,
)
from aaa.workflow.registry import WorkflowRegistry


class Emitter:
    def __init__(self, grant=False):
        self.grant = grant
        self.asked = []
        self.shown = []

    def event(self, kind, **data):
        pass

    def close(self):
        pass

    def ask_approval(self, name, args, description=None, allow_always=True, mandatory=False):
        self.asked.append((name, args))
        self.shown.append((name, description, allow_always))
        return self.grant


def _windows_passthrough_sandbox():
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


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.settings = Settings({"workflow.summary_max_chars": 600, "delegation.summary_max_chars": 600,
                                  "delegation.wait_min_ms": 10})
        self.delegation = DelegationRegistry(self.root / "delegations")
        self.workflows = WorkflowRegistry(self.root / "workflows")
        self.logs = self.root / "logs"
        for module in (delegation_mod, workflow_runtime_mod):
            patcher = mock.patch.object(module, "LOGS_ROOT", self.logs)
            patcher.start()
            self.addCleanup(patcher.stop)

    def new_background(self):
        bg = BackgroundDelegation(
            self.settings, self.root / "delegations.db",
            workflow_path=self.root / "workflow-runs.db",
        )
        self.addCleanup(bg.dispose)
        return bg

    def models_setup(self, models):
        refs = [ModelRef("offline", name) for name in models]
        catalog = SimpleNamespace(
            build=lambda _, name: models[name](),
            resolve=lambda name, pool: next(
                (Resolved(ref) for ref in pool if name in (ref.model_id, ref.display)), None
            ),
        )
        return refs, catalog

    def runtime(self, models, mode="workspace-write", *, background=None, sandbox=None,
                sandbox_available=True, approval="never", ask_approval=None, registry=None):
        if not models:
            models = {"unused": lambda: FakeModel([text("unused")])}
        refs, catalog = self.models_setup(models)
        sandbox = sandbox if sandbox is not None else (
            _windows_passthrough_sandbox() if os.name == "nt" else None
        )
        policy = sandbox_policy(mode, self.root)

        def build_tools(changed=None, vision=None, child_policy=None):
            return tools_for_policy(
                child_policy or policy, self.settings, cwd=self.root,
                sandbox=sandbox, changed=changed, vision=vision,
            )

        return make_workflow_runtime(
            registry or self.workflows, self.delegation, catalog, refs, refs[0],
            build_tools, self.settings, mode=mode, base=self.root, parent_policy=policy,
            sandbox=sandbox, sandbox_available=sandbox_available,
            background_runner=background, approval=approval, ask_approval=ask_approval,
        )

    def run_background(self, runtime, owner, name, inputs, timeout=6.0):
        bg = self.new_background()
        runtime.background_runner = bg
        result = {}

        async def execute():
            bg.attach(asyncio.get_running_loop(), None)
            try:
                result["submitted"] = await asyncio.to_thread(runtime.submit, owner, name, inputs)
                deadline = asyncio.get_running_loop().time() + timeout
                while asyncio.get_running_loop().time() < deadline:
                    await asyncio.sleep(0.05)
                    await bg.drain()
                    rows = bg.take(owner)
                    if rows:
                        return rows
                return []
            finally:
                await bg.close()

        return asyncio.run(execute())

    def run_foreground(self, runtime, owner, name, inputs, *, ask_approval=None, on_event=None,
                       ask_user_input=None, ask_route_selection=None):
        async def execute():
            db = SqliteDb(db_file=str(self.root / "workflow-runs.db"))
            try:
                return await runtime.run_foreground(
                    owner, name, inputs, db=db, on_event=on_event,
                    ask_approval=ask_approval, ask_user_input=ask_user_input,
                    ask_route_selection=ask_route_selection,
                )
            finally:
                db.db_engine.dispose()

        return asyncio.run(execute())

    def main_agent(self, script, models, runtime, mode="workspace-write"):
        if not models:
            models = {"unused": lambda: FakeModel([text("unused")])}
        refs, catalog = self.models_setup(models)
        sandbox = _windows_passthrough_sandbox() if os.name == "nt" else None
        policy = sandbox_policy(mode, self.root)

        def build_tools(changed=None, vision=None, child_policy=None):
            return tools_for_policy(
                child_policy or policy, self.settings, cwd=self.root,
                sandbox=sandbox, changed=changed, vision=vision,
            )

        tools = [
            *make_workflow_tools(runtime),
            *make_delegation_tools(
                self.delegation, catalog, refs, refs[0], build_tools, self.settings,
                mode=mode, base=self.root, background_runner=runtime.background_runner,
                sandbox=sandbox, workflows=runtime,
            ),
        ]
        db = SqliteDb(db_file=str(self.root / "main.db"))
        self.addCleanup(db.db_engine.dispose)
        return Agent(model=FakeModel([*script, text("parent done")]), db=db, telemetry=False, tools=tools)

    def run_main(self, main, runtime, session="first", emitter=None, wait_results=False):
        bg = runtime.background_runner or self.new_background()
        runtime.background_runner = bg

        async def execute():
            bg.attach(asyncio.get_running_loop(), None)
            try:
                result = await asyncio.to_thread(
                    stream_run, main, "parent task", session, user_id="user",
                    emitter=emitter or Emitter(), approval="on-request",
                )
                if wait_results:
                    for _ in range(40):
                        await asyncio.sleep(0.05)
                        await bg.drain()
                        if bg.take(("user", session)):
                            break
                return result
            finally:
                await bg.close()

        result = asyncio.run(execute())
        self.assertFalse(result.get("error"), result)

    # ── 定义、私有 actor 与保存 ─────────────────────────────────────────────
    def test_private_actors_condition_nested_workflow_and_registration(self):
        definition = {
            "name": "flow",
            "description": "嵌套流程",
            "steps": [
                {"kind": "agent", "name": "check", "ref": "member"},
                {"kind": "condition", "name": "gate", "after": "check", "equals": "worker evidence",
                 "then": [{"kind": "workflow", "name": "nested", "ref": "sub"}]},
            ],
            "actors": {
                "member": {"kind": "agent", "instructions": "Do", "model": "worker"},
                "sub": {"kind": "workflow", "steps": [
                    {"kind": "agent", "name": "inside", "ref": "other"},
                ]},
                "other": {"kind": "agent", "instructions": "Inside", "model": "inside"},
            },
        }
        models = {"worker": lambda: FakeModel([text("worker evidence")]),
                  "inside": lambda: FakeModel([text("nested evidence")])}
        runtime = self.runtime(models)
        owner = ("u1", "s1")
        self.assertEqual(runtime.register(owner, definition), "flow")
        result = self.run_background(runtime, owner, "flow", "go")
        self.assertEqual(result[0]["status"], "completed", result)
        self.assertEqual(result[0]["content"], "nested evidence")
        self.assertEqual([entry["name"] for entry in self.workflows.discover(owner)], ["flow"])
        self.assertEqual(self.workflows.discover(("u2", "s2")), [])
        self.assertIn("flow", describe_definition(definition))

    def test_invalid_definition_never_becomes_visible_and_parallel_runs_both(self):
        def step(name, ref):
            return {"kind": "agent", "name": name, "ref": ref}

        invalid = {"name": "invalid", "steps": [step("work", "missing")], "actors": {}}
        valid = {
            "name": "checks",
            "steps": [{"kind": "parallel", "name": "group",
                       "steps": [step("first", "one"), step("second", "two")]}],
            "actors": {"one": {"kind": "agent", "instructions": "1", "model": "one"},
                       "two": {"kind": "agent", "instructions": "2", "model": "two"}},
        }
        models = {name: (lambda name=name: FakeModel([text(f"evidence-{name}")]))
                  for name in ("one", "two")}
        runtime = self.runtime(models)
        with self.assertRaises(ValueError) as caught:
            runtime.register(("u", "s"), invalid)
        self.assertIn("missing", str(caught.exception))
        self.assertEqual(self.workflows.discover(("u", "s")), [])
        runtime.register(("u", "s"), valid)
        result = self.run_background(runtime, ("u", "s"), "checks", "go")
        self.assertEqual(result[0]["status"], "completed", result)
        steps = result[0]["steps"][0]["steps"]
        self.assertEqual({(row["name"], row["content"]) for row in steps},
                         {("first", "evidence-one"), ("second", "evidence-two")})

    def test_save_requires_hitl_exact_snapshot_and_refuses_overwrite(self):
        definition = {"name": "saved", "steps": [
            {"kind": "command", "name": "c", "command": "echo HAS_SAVED"},
        ], "actors": {}}
        runtime = self.runtime({})
        owner = ("user", "s")
        runtime.register(owner, definition)
        ctx = RunContext(run_id="r1", session_id="s", user_id="user")
        tools = {
            tool.name if isinstance(tool, Function) else tool.__name__: tool
            for tool in make_workflow_tools(runtime)
        }
        save = tools["save_workflow"]
        self.assertIn("未获得本次定义保存确认", save.entrypoint(definition, ctx))
        from aaa.boundary.policy import signature
        changed = {**definition, "description": "different"}
        token = workflow_save_approvals.set({signature("save_workflow", {"definition": changed}): 1})
        try:
            self.assertIn("不一致", save.entrypoint(changed, ctx))
            token2 = workflow_save_approvals.set({signature("save_workflow", {"definition": definition}): 1})
            try:
                self.assertEqual(json.loads(save.entrypoint(definition, ctx))["saved"], True)
            finally:
                workflow_save_approvals.reset(token2)
        finally:
            workflow_save_approvals.reset(token)
        saved = self.workflows.public("saved")
        self.assertEqual(saved, definition)
        with self.assertRaises(ValueError) as caught:
            runtime.register(("u3", "s3"), definition)
        self.assertIn("重名", str(caught.exception))
        self.assertEqual(json.loads((self.workflows.path / "saved.json").read_text(encoding="utf-8")), definition)

    def test_workflow_tools_and_delegation_prefix_run_background(self):
        definition = {"name": "flow", "steps": [
            {"kind": "command", "name": "c", "command": "echo TOOL_DONE"},
        ], "actors": {}}
        bg = self.new_background()
        runtime = self.runtime({}, background=bg)
        owner = ("u", "s")
        runtime.register(owner, definition)
        ctx = RunContext(run_id="r1", session_id="s", user_id="u")
        tools = {}
        for tool in make_workflow_tools(runtime):
            tools[tool.name if isinstance(tool, Function) else tool.__name__] = (
                tool.entrypoint if isinstance(tool, Function) else tool
            )
        refs, catalog = self.models_setup({"unused": lambda: FakeModel([text("unused")])})
        policy = sandbox_policy("workspace-write", self.root)

        def build_tools(changed=None, vision=None, child_policy=None):
            return tools_for_policy(
                child_policy or policy, self.settings, cwd=self.root, changed=changed, vision=vision,
            )

        delegation_tools = {}
        for tool in make_delegation_tools(
            self.delegation, catalog, refs, refs[0], build_tools, self.settings,
            mode="workspace-write", base=self.root, background_runner=bg, workflows=runtime,
        ):
            delegation_tools[tool.name if isinstance(tool, Function) else tool.__name__] = (
                tool.entrypoint if isinstance(tool, Function) else tool
            )
        listed = json.loads(tools["list_workflows"](ctx))
        self.assertEqual([entry["name"] for entry in listed["entries"]], ["flow"])
        from aaa.runtime.delegation import parent_run_id
        parent_token = parent_run_id.set("r1")
        try:
            async def execute():
                bg.attach(asyncio.get_running_loop(), None)
                try:
                    p1 = await asyncio.to_thread(tools["run_workflow"], "flow", "go", ctx)
                    p2 = await asyncio.to_thread(
                        delegation_tools["delegate_task"],
                        [{"ref": "workflow:flow", "input": "do it"}], ctx,
                    )
                    deadline = asyncio.get_running_loop().time() + 5
                    rows = []
                    while asyncio.get_running_loop().time() < deadline and len(rows) < 2:
                        await asyncio.sleep(0.05)
                        await bg.drain()
                        rows.extend(bg.take(owner))
                    return p1, p2, rows
                finally:
                    await bg.close()
            p1, p2, rows = asyncio.run(execute())
        finally:
            parent_run_id.reset(parent_token)
        self.assertEqual(json.loads(p1)["status"], "submitted")
        self.assertEqual(json.loads(p2)["status"], "submitted")
        self.assertEqual([row["content"].strip() for row in rows], ["TOOL_DONE", "TOOL_DONE"])

    # ── command / scripts / condition / loop / router / inputs ──────────────
    def test_schema_validation_for_command_scripts_conditions_loops_routers_and_inputs(self):
        bad = [
            {"name": "w1", "steps": [{"kind": "command", "name": "s"}]},
            {"name": "w2", "scripts": {"a.py": "print(1)"}, "steps": [
                {"kind": "command", "name": "s", "command": "echo", "script": "a.py"}]},
            {"name": "w3", "scripts": {"../escape.py": "print(1)"}, "steps": [
                {"kind": "command", "name": "s", "script": "../escape.py"}]},
            {"name": "w4", "scripts": {"Run.py": "print(1)", "run.py": "print(2)"}, "steps": [
                {"kind": "command", "name": "s", "script": "run.py"}]},
            {"name": "w5", "steps": [{"kind": "condition", "name": "g", "after": "missing",
                                      "status": "failed", "then": []}]},
            {"name": "w6", "steps": [{"kind": "loop", "name": "l", "steps": [
                {"kind": "command", "name": "c", "command": "echo"}]}]},
            {"name": "w7", "steps": [{"kind": "loop", "name": "l", "max_iterations": 0, "steps": [
                {"kind": "command", "name": "c", "command": "echo"}]}]},
            {"name": "w8", "steps": [{"kind": "router", "name": "r", "after": "c", "routes": []}]},
            {"name": "w9", "steps": [
                {"kind": "command", "name": "c", "command": "echo"},
                {"kind": "router", "name": "r", "after": "c", "routes": [
                    {"name": "a", "when": {"status": "unknown"}, "steps": []}]}]},
            {"name": "w10", "inputs": {"type": "object", "properties": {"x": {"type": "string"}},
                                       "required": ["y"]},
             "steps": [{"kind": "command", "name": "c", "command": "echo"}]},
            {"name": "w11", "steps": [{"kind": "command", "name": "c", "command": "echo",
                                       "human_review": {"requires_iteration_review": True}}]},
            {"name": "w12", "steps": [{"kind": "parallel", "name": "p", "steps": [
                {"kind": "command", "name": "c", "command": "echo"}],
                "human_review": {"requires_confirmation": True}}]},
        ]
        runtime = self.runtime({"worker": lambda: FakeModel([text("unused")])}, mode="read-only")
        for spec in bad:
            with self.subTest(name=spec["name"]):
                with self.assertRaises(ValueError):
                    runtime.validate_registration(spec)
        # read-only parent cannot be widened by workflow sandbox_mode
        widen = {"name": "w13", "sandbox_mode": "workspace-write", "steps": [
            {"kind": "command", "name": "c", "command": "echo"}]}
        with self.assertRaises(ValueError):
            runtime.validate_registration(widen)

    def test_inputs_schema_subset_and_structured_background_run(self):
        schema = {
            "type": "object",
            "required": ["topic", "count"],
            "additionalProperties": False,
            "properties": {
                "topic": {"type": "string", "minLength": 2},
                "count": {"type": "integer", "minimum": 1},
                "mode": {"type": "string", "enum": ["a", "b"], "default": "a"},
                "tags": {"type": "array", "items": {"type": "string"}, "default": []},
            },
        }
        model_cls = compile_input_schema(schema, "inputs_wf")
        value = model_cls(topic="hi", count=2).model_dump(by_alias=True)
        self.assertEqual(value["mode"], "a")
        definition = {
            "name": "inputs_wf", "inputs": schema,
            "steps": [
                {"kind": "command", "name": "show", "command": "cat", "stdin": "input"},
                {"kind": "agent", "name": "agent", "ref": "worker"},
            ],
            "actors": {"worker": {"kind": "agent", "instructions": "Use inputs", "model": "worker"}},
        }
        with self.assertRaises(ValueError):
            validate_inputs(definition, {"topic": "x", "count": 0})
        with self.assertRaises(ValueError):
            validate_inputs(definition, {"topic": "hi"})
        runtime = self.runtime({"worker": lambda: FakeModel([text("actor done")])})
        owner = ("u", "s")
        runtime.register(owner, definition)
        result = self.run_background(runtime, owner, "inputs_wf", {"topic": "hi", "count": 2})
        self.assertEqual(result[0]["status"], "completed", result)
        self.assertIn('"count": 2', result[0]["steps"][0]["content"])
        self.assertEqual(result[0]["content"], "actor done")
        # 无 schema 时文本输入仍可用，非文本拒绝。
        text_def = {"name": "text_wf", "steps": [
            {"kind": "command", "name": "cat", "command": "cat", "stdin": "input"}]}
        runtime.register(owner, text_def)
        result = self.run_background(runtime, owner, "text_wf", "hello")
        self.assertEqual(result[0]["content"].strip(), "hello")
        with self.assertRaises(ValueError):
            runtime.submit(owner, "text_wf", {"text": "bad"})

    def test_command_failure_runs_once_and_triggers_condition_status_and_contains(self):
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
            "import sys\nfrom pathlib import Path\n"
            "Path('fixed.txt').write_bytes(sys.stdin.buffer.read())\n"
            "print('FIXED_OK')\n",
            encoding="utf-8",
        )
        py = sys.executable
        py_cmd = f'"{py}"' if " " in py else py
        definition = {
            "name": "test_fix",
            "steps": [
                {"kind": "command", "name": "initial_test", "command": f"{py_cmd} check.py"},
                {"kind": "condition", "name": "on_fail", "after": "initial_test", "status": "failed",
                 "then": [
                     {"kind": "command", "name": "repair", "command": f"{py_cmd} fix.py", "stdin": "previous"},
                     {"kind": "condition", "name": "verify_contains", "after": "repair", "contains": "FIXED_OK",
                      "then": [{"kind": "command", "name": "final_msg", "command": "echo ALL_GREEN"}]},
                 ]},
            ],
            "actors": {},
        }
        runtime = self.runtime({})
        owner = ("u", "s")
        runtime.register(owner, definition)
        result = self.run_background(runtime, owner, "test_fix", "go")
        task = result[0]
        self.assertEqual(task["status"], "completed", task)
        self.assertIn("ALL_GREEN", task["content"])
        self.assertEqual(counter_file.read_text(encoding="utf-8"), "1")
        self.assertIn("FAILED test_login: expected 200", marker_file.read_text(encoding="utf-8"))

    def test_loop_end_condition_and_router_branches(self):
        count_file = self.root / "loop_count.txt"
        script = (
            "from pathlib import Path\n"
            "p = Path('loop_count.txt')\n"
            "n = int(p.read_text()) + 1 if p.exists() else 1\n"
            "p.write_text(str(n))\n"
            "print(n)\n"
        )
        (self.root / "step.py").write_text(script, encoding="utf-8")
        definition = {
            "name": "orchestrate",
            "steps": [
                {"kind": "command", "name": "classify", "command": "echo BUG"},
                {"kind": "router", "name": "route", "after": "classify",
                 "routes": [
                     {"name": "bug_branch", "when": {"contains": "BUG"},
                      "steps": [{"kind": "command", "name": "fix", "command": "echo FIXED"}]},
                     {"name": "doc_branch", "when": {"contains": "DOC"},
                      "steps": [{"kind": "command", "name": "doc", "command": "echo DOC"}]},
                 ],
                 "else": [{"kind": "command", "name": "fallback", "command": "echo OTHER"}]},
                {"kind": "loop", "name": "retry", "max_iterations": 4,
                 "end_condition": {"contains": "2"},
                 "steps": [{"kind": "command", "name": "tick", "script": "step.py"}]},
            ],
            "scripts": {"step.py": script},
        }
        runtime = self.runtime({})
        owner = ("u", "s")
        runtime.register(owner, definition)
        result = self.run_foreground(runtime, owner, "orchestrate", "go")
        self.assertEqual(result["status"], "completed", result)
        self.assertIn("FIXED", json.dumps(result["steps"], ensure_ascii=False))
        self.assertNotIn("doc_branch", json.dumps(result["steps"], ensure_ascii=False))
        self.assertEqual(count_file.read_text(encoding="utf-8"), "2")

    def test_scripts_staging_save_readonly_nested_and_tamper_detection(self):
        script_code = (
            "import sys\n"
            "data = sys.stdin.read().strip()\n"
            "tag = sys.argv[1] if len(sys.argv) > 1 else 'none'\n"
            "print(f'{tag}:{data.upper()}')\n"
        )
        definition = {
            "name": "scripted_wf",
            "description": "使用私有脚本",
            "scripts": {"upper.py": script_code},
            "steps": [
                {"kind": "command", "name": "run_py", "script": "upper.py", "args": ["TAG"], "stdin": "input"},
                {"kind": "workflow", "name": "nested", "ref": "sub"},
            ],
            "actors": {"sub": {"kind": "workflow", "scripts": {"inner.py": "print('INNER')\n"},
                               "steps": [{"kind": "command", "name": "inner", "script": "inner.py"}]}},
        }
        runtime = self.runtime({})
        owner = ("u", "s")
        runtime.register(owner, definition)
        result = self.run_background(runtime, owner, "scripted_wf", "go")
        self.assertEqual(result[0]["status"], "completed", result)
        self.assertIn("TAG:GO", result[0]["steps"][0]["content"])
        self.assertEqual(result[0]["steps"][1]["steps"][0]["content"].strip(), "INNER")
        staging_root = self.workflows.path / ".staging"
        if staging_root.exists():
            self.assertEqual(list(staging_root.iterdir()), [])
        self.workflows.save(owner, definition)
        saved_script = self.workflows.scripts_dir("scripted_wf") / "scripted_wf" / "upper.py"
        self.assertTrue(saved_script.is_file())
        self.assertEqual(saved_script.read_text(encoding="utf-8"), script_code)
        self.assertTrue(saved_script.stat().st_mode & 0o444)
        self.assertTrue((self.workflows.scripts_dir("scripted_wf") / "sub" / "inner.py").is_file())
        result = self.run_foreground(runtime, ("u2", "s2"), "scripted_wf", "world")
        self.assertIn("TAG:WORLD", result["steps"][0]["content"])
        os.chmod(saved_script, 0o600)
        saved_script.write_text("print('TAMPERED')\n", encoding="utf-8")
        with self.assertRaises(ValueError) as caught:
            runtime.prepare(owner, "scripted_wf")
        self.assertIn("校验失败", str(caught.exception))

    def test_command_approval_runs_only_once_in_the_judged_workspace(self):
        from aaa.sandbox import SandboxProbe, SandboxResult

        sandbox = mock.Mock()
        sandbox.probe.return_value = SandboxProbe(available=True)
        sandbox.run.return_value = SandboxResult(status="ok", exit_code=0)
        ask = mock.Mock(side_effect=[False, True])
        runtime = self.runtime({}, sandbox=sandbox, approval="on-request", ask_approval=ask)
        owner = ("u", "s")
        cmd = "rd /s /q ." if os.name == "nt" else "rm -rf ."
        runtime.register(owner, {"name": "purge", "steps": [
            {"kind": "command", "name": "check", "command": cmd}]})
        denied = self.run_foreground(runtime, owner, "purge", "go")
        sandbox.run.assert_not_called()
        self.assertIn("用户拒绝", denied["reasons"][0])
        self.run_foreground(runtime, owner, "purge", "go")
        self.assertEqual(ask.call_count, 2)
        sandbox.run.assert_called_once()
        self.assertEqual(sandbox.run.call_args.kwargs["cwd"], self.root.resolve())
        self.assertEqual(sandbox.run.call_args.kwargs["policy"], sandbox_policy("workspace-write", self.root))

    def test_dangerous_command_and_no_sandbox_degradation_are_hard_denied(self):
        danger_cmd = "rd /s /q ." if os.name == "nt" else "rm -rf ."
        definition = {"name": "danger_wf", "steps": [
            {"kind": "command", "name": "bad", "command": danger_cmd}]}
        runtime = self.runtime({})
        owner = ("u", "s")
        runtime.register(owner, definition)
        result = self.run_foreground(runtime, owner, "danger_wf", "go")
        self.assertTrue(result["reasons"], result)
        self.assertIn("删除关键路径", result["reasons"][0])
        script_def = {"name": "nosb_wf", "scripts": {"ok.py": "print('hi')\n"},
                      "steps": [{"kind": "command", "name": "s1", "script": "ok.py"}]}
        runtime2 = self.runtime({}, sandbox_available=False)
        runtime2.register(owner, script_def)
        result2 = self.run_foreground(runtime2, owner, "nosb_wf", "go")
        self.assertTrue(result2["reasons"], result2)
        self.assertIn("无 OS 沙箱", result2["reasons"][0])

    def test_describe_batch_shows_workflow_command_and_script_steps(self):
        definition = {"name": "cmd_only", "scripts": {"run.py": "print(1)\n"}, "steps": [
            {"kind": "command", "name": "s1", "command": "pytest -q"},
            {"kind": "command", "name": "s2", "script": "run.py"},
        ]}
        runtime = self.runtime({})
        runtime.register(("user", "s"), definition)
        token = batch_owner.set(("user", "s"))
        try:
            summary = describe_batch(
                self.delegation, [{"ref": "workflow:cmd_only", "input": "run checks"}],
                workflows=runtime,
            )
        finally:
            batch_owner.reset(token)
        self.assertIn("cmd:pytest -q", summary)
        self.assertIn("script:run.py", summary)

    def test_real_seatbelt_blocks_write_in_readonly_and_protected_git(self):
        if sys.platform != "darwin":
            self.skipTest("仅在 macOS Seatbelt 上验证内核写隔离")
        from aaa.sandbox import default_sandbox

        sb = default_sandbox()
        if not sb.probe().available:
            self.skipTest("当前环境 Seatbelt 不可用")
        (self.root / ".git").mkdir()
        git_target = self.root / ".git" / "pwned.txt"
        ro_target = self.root / "ro_blocked.txt"
        ro_def = {"name": "ro_write", "steps": [
            {"kind": "command", "name": "w", "command": f'echo x > "{ro_target}"'}]}
        runtime_ro = self.runtime({}, mode="read-only", sandbox=sb)
        owner = ("u", "s")
        runtime_ro.register(owner, ro_def)
        result_ro = self.run_foreground(runtime_ro, owner, "ro_write", "go")
        self.assertFalse(ro_target.exists())
        self.assertTrue(result_ro["reasons"], result_ro)
        git_def = {"name": "git_write", "steps": [
            {"kind": "command", "name": "w", "command": f'echo x > "{git_target}"'}]}
        runtime_rw = self.runtime({}, mode="workspace-write", sandbox=sb)
        runtime_rw.register(owner, git_def)
        result_git = self.run_foreground(runtime_rw, owner, "git_write", "go")
        self.assertFalse(git_target.exists())
        self.assertTrue(result_git["reasons"], result_git)

    # ── human_review 前台 HITL 与后台拒绝 ───────────────────────────────────
    def test_human_review_foreground_confirm_reject_and_background_rejection(self):
        definition = {
            "name": "hr_wf",
            "steps": [
                {"kind": "command", "name": "confirm", "command": "echo HR_RUN",
                 "human_review": {"requires_confirmation": True, "confirmation_message": "Run confirm?",
                                  "on_reject": "skip"}},
                {"kind": "command", "name": "after", "command": "echo AFTER"},
            ],
            "actors": {},
        }
        self.assertTrue(has_human_review(definition))
        runtime = self.runtime({})
        owner = ("u", "s")
        runtime.register(owner, definition)
        asks = []

        def approve(name, args, description=None):
            asks.append((name, description))
            return True

        events = []
        result = self.run_foreground(
            runtime, owner, "hr_wf", "go", ask_approval=approve,
            on_event=lambda event: events.append(getattr(event, "event", type(event).__name__)),
        )
        self.assertEqual(result["status"], "completed", result)
        self.assertIn("AFTER", result["content"])
        self.assertEqual(asks[0][0], "workflow:confirm")
        self.assertIn("StepStarted", events)
        self.assertIn("StepCompleted", events)
        # 拒绝确认按 on_reject=skip 跳过该步骤，继续后续步骤。
        result = self.run_foreground(
            runtime, owner, "hr_wf", "go", ask_approval=lambda *a, **k: False,
        )
        self.assertEqual(result["status"], "completed", result)
        self.assertNotIn("HR_RUN", result["content"])
        self.assertIn("AFTER", result["content"])
        # 后台/委派直接拒绝，包括嵌套在私有 workflow actor 里的 human_review。
        with self.assertRaises(ValueError) as caught:
            runtime.submit(owner, "hr_wf", "go")
        self.assertIn("human_review", str(caught.exception))
        nested = {
            "name": "nested_hr",
            "steps": [{"kind": "workflow", "name": "sub", "ref": "sub"}],
            "actors": {"sub": {"kind": "workflow", "steps": [
                {"kind": "command", "name": "c", "command": "echo",
                 "human_review": {"requires_confirmation": True}},
            ]}},
        }
        self.assertTrue(has_human_review(nested))
        runtime.register(("u", "s2"), nested)
        with self.assertRaises(ValueError):
            runtime.submit(("u", "s2"), "nested_hr", "go")

    def test_saved_run_records_and_workflow_usage_ledger_sync(self):
        model = FakeModel([ModelResponse(
            content="worker done",
            response_usage=MessageMetrics(input_tokens=300, output_tokens=20, cache_read_tokens=100, total_tokens=320),
        )])
        models = {"worker": lambda: model}
        definition = {"name": "usage_wf", "steps": [
            {"kind": "agent", "name": "a", "ref": "worker"}]}
        # 私有 actor 语法：agents 在 actors 中定义
        definition["actors"] = {"worker": {"kind": "agent", "instructions": "Work", "model": "worker"}}
        bg = self.new_background()
        runtime = self.runtime(models, background=bg)
        owner = ("u", "s")
        runtime.register(owner, definition)
        rows = self.run_background(runtime, owner, "usage_wf", "go")
        self.assertEqual(rows[0]["status"], "completed", rows)
        self.assertEqual([key for key in rows[0] if key.startswith("aaa_")], [])
        run = bg._database_for("workflow").get_run(rows[0]["run_id"])
        self.assertEqual(run.metadata["aaa_parent_session_id"], "s")
        self.assertEqual(run.metadata["aaa_model_channels"], {"worker": "offline"})
        self.assertTrue(_usage_events(run, run.metadata))
        self.assertEqual(run.events is None or isinstance(run.events, list), True)
        usage_db = self.root / "usage.db"
        ledger.sync(
            None, self.root / "no-main.db", usage_db,
            self.root / "delegations.db", workflow_db=self.root / "workflow-runs.db",
        )
        with contextlib.closing(sqlite3.connect(usage_db)) as conn:
            stored = conn.execute(
                "SELECT parent_session_id, input_tokens, output_tokens, cache_read_tokens FROM usage_events"
            ).fetchall()
        self.assertEqual(stored, [("s", 300, 20, 100)])

    def test_main_agent_save_workflow_hitl_and_tool_description(self):
        definition = {
            "name": "hitl_saved",
            "scripts": {"run.py": "print('BODY_PREVIEW_TOKEN')\n"},
            "steps": [{"kind": "command", "name": "run", "script": "run.py"}],
        }
        runtime = self.runtime({})
        emitter = Emitter(grant=True)
        main = self.main_agent([
            tool_call("register_workflow", {"definition": definition}),
            tool_call("save_workflow", {"definition": definition}),
        ], {}, runtime)
        self.run_main(main, runtime, emitter=emitter)
        self.assertEqual(emitter.asked, [("save_workflow", {"definition": definition})])
        name, description, allow_always = emitter.shown[0]
        self.assertEqual(name, "save_workflow")
        self.assertFalse(allow_always)
        self.assertIn("hitl_saved", description)
        self.assertIn("BODY_PREVIEW_TOKEN", description)
        self.assertTrue((self.workflows.path / "hitl_saved.json").is_file())
        # 未批准时不落盘。
        definition2 = {"name": "not_saved", "steps": [
            {"kind": "command", "name": "c", "command": "echo no"}]}
        denied = Emitter(grant=False)
        runtime2 = self.runtime({})
        main2 = self.main_agent([
            tool_call("register_workflow", {"definition": definition2}),
            tool_call("save_workflow", {"definition": definition2}),
        ], {}, runtime2)
        self.run_main(main2, runtime2, emitter=denied, session="denied")
        self.assertFalse((self.workflows.path / "not_saved.json").exists())

    def test_cli_workflow_list_show_run_and_runs(self):
        from aaa.cli.commands import workflow as workflow_cli
        from aaa.sandbox import default_sandbox

        definition = {"name": "cli_wf", "steps": [
            {"kind": "command", "name": "c", "command": "echo CLI_OK"}]}
        owner = ("u", "s1")
        runtime = self.runtime({})
        runtime.register(owner, definition)
        runs_path = self.root / "cli-runs.db"
        bg = BackgroundDelegation(
            self.settings, self.root / "delegations.db", workflow_path=runs_path,
        )
        self.addCleanup(bg.dispose)
        sandbox = _windows_passthrough_sandbox() if os.name == "nt" else default_sandbox()
        state = SimpleNamespace(
            workflows=self.workflows, delegation=self.delegation,
            settings=self.settings, catalog=SimpleNamespace(),
            scope=lambda: (), model_ref=ModelRef("offline", "unused"),
            secret_default_ref=lambda: ModelRef("offline", "unused"),
            mode="workspace-write", effective_sandbox_mode=lambda: "workspace-write",
            approval="never", sandbox=sandbox, plugin_skills=None,
            interactive=False, background_delegation=bg,
            delegation_owner=owner, session_id="s1",
        )
        out = io.StringIO()
        with mock.patch.object(workflow_cli, "WORKFLOW_RUNS_FILE", runs_path), \
                contextlib.redirect_stdout(out):
            workflow_cli._workflow_command(state, "list")
            self.assertIn("cli_wf", out.getvalue())
            out.truncate(0)
            out.seek(0)
            workflow_cli._workflow_command(state, "show cli_wf")
            self.assertIn("echo CLI_OK", out.getvalue())
            out.truncate(0)
            out.seek(0)
            workflow_cli._workflow_command(state, "run cli_wf hello")
            self.assertIn("CLI_OK", out.getvalue())
            self.assertIn("run_id", out.getvalue())
            runs = bg.workflow_results(owner, limit=5)
            self.assertEqual(len(runs), 1)
            run_id = runs[0].run_id
            out.truncate(0)
            out.seek(0)
            workflow_cli._workflow_command(state, "runs")
            self.assertIn("cli_wf", out.getvalue())
            out.truncate(0)
            out.seek(0)
            workflow_cli._workflow_command(state, f"runs {run_id[:8]}")
            self.assertIn("CLI_OK", out.getvalue())

    def test_legacy_public_workflow_bundle_is_rejected(self):
        old = {"entry": "old", "definitions": {"old": {"kind": "workflow", "steps": []}}}
        self.delegation.path.mkdir(parents=True, exist_ok=True)
        (self.delegation.path / "old.json").write_text(json.dumps(old), encoding="utf-8")
        definition = {"name": "uses_old", "steps": [
            {"kind": "workflow", "name": "x", "ref": "sub"}],
            "actors": {"sub": {"kind": "workflow", "steps": [
                {"kind": "agent", "name": "a", "ref": "public:old"}]}},
        }
        runtime = self.runtime({})
        with self.assertRaises(ValueError) as caught:
            runtime.validate_registration(definition)
        self.assertIn("旧 Workflow 委派包不再支持", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
