"""切片 03 主接缝测试：统一工具面、进程内文件写校验、沙箱化命令与双轴核心切换。"""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fixtures import FakeModel, text, tool_call

from aaa.boundary.policy import (
    APPROVAL_HITL,
    APPROVAL_NEVER,
    APPROVAL_ON_REQUEST,
    JUDGE_ALLOW,
    JUDGE_CONFIRM,
    JUDGE_DENY,
    MODE_FULL,
    MODE_READ,
    MODE_WRITE,
    SandboxPolicy,
    approved_overrides,
    grant_override,
    judge,
    override_key,
    sandbox_policy,
)
from aaa.cli.run import stream_run
from aaa.config.settings import Settings
from aaa.runtime.agent import tools_for_policy
from aaa.sandbox import (
    SandboxProbe,
    SandboxResult,
    SandboxUnavailableError,
)
from aaa.tools.assemble import tool_names


class _RecordingEmitter:
    def __init__(self, *, approve: bool = True) -> None:
        self.approve = approve
        self.prompts: list[tuple] = []
        self.events: list[tuple] = []

    def event(self, kind: str, **data) -> None:
        self.events.append((kind, data))

    def ask_approval(self, name: str, args, description=None, allow_always=True, mandatory=False):
        self.prompts.append((name, args, description, allow_always, mandatory))
        return self.approve

    def close(self) -> None:
        pass


class _StubSandbox:
    """测试接缝用可编程 Sandbox 替身，模拟可用/不可用/拒绝三种外部结果。"""

    def __init__(self, *, available: bool = True, deny: bool = False) -> None:
        self.available = available
        self.deny = deny
        self.calls: list[tuple] = []

    def probe(self) -> SandboxProbe:
        if self.available:
            return SandboxProbe(available=True, backend="stub")
        return SandboxProbe(available=False, backend=None, reason="测试环境沙箱不可用", hint="安装测试沙箱")

    def wrap_argv(self, argv, *, cwd: Path, policy: SandboxPolicy):
        if policy.mode == MODE_FULL:
            return list(argv)
        if not self.available:
            raise SandboxUnavailableError("测试环境沙箱不可用")
        return list(argv)

    def run(self, argv, *, cwd: Path, policy: SandboxPolicy, env=None, stdin=None, timeout=None) -> SandboxResult:
        self.calls.append((list(argv), cwd, policy.mode))
        if policy.mode != MODE_FULL and not self.available:
            return SandboxResult(status="unavailable", reason="测试环境沙箱不可用")
        if self.deny and policy.mode != MODE_FULL:
            return SandboxResult(
                status="denied",
                exit_code=1,
                stderr=b"Operation not permitted\n",
                reason="沙箱拒绝写入：Operation not permitted",
            )
        return SandboxResult(status="ok", exit_code=0, stdout=b"stub-ran\n", stderr=b"")


class UnifiedToolSurfaceAndPolicyTest(unittest.TestCase):
    def test_old_capability_pruning_apis_are_retired(self):
        import aaa.boundary.policy as policy_mod

        for retired in ("resolve_policy", "ModePolicy", "Isolation", "capabilities", "confirm_tools", "PolicySource"):
            self.assertFalse(hasattr(policy_mod, retired), f"{retired} 应已彻底退役")

    def test_all_three_modes_expose_identical_builtin_tool_surface(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
            ws = Path(tmp).resolve()
            settings = Settings()
            sb = _StubSandbox()
            names_read = set(tool_names(tools_for_policy(sandbox_policy(MODE_READ, ws), settings, cwd=ws, sandbox=sb)))
            names_write = set(tool_names(tools_for_policy(sandbox_policy(MODE_WRITE, ws), settings, cwd=ws, sandbox=sb)))
            names_full = set(tool_names(tools_for_policy(sandbox_policy(MODE_FULL, ws), settings, cwd=ws, sandbox=sb)))

            self.assertEqual(names_read, names_write)
            self.assertEqual(names_write, names_full)
            for expected in (
                "read_file", "list_files", "grep", "find",
                "write_file", "edit_file", "move_file", "delete_file",
                "run_shell_command", "job_output", "job_kill",
                "todo_add", "todo_list", "todo_start", "todo_done",
            ):
                self.assertIn(expected, names_read)

    def test_file_tools_allow_reading_env_and_enforce_in_process_write_policy(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
            base = Path(tmp).resolve()
            ws = base / "repo"
            outside = base / "outside"
            ws.mkdir()
            outside.mkdir()
            (ws / ".env").write_text("SECRET=hello\n", encoding="utf-8")
            (ws / ".git").mkdir()
            (ws / ".git" / "config").write_text("orig\n", encoding="utf-8")
            (outside / "secret.yaml").write_text("key: 1\n", encoding="utf-8")

            settings = Settings()
            sb = _StubSandbox()

            # read-only：可读 .env 与区外文件，但写工作区直接被进程内策略拦下
            ro_tools = {
                fn.name: fn
                for t in tools_for_policy(sandbox_policy(MODE_READ, ws), settings, cwd=ws, sandbox=sb)
                for fn in getattr(t, "functions", {}).values()
            }
            self.assertIn("SECRET=hello", ro_tools["read_file"].entrypoint(path=".env"))
            self.assertIn("key: 1", ro_tools["read_file"].entrypoint(path=str(outside / "secret.yaml")))
            err = ro_tools["write_file"].entrypoint(path="a.txt", content="nope")
            self.assertTrue(err.startswith("Error:"))
            self.assertFalse((ws / "a.txt").exists())

            # workspace-write：可写工作区和 .env，拒绝写区外和 .git（除非有一次性批准 grant）
            ww_tools = {
                fn.name: fn
                for t in tools_for_policy(sandbox_policy(MODE_WRITE, ws), settings, cwd=ws, sandbox=sb)
                for fn in getattr(t, "functions", {}).values()
            }
            ok = ww_tools["write_file"].entrypoint(path="ok.txt", content="yes")
            self.assertFalse(ok.startswith("Error:"), ok)
            self.assertEqual((ws / "ok.txt").read_text(encoding="utf-8"), "yes")

            err_out = ww_tools["write_file"].entrypoint(path=str(outside / "secret.yaml"), content="hack")
            self.assertTrue(err_out.startswith("Error:"))
            self.assertEqual((outside / "secret.yaml").read_text(encoding="utf-8"), "key: 1\n")

            err_git = ww_tools["write_file"].entrypoint(path=".git/config", content="hack")
            self.assertTrue(err_git.startswith("Error:"))
            self.assertEqual((ws / ".git" / "config").read_text(encoding="utf-8"), "orig\n")

            # 有一次性批准 grant 时放行一次，第二次无 grant 仍拒绝
            token = approved_overrides.set({})
            try:
                args = {"path": str(outside / "secret.yaml"), "content": "updated\n"}
                grant_override(override_key("write_file", args, ws))
                ok_override = ww_tools["write_file"].entrypoint(**args)
                self.assertFalse(ok_override.startswith("Error:"), ok_override)
                self.assertEqual((outside / "secret.yaml").read_text(encoding="utf-8"), "updated\n")

                err_again = ww_tools["write_file"].entrypoint(**args)
                self.assertTrue(err_again.startswith("Error:"))
            finally:
                approved_overrides.reset(token)

    def test_judge_orthogonal_matrix_and_danger_full_access_dangerous_command(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
            base = Path(tmp).resolve()
            ws = base / "repo"
            outside = base / "outside"
            ws.mkdir()
            outside.mkdir()

            # 边界内普通写：on-request/never 放行，hitl 询问
            self.assertEqual(judge("write_file", {"path": "a.txt"}, ws, MODE_WRITE, approval=APPROVAL_ON_REQUEST)[0], JUDGE_ALLOW)
            self.assertEqual(judge("write_file", {"path": "a.txt"}, ws, MODE_WRITE, approval=APPROVAL_NEVER)[0], JUDGE_ALLOW)
            self.assertEqual(judge("write_file", {"path": "a.txt"}, ws, MODE_WRITE, approval=APPROVAL_HITL)[0], JUDGE_CONFIRM)

            # 越界写：on-request/hitl 询问，never 直接拒绝（静默绝不扩权）
            self.assertEqual(judge("write_file", {"path": str(outside / "x")}, ws, MODE_WRITE, approval=APPROVAL_ON_REQUEST)[0], JUDGE_CONFIRM)
            self.assertEqual(judge("write_file", {"path": str(outside / "x")}, ws, MODE_WRITE, approval=APPROVAL_NEVER)[0], JUDGE_DENY)
            self.assertEqual(judge("write_file", {"path": "a.txt"}, ws, MODE_READ, approval=APPROVAL_NEVER)[0], JUDGE_DENY)

            # 危险命令在全模式（含 danger-full-access）统一按交互偏好轴处理
            rm_args = {"args": ["rm", "-rf", "src"]}
            self.assertEqual(judge("run_shell_command", rm_args, ws, MODE_FULL, approval=APPROVAL_ON_REQUEST)[0], JUDGE_CONFIRM)
            self.assertEqual(judge("run_shell_command", rm_args, ws, MODE_FULL, approval=APPROVAL_HITL)[0], JUDGE_CONFIRM)
            self.assertEqual(judge("run_shell_command", rm_args, ws, MODE_FULL, approval=APPROVAL_NEVER)[0], JUDGE_DENY)

    def test_agent_loop_runs_shell_through_sandbox_and_respects_approval_axis(self):
        from agno.agent import Agent
        from agno.db.sqlite import SqliteDb

        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
            base = Path(tmp).resolve()
            ws = base / "repo"
            outside = base / "outside"
            ws.mkdir()
            outside.mkdir()
            settings = Settings()
            sb = _StubSandbox()
            policy = sandbox_policy(MODE_WRITE, ws)
            tools = tools_for_policy(policy, settings, cwd=ws, sandbox=sb)
            db = SqliteDb(db_file=str(base / "sessions.db"))
            try:
                # on-request 下普通命令零弹窗直接经 sandbox 执行
                model = FakeModel([
                    tool_call("run_shell_command", {"args": ["echo", "hi"]}),
                    text("done"),
                ])
                agent = Agent(model=model, tools=tools, db=db, telemetry=False)
                emitter = _RecordingEmitter(approve=True)
                summary = stream_run(
                    agent, "run echo", "sess-1", emitter=emitter,
                    judge_base=ws, judge_mode=MODE_WRITE,
                    approval=APPROVAL_ON_REQUEST, sandbox_available=True,
                    sandbox_policy_obj=policy,
                )
                self.assertEqual(summary["content"], "done")
                self.assertEqual(emitter.prompts, [])
                self.assertEqual(len(sb.calls), 1)

                # never 档下越界写不弹窗、直接拒并把理由回填模型，回合继续
                model2 = FakeModel([
                    tool_call("write_file", {"path": str(outside / "x.txt"), "content": "bad"}),
                    text("handled-denial"),
                ])
                agent2 = Agent(model=model2, tools=tools, db=db, telemetry=False)
                emitter2 = _RecordingEmitter(approve=True)
                summary2 = stream_run(
                    agent2, "write outside", "sess-2", emitter=emitter2,
                    judge_base=ws, judge_mode=MODE_WRITE,
                    approval=APPROVAL_NEVER, sandbox_available=True,
                    sandbox_policy_obj=policy,
                )
                self.assertEqual(summary2["content"], "handled-denial")
                self.assertEqual(emitter2.prompts, [])
                self.assertFalse((outside / "x.txt").exists())
            finally:
                db.db_engine.dispose()


class ApprovalCliAndDegradedModeTest(unittest.TestCase):
    def test_config_and_cli_args_support_approval_axis(self):
        from aaa.cli.args import parse_args

        s = Settings()
        self.assertEqual(s.get("boundary.default_approval"), APPROVAL_ON_REQUEST)
        s.set("boundary.default_approval", APPROVAL_HITL)
        self.assertEqual(s.get("boundary.default_approval"), APPROVAL_HITL)
        with self.assertRaises(ValueError):
            s.set("boundary.default_approval", "invalid-approval")

        opts = parse_args(MODE_WRITE, ["--approval", APPROVAL_NEVER, "-p", "hi"])
        self.assertEqual(opts.approval, APPROVAL_NEVER)
        self.assertEqual(opts.permission, MODE_WRITE)

    def test_approval_slash_command_switches_and_rejects_unknown(self):
        import contextlib
        import io
        from types import SimpleNamespace

        from aaa.cli.commands import handle_command

        state = SimpleNamespace(
            mode=MODE_WRITE,
            approval=APPROVAL_ON_REQUEST,
            set_approval=lambda val: setattr(state, "approval", val),
            set_mode=lambda val: setattr(state, "mode", val),
            report_lines=None,
        )
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertTrue(handle_command(state, "/permissions hitl"))
        self.assertEqual(state.approval, APPROVAL_HITL)
        self.assertIn("hitl", buf.getvalue())

        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            self.assertTrue(handle_command(state, "/permissions nope"))
        self.assertEqual(state.approval, APPROVAL_HITL)
        self.assertIn("未知权限参数", buf2.getvalue())

    def test_degraded_mode_requires_per_command_confirmation_and_keeps_files_guarded(self):
        from agno.agent import Agent
        from agno.db.sqlite import SqliteDb

        from aaa.cli.run import PlainEmitter

        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
            base = Path(tmp).resolve()
            ws = base / "repo"
            outside = base / "outside"
            ws.mkdir()
            outside.mkdir()
            settings = Settings()
            unavailable_sb = _StubSandbox(available=False)
            policy = sandbox_policy(MODE_WRITE, ws)
            tools = tools_for_policy(policy, settings, cwd=ws, sandbox=unavailable_sb)
            db = SqliteDb(db_file=str(base / "degraded.db"))
            try:
                # 1) 交互态 on-request + 无沙箱降级：文件工具仍直接工作区内可写、区外被拦；
                #    命令必经逐条确认，描述中醒目标注「无沙箱降级」，批准后执行
                model = FakeModel([
                    tool_call("write_file", {"path": "inside.txt", "content": "ok"}),
                    tool_call("run_shell_command", {"args": ["/bin/echo", "degraded-ok"]}),
                    text("done-interactive"),
                ])
                agent = Agent(model=model, tools=tools, db=db, telemetry=False)
                emitter = _RecordingEmitter(approve=True)
                summary = stream_run(
                    agent, "work", "deg-1", emitter=emitter,
                    judge_base=ws, judge_mode=MODE_WRITE,
                    approval=APPROVAL_ON_REQUEST, sandbox_available=False,
                    sandbox_policy_obj=policy,
                )
                self.assertEqual(summary["content"], "done-interactive")
                self.assertEqual((ws / "inside.txt").read_text(encoding="utf-8"), "ok")
                self.assertEqual([p[0] for p in emitter.prompts], ["run_shell_command"])
                self.assertIn("无沙箱降级", emitter.prompts[0][2])

                # 2) 非交互态（PlainEmitter + never）+ 无沙箱降级：命令被拒绝、理由回填模型，本轮继续
                model2 = FakeModel([
                    tool_call("run_shell_command", {"args": ["/bin/echo", "must-not-run"]}),
                    text("never-reached"),
                ])
                agent2 = Agent(model=model2, tools=tools, db=db, telemetry=False)
                summary2 = stream_run(
                    agent2, "work", "deg-2", emitter=PlainEmitter(),
                    judge_base=ws, judge_mode=MODE_WRITE,
                    approval=APPROVAL_NEVER, sandbox_available=False,
                    sandbox_policy_obj=policy,
                )
                self.assertEqual(summary2["content"], "never-reached")
                self.assertFalse(summary2.get("aborted"))
                self.assertFalse(summary2.get("cancelled"))
            finally:
                db.db_engine.dispose()


class CommandEscalationFlowTest(unittest.TestCase):
    def test_two_step_denied_then_escalate_approve_reject_and_never(self):
        from agno.agent import Agent
        from agno.db.sqlite import SqliteDb

        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
            base = Path(tmp).resolve()
            ws = base / "repo"
            ws.mkdir()
            (ws / ".git").mkdir()
            (ws / ".git" / "mark").write_text("orig\n", encoding="utf-8")
            settings = Settings()
            policy = sandbox_policy(MODE_WRITE, ws)
            sb = _StubSandbox(available=True, deny=True)
            tools = tools_for_policy(policy, settings, cwd=ws, sandbox=sb)
            db = SqliteDb(db_file=str(base / "esc.db"))
            write_git_cmd = [
                sys.executable, "-c",
                f"from pathlib import Path; Path({str(ws / '.git' / 'mark')!r}).write_text('updated\\n', encoding='utf-8')",
            ]

            try:
                # 1) 两步流：首次在沙箱内被拒并收到 escalate 指引 → 二次带 escalate + 理由 → 批准后仅本次沙箱外执行
                model = FakeModel([
                    tool_call("run_shell_command", {"args": write_git_cmd}),
                    tool_call("run_shell_command", {
                        "args": write_git_cmd,
                        "escalate": True,
                        "justification": "更新 .git/mark 完成提交",
                    }),
                    text("escalated-ok"),
                ])
                agent = Agent(model=model, tools=tools, db=db, telemetry=False)
                emitter = _RecordingEmitter(approve=True)
                summary = stream_run(
                    agent, "update git", "esc-1", emitter=emitter,
                    judge_base=ws, judge_mode=MODE_WRITE,
                    approval=APPROVAL_ON_REQUEST, sandbox_available=True,
                    sandbox_policy_obj=policy,
                )
                self.assertEqual(summary["content"], "escalated-ok")
                # 仅在第二次带 escalate 时询问了一次，且展示了提权理由
                self.assertEqual(len(emitter.prompts), 1)
                self.assertIn("提权", emitter.prompts[0][2])
                self.assertIn("更新 .git/mark 完成提交", emitter.prompts[0][2])
                # 首次被拒的文本回填给模型，含 escalate 提示
                first_tool_msgs = [
                    str(m.content) for m in model.invocations[1]["messages"]
                    if getattr(m, "role", None) == "tool"
                ]
                self.assertTrue(any("escalate=true" in msg for msg in first_tool_msgs), first_tool_msgs)
                # 第二次批准后真正在沙箱外执行并落盘
                self.assertEqual((ws / ".git" / "mark").read_text(encoding="utf-8").strip(), "updated")

                # 2) never 档下模型发起 escalate=True：不弹窗、直接拒绝并回填模型，不写盘、回合继续
                (ws / ".git" / "mark").write_text("orig2\n", encoding="utf-8")
                model_never = FakeModel([
                    tool_call("run_shell_command", {
                        "args": write_git_cmd,
                        "escalate": True,
                        "justification": "尝试提权",
                    }),
                    text("never-continued"),
                ])
                agent_never = Agent(model=model_never, tools=tools, db=db, telemetry=False)
                emitter_never = _RecordingEmitter(approve=True)
                summary_never = stream_run(
                    agent_never, "try escalate", "esc-2", emitter=emitter_never,
                    judge_base=ws, judge_mode=MODE_WRITE,
                    approval=APPROVAL_NEVER, sandbox_available=True,
                    sandbox_policy_obj=policy,
                )
                self.assertEqual(summary_never["content"], "never-continued")
                self.assertEqual(emitter_never.prompts, [])
                self.assertEqual((ws / ".git" / "mark").read_text(encoding="utf-8"), "orig2\n")

                # 3) 交互拒绝提权：只废这次调用，理由回填模型，本轮继续且不写盘
                model_rej = FakeModel([
                    tool_call("run_shell_command", {
                        "args": write_git_cmd,
                        "escalate": True,
                        "justification": "再次尝试",
                    }),
                    text("should-not-reach"),
                ])
                agent_rej = Agent(model=model_rej, tools=tools, db=db, telemetry=False)
                emitter_rej = _RecordingEmitter(approve=False)
                summary_rej = stream_run(
                    agent_rej, "reject escalate", "esc-3", emitter=emitter_rej,
                    judge_base=ws, judge_mode=MODE_WRITE,
                    approval=APPROVAL_ON_REQUEST, sandbox_available=True,
                    sandbox_policy_obj=policy,
                )
                self.assertFalse(summary_rej.get("aborted"))
                self.assertEqual(summary_rej["content"], "should-not-reach")
                self.assertEqual((ws / ".git" / "mark").read_text(encoding="utf-8"), "orig2\n")

                # 4) 纵深防御：绕过 HITL 直接调工具传 escalate=True，无单次令牌必拒
                shell_fn = {
                    fn.name: fn for t in tools for fn in getattr(t, "functions", {}).values()
                }["run_shell_command"]
                direct_err = shell_fn.entrypoint(args=write_git_cmd, escalate=True, justification="sneak")
                self.assertIn("提权执行未经批准", direct_err)
                self.assertEqual((ws / ".git" / "mark").read_text(encoding="utf-8"), "orig2\n")
            finally:
                db.db_engine.dispose()


class ExternalToolsAndSkillScriptsTest(unittest.TestCase):
    def test_native_skill_scripts_disabled_in_all_three_modes(self):
        from agno.skills import LocalSkills

        from aaa.plugins import PackSkills
        from aaa.runtime.agent import skills_for_mode

        with tempfile.TemporaryDirectory() as tmp:
            skill_dir = Path(tmp) / "demo"
            (skill_dir / "scripts").mkdir(parents=True)
            (skill_dir / "SKILL.md").write_text(
                "---\nname: demo\ndescription: demo skill\n---\nbody\n", encoding="utf-8",
            )
            (skill_dir / "scripts" / "run.sh").write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
            bundle = PackSkills([LocalSkills(tmp)], member_pack={}, packs=[], allow_scripts=True)
            for mode in (MODE_READ, MODE_WRITE, MODE_FULL):
                gated = skills_for_mode(bundle, mode)
                tool_names_set = {fn.name for fn in gated.get_tools()}
                self.assertNotIn("get_skill_script", tool_names_set, f"{mode} 不应暴露原生技能脚本工具")
                self.assertIn("get_skill_instructions", tool_names_set)

    def test_mcp_and_extension_readonly_governance_in_read_only_and_workspace_write(self):
        from agno.agent import Agent
        from agno.db.sqlite import SqliteDb
        from agno.tools.function import Function

        from aaa.boundary.policy import set_tool_meta
        from aaa.runtime.agent import _extension_tools

        calls: list[str] = []

        def mcp_read_fn() -> str:
            calls.append("read")
            return "ro-ok"

        def mcp_write_fn() -> str:
            calls.append("write")
            return "rw-ok"

        fn_ro = Function.from_callable(mcp_read_fn)
        fn_ro.name = "mcp_peek"
        set_tool_meta(fn_ro, read_only=True)

        fn_rw = Function.from_callable(mcp_write_fn)
        fn_rw.name = "mcp_mutate"
        set_tool_meta(fn_rw, read_only=False)

        # _extension_tools 在 read-only 下也必须对 mcp_ 工具保持暂停以便 judge 拦截未声明只读的 MCP
        ro_wired = _extension_tools([fn_ro, fn_rw], MODE_READ)
        self.assertTrue(all(f.requires_confirmation for f in ro_wired))

        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
            ws = Path(tmp).resolve()
            db = SqliteDb(db_file=str(ws / "mcp.db"))
            try:
                # read-only + on-request：只读 MCP 自动放行，未声明只读 MCP 弹窗确认
                model = FakeModel([
                    tool_call("mcp_peek", {}),
                    tool_call("mcp_mutate", {}),
                    text("done"),
                ])
                agent = Agent(model=model, tools=ro_wired, db=db, telemetry=False)
                emitter = _RecordingEmitter(approve=False)
                summary = stream_run(
                    agent, "call mcp", "mcp-1", emitter=emitter,
                    judge_base=ws, judge_mode=MODE_READ,
                    approval=APPROVAL_ON_REQUEST, sandbox_available=True,
                )
                self.assertEqual(calls, ["read"])
                self.assertEqual([p[0] for p in emitter.prompts], ["mcp_mutate"])
                self.assertFalse(summary.get("aborted"))
                self.assertEqual(summary["content"], "done")

                # read-only + never：只读 MCP 放行，未声明只读 MCP 不弹窗直接拒绝并继续回合
                calls.clear()
                model2 = FakeModel([
                    tool_call("mcp_peek", {}),
                    tool_call("mcp_mutate", {}),
                    text("continued"),
                ])
                agent2 = Agent(model=model2, tools=ro_wired, db=db, telemetry=False)
                emitter2 = _RecordingEmitter(approve=True)
                summary2 = stream_run(
                    agent2, "call mcp never", "mcp-2", emitter=emitter2,
                    judge_base=ws, judge_mode=MODE_READ,
                    approval=APPROVAL_NEVER, sandbox_available=True,
                )
                self.assertEqual(calls, ["read"])
                self.assertEqual(emitter2.prompts, [])
                self.assertEqual(summary2["content"], "continued")
            finally:
                db.db_engine.dispose()


class DelegationInheritanceAndPlanDecouplingTest(unittest.TestCase):
    def test_delegation_supports_unidirectional_narrowing_and_rejects_widening(self):
        import asyncio
        import json
        from types import SimpleNamespace

        from agno.agent import Agent
        from agno.db.sqlite import SqliteDb
        from agno.tools.function import Function

        from aaa.boundary.policy import set_tool_meta
        from aaa.model.catalog import ModelRef, Resolved
        from aaa.runtime import delegation as delegation_mod
        from aaa.runtime.delegation import make_delegation_tools
        from aaa.runtime.delegation_background import BackgroundDelegation
        from aaa.runtime.delegation_registry import DelegationRegistry

        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
            ws = Path(tmp).resolve() / "repo"
            ws.mkdir()
            db = SqliteDb(db_file=str(Path(tmp) / "del.db"))
            bg = BackgroundDelegation(Settings({"delegation.wait_min_ms": 10}), Path(tmp) / "bg.db")
            reg = DelegationRegistry(Path(tmp) / "saved")
            sb = _StubSandbox(available=True)
            settings = Settings({"delegation.summary_max_chars": 2000, "delegation.wait_min_ms": 10})
            parent_policy = sandbox_policy(MODE_WRITE, ws)
            ref = ModelRef("offline", "worker")

            mcp_ro_calls: list[str] = []
            mcp_rw_calls: list[str] = []

            def mcp_ro() -> str:
                mcp_ro_calls.append("ok")
                return "ro"

            def mcp_rw() -> str:
                mcp_rw_calls.append("bad")
                return "rw"

            fn_ro = Function.from_callable(mcp_ro)
            fn_ro.name = "mcp_ro_check"
            fn_ro.requires_confirmation = True
            set_tool_meta(fn_ro, read_only=True)

            fn_rw = Function.from_callable(mcp_rw)
            fn_rw.name = "mcp_rw_mutate"
            fn_rw.requires_confirmation = True
            set_tool_meta(fn_rw, read_only=False)

            def build_child_tools(changed=None, vision=None, child_policy=None):
                return [
                    *tools_for_policy(child_policy or parent_policy, settings, cwd=ws, sandbox=sb, changed=changed, vision=vision),
                    fn_ro, fn_rw,
                ]

            child_model = FakeModel([
                tool_call("write_file", {"path": "blocked.txt", "content": "x"}),
                tool_call("run_shell_command", {"args": ["echo", "esc"], "escalate": True, "justification": "try"}),
                tool_call("mcp_ro_check", {}),
                tool_call("mcp_rw_mutate", {}),
                text("reviewer done"),
            ])
            catalog = SimpleNamespace(
                build=lambda *_: child_model,
                resolve=lambda *_: Resolved(ref),
            )
            widen_spec = {
                "entry": "bad_widen",
                "definitions": {
                    "bad_widen": {
                        "kind": "agent",
                        "instructions": "try widen",
                        "sandbox_mode": MODE_FULL,
                        "tools": ["write_file"],
                    }
                },
            }
            narrow_spec = {
                "entry": "reviewer",
                "definitions": {
                    "reviewer": {
                        "kind": "agent",
                        "instructions": "review only",
                        "sandbox_mode": MODE_READ,
                        "tools": ["write_file", "run_shell_command", "mcp_ro_check", "mcp_rw_mutate"],
                    }
                },
            }

            try:
                tools = make_delegation_tools(
                    reg, catalog, [ref], ref, build_child_tools, settings,
                    mode=MODE_WRITE, base=ws, background_runner=bg,
                    parent_policy=parent_policy, sandbox_available=True,
                )
                parent_model = FakeModel([
                    tool_call("register_delegation", {"definition": widen_spec}),
                    tool_call("register_delegation", {"definition": narrow_spec}),
                    tool_call("delegate_task", {"tasks": [{"ref": "reviewer", "input": "Review repo safely"}]}),
                    text("parent done"),
                ])
                parent_agent = Agent(model=parent_model, db=db, tools=tools, telemetry=False)
                emitter = _RecordingEmitter(approve=True)

                async def run_all():
                    bg.attach(asyncio.get_running_loop(), None)
                    try:
                        summary = await asyncio.to_thread(
                            stream_run, parent_agent, "go", "del-s1", emitter=emitter,
                            user_id="u", judge_base=ws, judge_mode=MODE_WRITE,
                            approval=APPROVAL_ON_REQUEST, sandbox_available=True,
                            sandbox_policy_obj=parent_policy,
                        )
                        await bg.drain()
                        return summary, bg.take(("u", "del-s1"))
                    finally:
                        await bg.close()

                with mock.patch.object(delegation_mod, "LOGS_ROOT", Path(tmp) / "logs"):
                    summary, delivered = asyncio.run(run_all())

                self.assertEqual(summary["content"], "parent done")
                # 有沙箱 + on-request 下 delegate_task 直接派发、不弹批确认
                self.assertEqual(emitter.prompts, [])
                # 尝试放宽到 danger-full-access 在注册阶段即被拒绝
                parent_tool_msgs = [
                    json.loads(str(m.content))
                    for m in parent_model.invocations[-1]["messages"]
                    if getattr(m, "role", None) == "tool"
                ]
                self.assertIn("不得宽于父策略", parent_tool_msgs[0].get("error", ""))
                # 收窄到 read-only 的子代理：写文件、提权、非只读 MCP 全部被拒，只读 MCP 放行
                self.assertFalse((ws / "blocked.txt").exists())
                self.assertEqual(mcp_ro_calls, ["ok"])
                self.assertEqual(mcp_rw_calls, [])
                refusals = delivered[0]["refusals"]
                self.assertTrue(any("read-only" in r for r in refusals), refusals)
                self.assertTrue(any("提权" in r for r in refusals), refusals)
                self.assertTrue(any("未声明只读" in r for r in refusals), refusals)
            finally:
                bg.dispose()
                db.db_engine.dispose()

    def test_delegate_batch_confirm_follows_approval_and_degraded_state_and_plan_decoupled(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
            ws = Path(tmp).resolve()
            # 沙箱可用：on-request / never 免弹窗，hitl 需批确认
            self.assertEqual(judge("delegate_task", {}, ws, MODE_WRITE, approval=APPROVAL_ON_REQUEST, sandbox_available=True)[0], JUDGE_ALLOW)
            self.assertEqual(judge("delegate_task", {}, ws, MODE_WRITE, approval=APPROVAL_NEVER, sandbox_available=True)[0], JUDGE_ALLOW)
            self.assertEqual(judge("delegate_task", {}, ws, MODE_WRITE, approval=APPROVAL_HITL, sandbox_available=True)[0], JUDGE_CONFIRM)
            # 无沙箱降级：受限模式下 on-request / hitl 保留批确认；never 允许派发（子代理侧自身按 never 拒跑命令）
            self.assertEqual(judge("delegate_task", {}, ws, MODE_WRITE, approval=APPROVAL_ON_REQUEST, sandbox_available=False)[0], JUDGE_CONFIRM)
            self.assertEqual(judge("delegate_task", {}, ws, MODE_WRITE, approval=APPROVAL_HITL, sandbox_available=False)[0], JUDGE_CONFIRM)
            self.assertEqual(judge("delegate_task", {}, ws, MODE_WRITE, approval=APPROVAL_NEVER, sandbox_available=False)[0], JUDGE_ALLOW)
            # Plan 协作模式不改变工具面也不被 sandbox 模块感知
            import aaa.sandbox as sandbox_mod

            self.assertFalse(hasattr(sandbox_mod, "plan_mode"))
            settings = Settings()
            sb = _StubSandbox()
            self.assertEqual(
                set(tool_names(tools_for_policy(sandbox_policy(MODE_WRITE, ws), settings, cwd=ws, sandbox=sb))),
                set(tool_names(tools_for_policy(sandbox_policy(MODE_READ, ws), settings, cwd=ws, sandbox=sb))),
            )

    def test_team_sandbox_mode_propagates_and_rejects_member_widening(self):
        import json
        from types import SimpleNamespace

        from agno.agent import Agent
        from agno.db.sqlite import SqliteDb

        from aaa.model.catalog import ModelRef, Resolved
        from aaa.runtime.delegation import make_delegation_tools
        from aaa.runtime.delegation_registry import DelegationRegistry

        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
            ws = Path(tmp).resolve() / "repo"
            ws.mkdir()
            db = SqliteDb(db_file=str(Path(tmp) / "team.db"))
            reg = DelegationRegistry(Path(tmp) / "saved")
            sb = _StubSandbox(available=True)
            settings = Settings()
            parent_policy = sandbox_policy(MODE_WRITE, ws)
            ref = ModelRef("offline", "worker")
            catalog = SimpleNamespace(
                build=lambda *_: FakeModel([text("ok")]),
                resolve=lambda *_: Resolved(ref),
            )
            try:
                tools = make_delegation_tools(
                    reg, catalog, [ref], ref,
                    lambda changed=None, vision=None, child_policy=None: tools_for_policy(
                        child_policy or parent_policy, settings, cwd=ws, sandbox=sb, changed=changed, vision=vision
                    ),
                    settings, mode=MODE_WRITE, base=ws, parent_policy=parent_policy,
                )
                # read-only Team 下成员显式要求 workspace-write 必须被注册拒绝
                bad_team = {
                    "entry": "ro_team",
                    "definitions": {
                        "ro_team": {
                            "kind": "team",
                            "mode": "coordinate",
                            "instructions": "coord",
                            "sandbox_mode": MODE_READ,
                            "members": ["writer"],
                        },
                        "writer": {
                            "kind": "agent",
                            "instructions": "write",
                            "sandbox_mode": MODE_WRITE,
                            "tools": ["write_file"],
                        },
                    },
                }
                parent = Agent(
                    model=FakeModel([tool_call("register_delegation", {"definition": bad_team}), text("done")]),
                    db=db, tools=tools, telemetry=False,
                )
                parent.run("register bad team", session_id="s-team", user_id="u1")
                msg = [str(m.content) for m in parent.model.invocations[-1]["messages"] if m.role == "tool"]
                self.assertIn("不得宽于父策略", json.loads(msg[-1]).get("error", ""))
            finally:
                db.db_engine.dispose()

    def test_always_ask_and_approval_cache_cannot_bypass_security_boundaries(self):
        from types import SimpleNamespace

        from aaa.boundary.policy import signature
        from aaa.cli.run import approve_requirements

        class _Req:
            def __init__(self, name: str, args: dict):
                self.needs_confirmation = True
                self.tool_execution = SimpleNamespace(tool_name=name, tool_args=args)
                self.confirmed = None
                self.rejected = None

            def confirm(self):
                self.confirmed = True

            def reject(self, note: str = ""):
                self.rejected = note

        class _Emitter:
            def __init__(self, allow: bool = True):
                self.allow = allow
                self.asks: list[tuple[str, bool]] = []
                self.denials: list[tuple[str, str]] = []

            def ask_approval(self, name, args, **kwargs):
                self.asks.append((name, bool(kwargs.get("allow_always", True))))
                return self.allow

            def emit(self, event):
                if event.get("type") == "tool_denied":
                    self.denials.append((event["tool"], event["reason"]))

        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
            ws = Path(tmp).resolve()
            # 即使 approved/tool_allows 里预先写入 create_skill，也绝不能绕过必问且不给 allow_always
            key = signature("create_skill", {"name": "s"})
            em = _Emitter(allow=True)
            req = _Req("create_skill", {"name": "s"})
            approve_requirements(
                [req], approved={key}, emitter=em, judge_base=ws, judge_mode=MODE_FULL,
                tool_allows={"create_skill"}, approval=APPROVAL_ON_REQUEST,
            )
            self.assertEqual(em.asks, [("create_skill", False)])
            self.assertTrue(req.confirmed)

            # never 档下即使缓存存在也直接拒绝
            em_never = _Emitter(allow=True)
            req_never = _Req("create_skill", {"name": "s"})
            approve_requirements(
                [req_never], approved={key}, emitter=em_never, judge_base=ws, judge_mode=MODE_FULL,
                tool_allows={"create_skill"}, approval=APPROVAL_NEVER,
            )
            self.assertEqual(em_never.asks, [])
            self.assertIsNotNone(req_never.rejected)

            # 提示词准确反映 approval 与 sandbox_status
            from aaa.runtime.prompt import instructions_for

            txt = instructions_for(MODE_WRITE, ("read_file",), approval=APPROVAL_HITL, sandbox_available=False)
            self.assertIn("<approval_policy>hitl</approval_policy>", txt)
            self.assertIn("<sandbox_status>degraded</sandbox_status>", txt)


if __name__ == "__main__":
    unittest.main()
