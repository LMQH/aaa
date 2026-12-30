"""`/permissions` 统一权限控制面、默认档位、持久化与危险命令边界的回归测试。"""

from __future__ import annotations

import contextlib
import io
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from prompt_toolkit.document import Document

from aaa.boundary.policy import (
    APPROVAL_HITL,
    APPROVAL_NEVER,
    APPROVAL_ON_REQUEST,
    DEFAULT_MODE,
    JUDGE_CONFIRM,
    JUDGE_DENY,
    MODE_FULL,
    MODE_READ,
    MODE_WRITE,
    judge,
)
from aaa.cli import picker
from aaa.cli.commands import handle_command
from aaa.cli.commands import permissions as perm_cmd
from aaa.cli.commands.settings import set_setting
from aaa.cli.completer import SlashCompleter
from aaa.cli.run import PlainEmitter, approve_requirements
from aaa.cli.ui import COMMANDS
from aaa.config.settings import Settings
from aaa.sandbox import SandboxProbe


class _FakeReq:
    def __init__(self, name: str, args: dict) -> None:
        self.tool_execution = SimpleNamespace(tool_name=name, tool_args=args, confirmed=None)
        self.confirmation = None
        self.confirmed = False
        self.rejected = None

    def confirm(self) -> None:
        self.confirmed = True

    def reject(self, reason: str = "") -> None:
        self.rejected = reason


class PermissionsCommandTest(unittest.TestCase):
    """默认档位、统一 /permissions 面板、持久化写盘、二次确认与旧命令退役。"""

    def test_default_mode_is_workspace_write_and_legacy_commands_retired(self) -> None:
        s = Settings()
        self.assertEqual(DEFAULT_MODE, MODE_WRITE)
        self.assertEqual(s.get("boundary.default_mode"), MODE_WRITE)
        self.assertEqual(s.get("boundary.default_approval"), APPROVAL_ON_REQUEST)

        names = {cmd for cmd, *_ in COMMANDS}
        self.assertIn("/permissions", names)
        self.assertNotIn("/mode", names)
        self.assertNotIn("/approval", names)
        self.assertNotIn("/image", names)

        state = SimpleNamespace(mode=MODE_WRITE, approval=APPROVAL_ON_REQUEST)
        self.assertFalse(handle_command(state, "/mode workspace-write"))
        self.assertFalse(handle_command(state, "/approval hitl"))

    def test_config_rejects_permissions_keys_and_hides_empty_boundary_group(self) -> None:
        s = Settings()
        state = SimpleNamespace(settings=s)
        ok_m, msg_m = set_setting(state, "boundary.default_mode", MODE_READ)
        ok_a, msg_a = set_setting(state, "boundary.default_approval", APPROVAL_HITL)
        self.assertFalse(ok_m)
        self.assertFalse(ok_a)
        self.assertIn("/permissions", msg_m)
        self.assertIn("/permissions", msg_a)

        completer = SlashCompleter([], s)
        cfg_items = {c.text for c in completer.get_completions(Document("/config "), None)}
        self.assertNotIn("boundary.", cfg_items)
        self.assertNotIn("boundary.default_mode", cfg_items)

        perm_items = {c.text for c in completer.get_completions(Document("/permissions "), None)}
        self.assertEqual(perm_items, {MODE_READ, MODE_WRITE, MODE_FULL, APPROVAL_HITL, APPROVAL_ON_REQUEST, APPROVAL_NEVER})

    def test_sandbox_status_line_formats_available_and_degraded(self) -> None:
        ok_state = SimpleNamespace(
            mode=MODE_WRITE,
            approval=APPROVAL_ON_REQUEST,
            sandbox_probe=lambda: SandboxProbe(available=True, backend="seatbelt"),
        )
        line_ok = perm_cmd.sandbox_status_line(ok_state)
        self.assertIn("macOS Seatbelt 可用", line_ok)
        self.assertIn(".git", line_ok)
        self.assertIn("workspace-write · on-request", line_ok)

        bad_state = SimpleNamespace(
            mode=MODE_WRITE,
            approval=APPROVAL_ON_REQUEST,
            sandbox_probe=lambda: SandboxProbe(available=False, backend=None, reason="缺少 bwrap", hint="安装 bubblewrap"),
        )
        line_bad = perm_cmd.sandbox_status_line(bad_state)
        self.assertIn("无系统隔离", line_bad)
        self.assertIn("缺少 bwrap", line_bad)
        self.assertIn("安装 bubblewrap", line_bad)

    def test_sandbox_status_line_hides_git_outside_repo_without_weakening_policy(self) -> None:
        import tempfile

        from aaa.boundary.policy import sandbox_policy

        with tempfile.TemporaryDirectory() as tmp:
            plain_dir = Path(tmp).resolve()
            state = SimpleNamespace(
                cwd=plain_dir,
                mode=MODE_WRITE,
                approval=APPROVAL_ON_REQUEST,
                sandbox_probe=lambda: SandboxProbe(available=True, backend="seatbelt"),
            )
            line = perm_cmd.sandbox_status_line(state)
            self.assertNotIn(".git", line)
            for name in (".agents", ".aws", ".aaa"):
                self.assertIn(name, line)
            policy = sandbox_policy(MODE_WRITE, plain_dir)
            for name in (".git", ".agents", ".aws", ".aaa"):
                self.assertFalse(policy.can_write(plain_dir / name), f"{name} must stay protected")

    def test_permissions_persists_and_guards_danger_full_access(self) -> None:
        calls: list[tuple] = []

        def fake_set_permissions(*, mode=None, approval=None, persist=True):
            calls.append((mode, approval, persist))
            if mode is not None:
                state.mode = mode
            if approval is not None:
                state.approval = approval

        state = SimpleNamespace(
            mode=MODE_WRITE,
            approval=APPROVAL_ON_REQUEST,
            settings=Settings(),
            set_permissions=fake_set_permissions,
            sandbox_probe=lambda: SandboxProbe(available=True, backend="seatbelt"),
        )

        # 切 read-only：无需二次确认，直接生效并要求持久化。
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertTrue(handle_command(state, "/permissions read-only"))
        self.assertEqual(calls[-1], (MODE_READ, None, True))
        self.assertEqual(state.mode, MODE_READ)

        # 切 danger-full-access：取消二次确认时不切换。
        buf = io.StringIO()
        with mock.patch.object(picker, "confirm", return_value=False) as m_confirm:
            with contextlib.redirect_stdout(buf):
                self.assertTrue(handle_command(state, "/permissions danger-full-access"))
        m_confirm.assert_called_once()
        self.assertEqual(state.mode, MODE_READ)
        self.assertIn("已取消", buf.getvalue())

        # 二次确认通过：切换并持久化，支持同时指定审批偏好。
        buf = io.StringIO()
        with mock.patch.object(picker, "confirm", return_value=True) as m_confirm:
            with contextlib.redirect_stdout(buf):
                self.assertTrue(handle_command(state, "/permissions danger-full-access never"))
        m_confirm.assert_called_once()
        self.assertEqual(calls[-1], (MODE_FULL, APPROVAL_NEVER, True))
        self.assertEqual(state.mode, MODE_FULL)
        self.assertEqual(state.approval, APPROVAL_NEVER)
        self.assertIn(f"权限已更新并设为默认：{MODE_FULL} · {APPROVAL_NEVER}", buf.getvalue())

    def test_permissions_menu_preset_and_axis_submenu(self) -> None:
        applied: list[tuple] = []

        def fake_set_permissions(*, mode=None, approval=None, persist=True):
            applied.append((mode, approval, persist))
            if mode is not None:
                state.mode = mode
            if approval is not None:
                state.approval = approval

        state = SimpleNamespace(
            mode=MODE_READ,
            approval=APPROVAL_HITL,
            settings=Settings(),
            set_permissions=fake_set_permissions,
            sandbox_probe=lambda: SandboxProbe(available=True, backend="seatbelt"),
        )

        # 选择「工作区协作」快捷档位：一步同时更新双轴并持久化。
        with mock.patch.object(perm_cmd, "_menu", return_value=("preset", MODE_WRITE, APPROVAL_ON_REQUEST)):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                self.assertTrue(handle_command(state, "/permissions"))
        self.assertEqual(applied[-1], (MODE_WRITE, APPROVAL_ON_REQUEST, True))

        # 点「审批偏好」子菜单后按 Esc 返回主菜单再按 Esc 退出：不产生修改。
        with mock.patch.object(perm_cmd, "_menu", side_effect=[("axis", "approval"), picker.BACK, picker.ABORT]):
            self.assertTrue(handle_command(state, "/permissions"))
        self.assertEqual(len(applied), 1)


class DangerousCommandFullAccessBoundaryTest(unittest.TestCase):
    """danger-full-access 下的危险命令边界：按交互偏好轴判定，never 拒绝，on-request / hitl 确认。"""

    def test_judge_dangerous_command_follows_approval_axis_in_full_access(self) -> None:
        ws = Path.cwd().resolve()
        rm_args = {"args": ["rm", "-rf", "."]}

        # 全权限：on-request / hitl 弹确认，never 直接拒绝（静默绝不扩权）。
        self.assertEqual(judge("run_shell_command", rm_args, ws, MODE_FULL, approval=APPROVAL_ON_REQUEST)[0], JUDGE_CONFIRM)
        self.assertEqual(judge("run_shell_command", rm_args, ws, MODE_FULL, approval=APPROVAL_HITL)[0], JUDGE_CONFIRM)
        self.assertEqual(judge("run_shell_command", rm_args, ws, MODE_FULL, approval=APPROVAL_NEVER)[0], JUDGE_DENY)

        # 受限模式同样不因 never 放行危险命令。
        self.assertEqual(judge("run_shell_command", rm_args, ws, MODE_WRITE, approval=APPROVAL_NEVER)[0], JUDGE_DENY)

        # PlainEmitter 非交互走 approve_requirements：同样拒绝该次调用，但本轮不中止。
        req = _FakeReq("run_shell_command", rm_args)
        approve_requirements(
            [req], approved=set(), emitter=PlainEmitter(),
            judge_base=ws, judge_mode=MODE_FULL, approval=APPROVAL_NEVER,
        )
        self.assertIsNotNone(req.rejected)


if __name__ == "__main__":
    unittest.main()
