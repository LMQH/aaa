"""P0-4.2 审批卡片白话化与防误触反馈、P0-4.4 无系统隔离本会话放行的行为回归测试。"""

from __future__ import annotations

import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fixtures import FakeModel, text, tool_call

from aaa.boundary.policy import (
    APPROVAL_HITL,
    APPROVAL_NEVER,
    APPROVAL_ON_REQUEST,
    MODE_FULL,
    MODE_READ,
    MODE_WRITE,
    OverrideScope,
    active_override_scope,
    approved_overrides,
    degraded_overrides,
    grant_degraded_override,
    override_key,
    sandbox_policy,
)
from aaa.cli.app import ApprovalSelection
from aaa.cli.run import (
    TRUST_UNSANDBOXED_SESSION,
    approve_requirements,
    format_approval_card,
    stream_run,
)
from aaa.cli.state import AppState
from aaa.cli.ui import editor_status
from aaa.config.settings import Settings
from aaa.runtime.agent import tools_for_policy
from aaa.sandbox import SandboxProbe, SandboxResult, SandboxUnavailableError
from aaa.tools.builtin._sandbox_exec import resolve_command_execution


class _StubSandbox:
    def __init__(self, *, available: bool = False) -> None:
        self.available = available
        self.calls: list[tuple] = []

    def probe(self) -> SandboxProbe:
        if self.available:
            return SandboxProbe(available=True, backend="stub")
        return SandboxProbe(available=False, backend=None, reason="测试环境无系统隔离", hint="安装 bwrap")

    def wrap_argv(self, argv, *, cwd: Path, policy):
        if policy.mode == MODE_FULL:
            return list(argv)
        if not self.available:
            raise SandboxUnavailableError("测试环境无系统隔离")
        return list(argv)

    def run(self, argv, *, cwd: Path, policy, env=None, stdin=None, timeout=None, cancel_check=None) -> SandboxResult:
        self.calls.append((list(argv), cwd, policy.mode))
        if policy.mode != MODE_FULL and not self.available:
            return SandboxResult(status="unavailable", reason="测试环境无系统隔离")
        return SandboxResult(status="ok", exit_code=0, stdout=b"ok\n", stderr=b"")


class _ChoiceEmitter:
    interactive_events = True
    supports_approval_prompt = True

    def __init__(self, answers) -> None:
        self.answers = list(answers)
        self.prompts: list[tuple] = []
        self.events: list[tuple] = []

    def event(self, kind: str, **data) -> None:
        self.events.append((kind, data))

    def ask_approval(
        self,
        name: str,
        args,
        description=None,
        allow_always=True,
        mandatory=False,
        allow_session_unsandboxed=False,
    ):
        self.prompts.append((name, args, description, allow_always, mandatory, allow_session_unsandboxed))
        return self.answers.pop(0) if self.answers else False

    def close(self) -> None:
        pass


class _FakeReq:
    def __init__(self, name: str, args: dict) -> None:
        self.tool_execution = SimpleNamespace(tool_name=name, tool_args=args, confirmed=None)
        self.confirmation = None
        self.confirmed = False
        self.rejected: str | None = None

    def confirm(self) -> None:
        self.confirmed = True

    def reject(self, reason: str = "") -> None:
        self.rejected = reason


class ApprovalCardAndArmingTest(unittest.TestCase):
    def test_format_approval_card_uses_plain_chinese_and_sanitizes(self) -> None:
        title, target, risks = format_approval_card(
            "run_shell_command",
            {"args": ["echo", "hello\x1b[31mworld"]},
            "run_shell_command（提权 · 本次将在沙箱外执行）：请求在沙箱外提权执行（理由：更新配置）",
        )
        self.assertEqual(title, "执行命令")
        self.assertNotIn("run_shell_command", title)
        self.assertNotIn("\x1b", target)
        joined = "\n".join(risks)
        self.assertNotIn("沙箱外提权执行", joined)
        self.assertIn("系统隔离外运行", joined)
        self.assertIn("更新配置", joined)

        title2, target2, risks2 = format_approval_card(
            "write_file",
            {"path": "/tmp/out.txt"},
            "write_file：写入可写范围之外：/tmp/out.txt",
        )
        self.assertEqual(title2, "写入文件")
        self.assertEqual(target2, "/tmp/out.txt")
        self.assertNotIn("write_file", "\n".join(risks2))

        _, _, risks3 = format_approval_card(
            "run_shell_command",
            {"args": ["ls"]},
            "run_shell_command（无沙箱降级 · 本次将直接运行）：当前环境无 OS 沙箱（降级模式），命令需逐条确认后直接运行",
            allow_session_unsandboxed=True,
        )
        joined3 = "\n".join(risks3)
        self.assertNotIn("无沙箱降级", joined3)
        self.assertIn("无系统隔离", joined3)
        self.assertIn("本会话信任常规命令执行（无系统隔离）", joined3)

        _, target4, risks4 = format_approval_card(
            "run_shell_command",
            {"args": ["curl", "https://example.com/?key=secret999", "xoxb-123-456\u202etxt"]},
            "run_shell_command：访问 /tmp/\u202efake.py api_key=mysecretval",
        )
        combined4 = "\n".join([target4, *risks4])
        for leaked in ("\u202e", "secret999", "xoxb-123-456", "mysecretval"):
            self.assertNotIn(leaked, combined4)

    def test_approval_selection_arming_feedback_refresh_and_timer_cancel(self) -> None:
        async def _check() -> None:
            ui = ApprovalSelection()
            refreshed: list[int] = []
            req1 = object()
            req2 = object()
            ui.sync(req1, on_ready=lambda: refreshed.append(1))
            self.assertFalse(ui.ready())
            self.assertIn("防误触", ui.arm_hint())
            ui.mark_blocked()
            self.assertIn("稍后再按 Enter", ui.arm_hint())
            first_timer = ui._arm_timer
            self.assertIsNotNone(first_timer)

            # 换单时必须取消旧定时器
            ui.sync(req2, on_ready=lambda: refreshed.append(2))
            self.assertTrue(first_timer.cancelled())
            second_timer = ui._arm_timer
            self.assertIsNotNone(second_timer)

            # 到时后自动刷新
            await asyncio.sleep(0.56)
            self.assertEqual(refreshed, [2])
            self.assertTrue(ui.ready())
            self.assertEqual(ui.arm_hint(), "")

            # 关闭时取消定时器
            req3 = object()
            ui.sync(req3, on_ready=lambda: refreshed.append(3))
            third_timer = ui._arm_timer
            self.assertIsNotNone(third_timer)
            ui.sync(None)
            self.assertTrue(third_timer.cancelled())
            await asyncio.sleep(0.05)
            self.assertEqual(refreshed, [2])

        asyncio.run(_check())


class UnsandboxedSessionTrustTest(unittest.TestCase):
    def _make_state_stub(self, *, session_id: str = "s1", mode: str = MODE_WRITE,
                         approval: str = APPROVAL_ON_REQUEST, work_mode: str = "default",
                         available: bool = False):
        probe_box = {"available": available}
        state = SimpleNamespace(
            session_id=session_id,
            mode=mode,
            approval=approval,
            work_mode=work_mode,
            unsandboxed_session_grant=None,
            sandbox_probe=lambda: SandboxProbe(
                available=probe_box["available"],
                backend="stub" if probe_box["available"] else None,
                reason=None if probe_box["available"] else "无系统隔离",
            ),
            _probe_box=probe_box,
        )
        state.can_trust_unsandboxed_session = lambda: AppState.can_trust_unsandboxed_session(state)
        state.grant_unsandboxed_session = lambda sid=None, cwd=None: AppState.grant_unsandboxed_session(state, sid, cwd)
        state.revoke_unsandboxed_session = lambda: AppState.revoke_unsandboxed_session(state)
        state.has_unsandboxed_session_grant = lambda sid=None, cwd=None: AppState.has_unsandboxed_session_grant(state, sid, cwd)
        return state

    def test_state_grant_is_memory_bound_and_revoked_on_any_change(self) -> None:
        with tempfile.TemporaryDirectory() as tmp1, tempfile.TemporaryDirectory() as tmp2:
            ws1, ws2 = Path(tmp1).resolve(), Path(tmp2).resolve()
            state = self._make_state_stub()
            self.assertTrue(state.grant_unsandboxed_session("s1", ws1))
            self.assertTrue(state.has_unsandboxed_session_grant("s1", ws1))

            # 切会话 / 切目录立即撤销
            self.assertFalse(state.has_unsandboxed_session_grant("s2", ws1))
            self.assertIsNone(state.unsandboxed_session_grant)
            self.assertTrue(state.grant_unsandboxed_session("s1", ws1))
            self.assertFalse(state.has_unsandboxed_session_grant("s1", ws2))
            self.assertIsNone(state.unsandboxed_session_grant)

            # 工作模式 / 权限档 / 审批偏好 / 真实探针变化立即撤销
            for mutate in (
                lambda s: setattr(s, "work_mode", "plan"),
                lambda s: setattr(s, "mode", MODE_READ),
                lambda s: setattr(s, "approval", APPROVAL_HITL),
                lambda s: s._probe_box.__setitem__("available", True),
            ):
                s = self._make_state_stub()
                self.assertTrue(s.grant_unsandboxed_session("s1", ws1))
                mutate(s)
                self.assertFalse(s.has_unsandboxed_session_grant("s1", ws1))
                self.assertIsNone(s.unsandboxed_session_grant)

    def test_eligibility_matrix_and_stream_run_enforcement(self) -> None:
        from agno.agent import Agent
        from agno.db.sqlite import SqliteDb

        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
            base = Path(tmp).resolve()
            ws = base / "ws"
            outside = base / "outside"
            ws.mkdir()
            outside.mkdir()
            settings = Settings()
            sb = _StubSandbox(available=False)
            policy = sandbox_policy(MODE_WRITE, ws)
            tools = tools_for_policy(policy, settings, cwd=ws, sandbox=sb)
            db = SqliteDb(db_file=str(base / "unsandboxed.db"))
            state = self._make_state_stub(session_id="u-sess")
            scope = OverrideScope(
                session_id="u-sess",
                cwd=str(ws),
                run_kind="main_interactive",
                work_mode="default",
                mode=MODE_WRITE,
                approval=APPROVAL_ON_REQUEST,
                sandbox_available=False,
            )

            try:
                # 1) 拒绝不发令牌，也不开启本会话放行
                emitter_rej = _ChoiceEmitter([False])
                marker = ws / "should_not_exist"
                model_rej = FakeModel([
                    tool_call("run_shell_command", {"args": ["/usr/bin/touch", str(marker)]}),
                    text("rejected"),
                ])
                agent_rej = Agent(model=model_rej, tools=tools, db=db, telemetry=False)
                stream_run(
                    agent_rej, "touch", "u-sess", emitter=emitter_rej,
                    judge_base=ws, judge_mode=MODE_WRITE,
                    approval=APPROVAL_ON_REQUEST, sandbox_available=False,
                    sandbox_policy_obj=policy,
                    work_mode="default", run_kind="main_interactive", override_scope=scope,
                    unsandboxed_session_trusted=state.has_unsandboxed_session_grant,
                    grant_unsandboxed_session=state.grant_unsandboxed_session,
                )
                self.assertFalse(marker.exists())
                self.assertFalse(state.has_unsandboxed_session_grant("u-sess", ws))
                self.assertTrue(emitter_rej.prompts[0][5])  # allow_session_unsandboxed=True

                # 2) 选择本会话放行后，首条与次条常规命令流畅执行；关键路径删除与越界写仍强拦截
                f1, f2, out_file = ws / "a.txt", ws / "b.txt", outside / "escape.txt"
                emitter_ok = _ChoiceEmitter([TRUST_UNSANDBOXED_SESSION, False, False])
                model_ok = FakeModel([
                    tool_call("run_shell_command", {"args": ["/usr/bin/touch", str(f1)]}),
                    tool_call("run_shell_command", {"args": ["/usr/bin/touch", str(f2)]}),
                    tool_call("run_shell_command", {"args": ["rm", "-rf", "."]}),
                    tool_call("write_file", {"path": str(out_file), "content": "nope"}),
                    text("done-all"),
                ])
                agent_ok = Agent(model=model_ok, tools=tools, db=db, telemetry=False)
                summary = stream_run(
                    agent_ok, "run", "u-sess", emitter=emitter_ok,
                    judge_base=ws, judge_mode=MODE_WRITE,
                    approval=APPROVAL_ON_REQUEST, sandbox_available=False,
                    sandbox_policy_obj=policy,
                    work_mode="default", run_kind="main_interactive", override_scope=scope,
                    unsandboxed_session_trusted=state.has_unsandboxed_session_grant,
                    grant_unsandboxed_session=state.grant_unsandboxed_session,
                )
                self.assertEqual(summary["content"], "done-all")
                self.assertTrue(f1.exists())
                self.assertTrue(f2.exists())
                self.assertFalse(out_file.exists())
                self.assertTrue(state.has_unsandboxed_session_grant("u-sess", ws))
                # 仅弹出 3 次：首条常规命令(允许本会话) + rm -rf .(不允许本会话) + 越界写(不允许本会话)
                self.assertEqual(len(emitter_ok.prompts), 3)
                self.assertTrue(emitter_ok.prompts[0][5])
                self.assertFalse(emitter_ok.prompts[1][5])
                self.assertFalse(emitter_ok.prompts[2][5])
            finally:
                db.db_engine.dispose()

    def test_background_delegation_workflow_plan_escalate_never_ineligible(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp).resolve()
            state = self._make_state_stub()
            state.grant_unsandboxed_session("s1", ws)

            cases = [
                ("background", {"args": ["echo", "hi"], "background": True}, "main_interactive", "default", APPROVAL_ON_REQUEST),
                ("escalate", {"args": ["echo", "hi"], "escalate": True}, "main_interactive", "default", APPROVAL_ON_REQUEST),
                ("plan", {"args": ["echo", "hi"]}, "main_interactive", "plan", APPROVAL_ON_REQUEST),
                ("delegation", {"args": ["echo", "hi"]}, "delegation", "default", APPROVAL_ON_REQUEST),
                ("workflow", {"args": ["echo", "hi"]}, "workflow", "default", APPROVAL_ON_REQUEST),
                ("non_interactive", {"args": ["echo", "hi"]}, "non_interactive", "default", APPROVAL_ON_REQUEST),
                ("hitl", {"args": ["echo", "hi"]}, "main_interactive", "default", APPROVAL_HITL),
            ]
            for label, args, run_kind, work_mode, approval in cases:
                em = _ChoiceEmitter([False])
                req = _FakeReq("run_shell_command", args)
                scope = OverrideScope(
                    session_id="s1",
                    cwd=str(ws),
                    run_kind=run_kind,
                    work_mode=work_mode,
                    mode=MODE_WRITE,
                    approval=approval,
                    sandbox_available=False,
                )
                approve_requirements(
                    [req], approved=set(), emitter=em,
                    judge_base=ws, judge_mode=MODE_WRITE,
                    approval=approval, sandbox_available=False,
                    work_mode=work_mode, run_kind=run_kind, override_scope=scope,
                    unsandboxed_session_trusted=state.has_unsandboxed_session_grant,
                    grant_unsandboxed_session=state.grant_unsandboxed_session,
                )
                self.assertEqual(len(em.prompts), 1, label)
                self.assertFalse(em.prompts[0][5], f"{label} 不应允许无隔离本会话放行")
                self.assertIsNotNone(req.rejected, label)

            # never 档直接拒绝，不弹窗也不消费本会话放行
            em_never = _ChoiceEmitter([True])
            req_never = _FakeReq("run_shell_command", {"args": ["echo", "hi"]})
            approve_requirements(
                [req_never], approved=set(), emitter=em_never,
                judge_base=ws, judge_mode=MODE_WRITE,
                approval=APPROVAL_NEVER, sandbox_available=False,
                work_mode="default", run_kind="main_interactive",
                unsandboxed_session_trusted=state.has_unsandboxed_session_grant,
                grant_unsandboxed_session=state.grant_unsandboxed_session,
            )
            self.assertEqual(em_never.prompts, [])
            self.assertIsNotNone(req_never.rejected)

    def test_sandbox_exec_revalidates_all_dimensions_and_capability_flip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp1, tempfile.TemporaryDirectory() as tmp2:
            ws1, ws2 = Path(tmp1).resolve(), Path(tmp2).resolve()
            policy = sandbox_policy(MODE_WRITE, ws1)
            sb = _StubSandbox(available=False)
            args = {"args": ["echo", "hi"]}
            scope = OverrideScope(
                session_id="s1",
                cwd=str(ws1),
                run_kind="main_interactive",
                work_mode="default",
                mode=MODE_WRITE,
                approval=APPROVAL_ON_REQUEST,
                sandbox_available=False,
            )

            t_ov = approved_overrides.set({})
            t_deg = degraded_overrides.set({})
            t_sc = active_override_scope.set(scope)
            try:
                # 无沙箱实例时在受限模式下必须 fail-closed 拒绝
                for restricted_mode in (MODE_READ, MODE_WRITE):
                    b_none, e_none = resolve_command_execution(
                        "run_shell_command", args, base_dir=ws1,
                        policy=sandbox_policy(restricted_mode, ws1), sandbox=None, escalate=False,
                    )
                    self.assertFalse(b_none, restricted_mode)
                    self.assertIn("未装配 OS 沙箱", e_none or "")

                # 无令牌拒绝
                bypass, err = resolve_command_execution(
                    "run_shell_command", args, base_dir=ws1, policy=policy, sandbox=sb, escalate=False,
                )
                self.assertFalse(bypass)
                self.assertIn("未获逐条批准", err or "")

                # 精确匹配消费一次后失效
                self.assertTrue(grant_degraded_override("run_shell_command", args, ws1, scope))
                bypass, err = resolve_command_execution(
                    "run_shell_command", args, base_dir=ws1, policy=policy, sandbox=sb, escalate=False,
                )
                self.assertTrue(bypass)
                self.assertIsNone(err)
                bypass2, err2 = resolve_command_execution(
                    "run_shell_command", args, base_dir=ws1, policy=policy, sandbox=sb, escalate=False,
                )
                self.assertFalse(bypass2)
                self.assertIsNotNone(err2)

                # 目录错配、会话错配、background=True、参数错配全部拒绝并销毁
                for label, call_args, call_base, call_bg, run_scope in (
                    ("cwd", args, ws2, False, scope),
                    ("session", args, ws1, False, OverrideScope(**{**scope.__dict__, "session_id": "s2"})),
                    ("background", args, ws1, True, scope),
                    ("args", {"args": ["echo", "other"]}, ws1, False, scope),
                    ("mode", args, ws1, False, OverrideScope(**{**scope.__dict__, "mode": MODE_READ})),
                ):
                    self.assertTrue(grant_degraded_override("run_shell_command", args, ws1, scope))
                    t_inner = active_override_scope.set(run_scope)
                    try:
                        b, e = resolve_command_execution(
                            "run_shell_command", call_args, base_dir=call_base,
                            policy=policy, sandbox=sb, escalate=False, background=call_bg,
                        )
                        self.assertFalse(b, label)
                        self.assertIsNotNone(e, label)
                    finally:
                        active_override_scope.reset(t_inner)

                # 真实沙箱能力突变为可用时，不再跳过沙箱
                self.assertTrue(grant_degraded_override("run_shell_command", args, ws1, scope))
                sb_now_ok = _StubSandbox(available=True)
                b_ok, e_ok = resolve_command_execution(
                    "run_shell_command", args, base_dir=ws1, policy=policy, sandbox=sb_now_ok, escalate=False,
                )
                self.assertFalse(b_ok)
                self.assertIsNone(e_ok)
                # ensure override_key import used
                self.assertTrue(override_key("run_shell_command", args, ws1))
            finally:
                active_override_scope.reset(t_sc)
                degraded_overrides.reset(t_deg)
                approved_overrides.reset(t_ov)

    def test_status_line_shows_unsandboxed_trusted_badge_and_narrow_fallback(self) -> None:
        base_kwargs = dict(
            logo="α", model="m", cwd="dir", git=None,
            tokens=None, window=0, compact_at=0, bar_min=4, bar_max=10,
            mode=MODE_WRITE, approval=APPROVAL_ON_REQUEST, sandbox_available=False,
        )
        wide_untrusted = "".join(t for _, t in editor_status(80, unsandboxed_trusted=False, **base_kwargs))
        wide_trusted = "".join(t for _, t in editor_status(80, unsandboxed_trusted=True, **base_kwargs))
        narrow_trusted = "".join(t for _, t in editor_status(12, unsandboxed_trusted=True, **base_kwargs))
        self.assertIn("无系统隔离", wide_untrusted)
        self.assertNotIn("已放行", wide_untrusted)
        self.assertIn("无系统隔离 · 已放行", wide_trusted)
        self.assertIn("无系统隔离", narrow_trusted)

    def test_app_state_select_session_and_migrate_cwd_revoke_grant(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp).resolve()
            state = self._make_state_stub(session_id="old")
            self.assertTrue(state.grant_unsandboxed_session("old", Path.cwd()))
            # simulate migrate_cwd revocation path with mocked chdir/rebuild
            with mock.patch("aaa.cli.state.os.chdir"), \
                 mock.patch("aaa.cli.state.plugins.project_root", return_value=target):
                state.runnable = object()
                state.context_tokens = 0
                state.plugin_commands = {}
                state.plugin_skills = None
                state.skill_sources = {}
                state.skill_packs = {}
                state.skill_pack_info = []
                state.work_modes = ()
                state.work_mode_spec = lambda _: None
                state.reload_project_extensions = lambda ask=None: None
                state.rebuild_runnable = lambda: None
                AppState.migrate_cwd(state, str(target))
            self.assertIsNone(state.unsandboxed_session_grant)


if __name__ == "__main__":
    unittest.main()
