"""切片 01 & 02 行为测试：策略值对象（SandboxPolicy / ApprovalPolicy）与 Sandbox Protocol 真机适配层。"""

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

from aaa.boundary.policy import (
    APPROVAL_HITL,
    APPROVAL_NEVER,
    APPROVAL_ON_REQUEST,
    APPROVAL_POLICIES,
    MODE_FULL,
    MODE_READ,
    MODE_WRITE,
    SandboxPolicy,
    narrow_sandbox_policy,
    sandbox_policy,
)
from aaa.sandbox import (
    BwrapSandbox,
    SandboxProbe,
    SandboxResult,
    SandboxUnavailableError,
    SeatbeltSandbox,
    WindowsUnsupportedSandbox,
    build_bwrap_argv,
    default_sandbox,
)


class SandboxPolicyTest(unittest.TestCase):
    def test_approval_policies_contains_three_canonical_modes(self):
        self.assertEqual(
            APPROVAL_POLICIES,
            [APPROVAL_HITL, APPROVAL_ON_REQUEST, APPROVAL_NEVER],
        )

    def test_read_only_policy_denies_all_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp).resolve()
            policy = sandbox_policy(MODE_READ, ws)
            self.assertIsInstance(policy, SandboxPolicy)
            self.assertEqual(policy.mode, MODE_READ)
            self.assertEqual(policy.writable_roots, ())
            self.assertFalse(policy.can_write(ws / "a.txt"))
            self.assertFalse(policy.can_write(Path("/tmp/a.txt")))

    def test_workspace_write_policy_allows_workspace_and_tmp_but_protects_top_readonly_dirs(self):
        # 放到仓库临时目录，避免与 /tmp 或 $TMPDIR 重叠，确保 outside 真正落在可写根之外。
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
            base = Path(tmp).resolve()
            ws = base / "repo"
            outside = base / "other"
            ws.mkdir()
            outside.mkdir()

            policy = sandbox_policy(MODE_WRITE, ws)
            self.assertEqual(policy.mode, MODE_WRITE)
            self.assertTrue(policy.can_write(ws / "src" / "app.py"))
            self.assertTrue(policy.can_write(ws / ".env"))
            self.assertTrue(policy.can_write(Path(tempfile.gettempdir()) / "scratch.txt"))
            self.assertFalse(policy.can_write(outside / "escape.txt"))

            for protected in (".git", ".agents", ".aws", ".aaa"):
                self.assertFalse(policy.can_write(ws / protected), f"{protected} root must be read-only")
                self.assertFalse(
                    policy.can_write(ws / protected / "config"),
                    f"{protected}/config must be read-only",
                )

            # 符号链接指向工作区外必须拒绝
            link = ws / "escape_link"
            link.symlink_to(outside / "target.txt")
            self.assertFalse(policy.can_write(link))

    def test_danger_full_access_allows_all_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp).resolve()
            policy = sandbox_policy(MODE_FULL, ws)
            self.assertTrue(policy.can_write(ws / ".git" / "config"))
            self.assertTrue(policy.can_write(ws.parent / "anywhere.txt"))

    def test_narrow_allows_same_or_stricter_and_rejects_widening(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp).resolve()
            p_read = sandbox_policy(MODE_READ, ws)
            p_write = sandbox_policy(MODE_WRITE, ws)
            p_full = sandbox_policy(MODE_FULL, ws)

            self.assertEqual(narrow_sandbox_policy(p_full, MODE_WRITE).mode, MODE_WRITE)
            self.assertEqual(narrow_sandbox_policy(p_full, MODE_READ).mode, MODE_READ)
            self.assertEqual(narrow_sandbox_policy(p_write, MODE_READ).mode, MODE_READ)
            self.assertEqual(narrow_sandbox_policy(p_write, MODE_WRITE).mode, MODE_WRITE)
            self.assertEqual(narrow_sandbox_policy(p_read, MODE_READ).mode, MODE_READ)
            self.assertEqual(narrow_sandbox_policy(p_write, None), p_write)

            with self.assertRaises(ValueError):
                narrow_sandbox_policy(p_read, MODE_WRITE)
            with self.assertRaises(ValueError):
                narrow_sandbox_policy(p_read, MODE_FULL)
            with self.assertRaises(ValueError):
                narrow_sandbox_policy(p_write, MODE_FULL)
            with self.assertRaises(KeyError):
                narrow_sandbox_policy(p_full, "unknown-mode")


class WindowsStubSandboxTest(unittest.TestCase):
    def test_windows_stub_fails_closed_explicitly(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp).resolve()
            policy = sandbox_policy(MODE_WRITE, ws)
            sb = WindowsUnsupportedSandbox()
            probe = sb.probe()
            self.assertIsInstance(probe, SandboxProbe)
            self.assertFalse(probe.available)
            self.assertIsNone(probe.backend)
            self.assertTrue(probe.reason)
            self.assertTrue(probe.hint)

            res = sb.run(["echo", "hi"], cwd=ws, policy=policy)
            self.assertIsInstance(res, SandboxResult)
            self.assertEqual(res.status, "unavailable")
            self.assertTrue(res.reason)

            with self.assertRaises(SandboxUnavailableError):
                sb.wrap_argv(["echo", "hi"], cwd=ws, policy=policy)


class SeatbeltSandboxTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.sandbox = SeatbeltSandbox()
        cls.probe = cls.sandbox.probe()

    def setUp(self):
        if sys.platform != "darwin":
            self.skipTest("macOS Seatbelt 仅在 darwin 上实测")
        if not self.probe.available:
            self.skipTest(f"当前运行环境无法执行 sandbox-exec：{self.probe.reason}")

    def test_default_sandbox_selects_seatbelt_on_macos(self):
        sb = default_sandbox()
        self.assertEqual(sb.probe().backend, "seatbelt")

    def test_read_only_blocks_workspace_and_tmp_writes_but_allows_read_and_dev_null(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp).resolve()
            (ws / "hello.txt").write_text("hello-seatbelt", encoding="utf-8")
            policy = sandbox_policy(MODE_READ, ws)

            # 读文件成功
            res = self.sandbox.run(["/bin/cat", str(ws / "hello.txt")], cwd=ws, policy=policy)
            self.assertEqual(res.status, "ok")
            self.assertEqual(res.exit_code, 0)
            self.assertIn(b"hello-seatbelt", res.stdout)

            # 写 /dev/null 成功
            res_null = self.sandbox.run(
                ["/bin/sh", "-c", "echo ok > /dev/null"],
                cwd=ws,
                policy=policy,
            )
            self.assertEqual(res_null.status, "ok")
            self.assertEqual(res_null.exit_code, 0)

            # 写工作区被内核拒绝
            res_ws = self.sandbox.run(
                ["/bin/sh", "-c", f"echo bad > {ws / 'blocked.txt'}"],
                cwd=ws,
                policy=policy,
            )
            self.assertEqual(res_ws.status, "denied")
            self.assertFalse((ws / "blocked.txt").exists())

            # 写 /tmp 被内核拒绝
            tmp_target = Path("/tmp") / f"aaa_ro_test_{os.getpid()}.txt"
            res_tmp = self.sandbox.run(
                ["/bin/sh", "-c", f"echo bad > {tmp_target}"],
                cwd=ws,
                policy=policy,
            )
            self.assertEqual(res_tmp.status, "denied")
            self.assertFalse(tmp_target.exists())

    def test_workspace_write_enforces_roots_symlinks_and_readonly_subpaths(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
            base = Path(tmp).resolve()
            ws = base / "repo"
            outside = base / "outside"
            ws.mkdir()
            outside.mkdir()
            (ws / ".git").mkdir()
            (ws / ".git" / "config").write_text("orig", encoding="utf-8")
            # .aaa 和 .agents 故意不提前创建，验证新建目录也被拦截
            policy = sandbox_policy(MODE_WRITE, ws)

            # 工作区内正常写成功
            res_ok = self.sandbox.run(
                ["/bin/sh", "-c", f"echo ok > {ws / 'ok.txt'}"],
                cwd=ws,
                policy=policy,
            )
            self.assertEqual(res_ok.status, "ok")
            self.assertEqual((ws / "ok.txt").read_text(encoding="utf-8").strip(), "ok")

            # 写工作区外被拒
            res_out = self.sandbox.run(
                ["/bin/sh", "-c", f"echo bad > {outside / 'nope.txt'}"],
                cwd=ws,
                policy=policy,
            )
            self.assertEqual(res_out.status, "denied")
            self.assertFalse((outside / "nope.txt").exists())

            # 符号链接指向区外被拒
            link = ws / "sym_out"
            link.symlink_to(outside / "via_link.txt")
            res_sym = self.sandbox.run(
                ["/bin/sh", "-c", f"echo bad > {link}"],
                cwd=ws,
                policy=policy,
            )
            self.assertEqual(res_sym.status, "denied")
            self.assertFalse((outside / "via_link.txt").exists())

            # 修改已有 .git/config 被拒
            res_git = self.sandbox.run(
                ["/bin/sh", "-c", f"echo hack > {ws / '.git' / 'config'}"],
                cwd=ws,
                policy=policy,
            )
            self.assertEqual(res_git.status, "denied")
            self.assertEqual((ws / ".git" / "config").read_text(encoding="utf-8"), "orig")

            # 新建尚不存在的受保护目录 .aaa 被拒
            res_aaa = self.sandbox.run(
                ["/bin/mkdir", str(ws / ".aaa")],
                cwd=ws,
                policy=policy,
            )
            self.assertEqual(res_aaa.status, "denied")
            self.assertFalse((ws / ".aaa").exists())

            # 新建尚不存在的受保护目录内文件 .agents/x 被拒
            res_agents = self.sandbox.run(
                ["/bin/sh", "-c", f"mkdir -p {ws / '.agents'} && echo x > {ws / '.agents' / 'a'}"],
                cwd=ws,
                policy=policy,
            )
            self.assertEqual(res_agents.status, "denied")
            self.assertFalse((ws / ".agents").exists())

    def test_distinguishes_normal_nonzero_exit_from_sandbox_denial(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp).resolve()
            policy = sandbox_policy(MODE_WRITE, ws)

            res = self.sandbox.run(["/bin/sh", "-c", "echo normal-err >&2; exit 7"], cwd=ws, policy=policy)
            self.assertEqual(res.status, "ok")
            self.assertEqual(res.exit_code, 7)
            self.assertIn(b"normal-err", res.stderr)

            # 普通非写权限错误（EACCES: Permission denied）不应误判为沙箱写拦截
            res_eacces = self.sandbox.run(
                ["/bin/sh", "-c", "echo 'ssh: Permission denied (publickey)' >&2; exit 255"],
                cwd=ws,
                policy=policy,
            )
            self.assertEqual(res_eacces.status, "ok")
            self.assertEqual(res_eacces.exit_code, 255)

    def test_timeout_kills_entire_process_group(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp).resolve()
            pid_file = ws / "child.pid"
            policy = sandbox_policy(MODE_WRITE, ws)

            res = self.sandbox.run(
                ["/bin/sh", "-c", f"sleep 30 & echo $! > {pid_file}; wait"],
                cwd=ws,
                policy=policy,
                timeout=0.4,
            )
            self.assertEqual(res.status, "failed")
            self.assertIn("timeout", (res.reason or "").lower())
            if pid_file.exists():
                child_pid = int(pid_file.read_text(encoding="utf-8").strip())
                # 给内核短暂时间回收已发 SIGKILL 的进程组
                deadline = time.monotonic() + 1.0
                alive = True
                while time.monotonic() < deadline:
                    try:
                        os.kill(child_pid, 0)
                        time.sleep(0.05)
                    except ProcessLookupError:
                        alive = False
                        break
                self.assertFalse(alive, f"grandchild pid {child_pid} leaked after timeout")


class BwrapSandboxTest(unittest.TestCase):
    def test_build_bwrap_argv_read_only_and_workspace_write_without_net_unshare(self):
        with tempfile.TemporaryDirectory(dir=Path.cwd()) as tmp:
            ws = Path(tmp).resolve() / "repo"
            ws.mkdir()
            (ws / ".git").mkdir()
            (ws / ".aaa").mkdir()

            ro_argv = list(
                build_bwrap_argv(["/bin/echo", "hi"], cwd=ws, policy=sandbox_policy(MODE_READ, ws), executable="/usr/bin/bwrap")
            )
            self.assertEqual(ro_argv[0], "/usr/bin/bwrap")
            self.assertIn("--ro-bind", ro_argv)
            self.assertNotIn("--bind", ro_argv)
            self.assertNotIn("--unshare-net", ro_argv)
            self.assertEqual(ro_argv[-3:], ["--", "/bin/echo", "hi"])

            ww_argv = list(
                build_bwrap_argv(["/bin/echo", "hi"], cwd=ws, policy=sandbox_policy(MODE_WRITE, ws), executable="/usr/bin/bwrap")
            )
            self.assertIn("--bind", ww_argv)
            self.assertNotIn("--unshare-net", ww_argv)
            # 存在的受保护目录应被重新 --ro-bind 挖只读洞
            pairs = [(ww_argv[i], ww_argv[i + 1], ww_argv[i + 2]) for i in range(len(ww_argv) - 2)]
            self.assertIn(("--ro-bind", str(ws / ".git"), str(ws / ".git")), pairs)
            self.assertIn(("--ro-bind", str(ws / ".aaa"), str(ws / ".aaa")), pairs)
            # 不存在的受保护目录不应在宿主机工作区创建脏文件
            self.assertFalse((ws / ".agents").exists())

    def test_bwrap_probe_fails_closed_when_missing_or_userns_blocked(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp).resolve()
            policy = sandbox_policy(MODE_WRITE, ws)

            # 缺 bwrap 二进制
            missing = BwrapSandbox(executable="/nonexistent/bwrap", platform_override="linux")
            probe_missing = missing.probe()
            self.assertFalse(probe_missing.available)
            self.assertIsNone(probe_missing.backend)
            self.assertTrue(probe_missing.reason)
            self.assertIn("bubblewrap", (probe_missing.hint or "").lower())
            self.assertEqual(missing.run(["echo", "x"], cwd=ws, policy=policy).status, "unavailable")
            with self.assertRaises(SandboxUnavailableError):
                missing.wrap_argv(["echo", "x"], cwd=ws, policy=policy)

            # bwrap 存在但 user namespace 禁用导致启动失败（用真实退出 1 的脚本模拟）
            failing_bwrap = ws / "fake-bwrap"
            failing_bwrap.write_text("#!/bin/sh\necho 'bwrap: setting up uid map: Permission denied' >&2\nexit 1\n", encoding="utf-8")
            failing_bwrap.chmod(0o755)
            blocked = BwrapSandbox(executable=str(failing_bwrap), platform_override="linux")
            probe_blocked = blocked.probe()
            self.assertFalse(probe_blocked.available)
            self.assertIn("user namespace", (probe_blocked.hint or "").lower())
            self.assertEqual(blocked.run(["echo", "x"], cwd=ws, policy=policy).status, "unavailable")

    @unittest.skipIf(os.name == "nt", "POSIX shell shim")
    def test_bwrap_classifies_write_denial_and_normal_nonzero_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp).resolve()
            policy = sandbox_policy(MODE_WRITE, ws)

            # 替身 bwrap：探针命令返回 0，真实执行时透传 -- 之后的命令
            shim = ws / "shim-bwrap"
            shim.write_text(
                "#!/bin/sh\n"
                "while [ $# -gt 0 ]; do\n"
                "  if [ \"$1\" = \"--\" ]; then shift; exec \"$@\"; fi\n"
                "  shift\n"
                "done\n"
                "exit 0\n",
                encoding="utf-8",
            )
            shim.chmod(0o755)
            sb = BwrapSandbox(executable=str(shim), platform_override="linux")
            self.assertTrue(sb.probe().available)
            self.assertEqual(sb.probe().backend, "bwrap")

            res_denied = sb.run(
                ["/bin/sh", "-c", "echo 'Read-only file system' >&2; exit 1"],
                cwd=ws,
                policy=policy,
            )
            self.assertEqual(res_denied.status, "denied")

            res_nonzero = sb.run(
                ["/bin/sh", "-c", "echo 'assertion failed' >&2; exit 3"],
                cwd=ws,
                policy=policy,
            )
            self.assertEqual(res_nonzero.status, "ok")
            self.assertEqual(res_nonzero.exit_code, 3)


class GitInitConsistencyTest(unittest.TestCase):
    def test_git_init_is_consistently_denied_without_full_bypass(self):
        from aaa.boundary.dangerous_command import (
            git_init_command,
            git_init_powershell_script,
        )
        from aaa.boundary.policy import (
            GIT_INIT_DENY_REASON,
            JUDGE_ALLOW,
            JUDGE_DENY,
            judge,
        )

        for cmd in (
            ["git", "init"],
            ["/usr/bin/git", "init", "sub"],
            ["git", "-C", "sub", "init"],
            ["git", "-c", "init.defaultBranch=main", "init"],
            ["sudo", "env", "A=1", "git", "init"],
            ["sudo", "-u", "root", "git", "init"],
            ["sudo", "--", "git", "init"],
            ["env", "-u", "FOO", "git", "init"],
            ["env", "-S", "git init"],
            ["env", "-iS", "git init"],
            ["env", "-0vS", "git init"],
            ["env", "-iSgit init"],
            ["env", "-iu", "FOO", "git", "init"],
            ["env", "-uS", "git", "init"],
            ["env", "-C", "/tmp", "git", "init"],
            ["sh", "-c", "exec git init"],
            ["sh", "-c", "command git init"],
            ["sh", "-c", "command -p git init"],
            ["/bin/sh", "-c", "mkdir sub && git -C sub init"],
        ):
            self.assertTrue(git_init_command(cmd, windows=False), cmd)
        for win_cmd in (
            ["cmd", "/c", "git init"],
            ["cmd", "/c", '"git" init'],
            ["cmd", "/c", '"git init"'],
            ["cmd", "/c", "(git init)"],
            ["cmd", "/k", "git init"],
            ["cmd", "/c", "echo ok && (git init)"],
        ):
            self.assertTrue(git_init_command(win_cmd, windows=True), win_cmd)
        self.assertTrue(git_init_powershell_script("git init", parse=lambda _: [["git", "init"]]))
        for safe_cmd in (
            ["git", "status"],
            ["git", "commit", "-m", "init"],
            ["git", "-c", "init.defaultBranch=main", "status"],
            ["sudo", "-u", "root", "git", "status"],
            ["env", "-u", "FOO", "git", "status"],
            ["env", "-iS", "git status"],
            ["env", "-uS", "git", "status"],
            ["env", "-iS"],
            ["command", "-v", "git", "init"],
            ["sh", "-c", "command -v git"],
        ):
            self.assertFalse(git_init_command(safe_cmd, windows=False), safe_cmd)
        for safe_win in (
            ["cmd", "/c", 'echo "git init"'],
            ["cmd", "/c", 'git commit -m "(init)"'],
        ):
            self.assertFalse(git_init_command(safe_win, windows=True), safe_win)

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp).resolve()
            self.assertEqual(
                judge(
                    "run_shell_command",
                    {"args": ["env", "-u", "FOO", "git", "init"]},
                    ws,
                    MODE_WRITE,
                    approval=APPROVAL_ON_REQUEST,
                    sandbox_available=True,
                ),
                (JUDGE_DENY, GIT_INIT_DENY_REASON),
            )
            for mode in (MODE_READ, MODE_WRITE):
                for approval in APPROVAL_POLICIES:
                    for extra in ({}, {"escalate": True, "justification": "init repo"}):
                        verdict, reason = judge(
                            "run_shell_command",
                            {"args": ["git", "init"], **extra},
                            ws,
                            mode,
                            approval=approval,
                            sandbox_available=True,
                        )
                        self.assertEqual(verdict, JUDGE_DENY, (mode, approval, extra))
                        self.assertEqual(reason, GIT_INIT_DENY_REASON)
            # 同一脚本中需要确认的删除不能抢先返回，遮蔽初始化的硬拒绝。
            for available in (False, True):
                for escalate in (False, True):
                    args = {"args": ["sh", "-c", "git init && rm -rf ."], "escalate": escalate}
                    self.assertEqual(
                        judge("run_shell_command", args, ws, MODE_WRITE, sandbox_available=available),
                        (JUDGE_DENY, GIT_INIT_DENY_REASON),
                    )
            # 非 git init 的普通命令在 workspace-write + on-request 仍放行
            self.assertEqual(
                judge("run_shell_command", {"args": ["git", "status"]}, ws, MODE_WRITE, approval=APPROVAL_ON_REQUEST)[0],
                JUDGE_ALLOW,
            )
            # 显式 danger-full-access 下不触发受限模式 git init 拒绝
            self.assertEqual(
                judge("run_shell_command", {"args": ["git", "init"]}, ws, MODE_FULL, approval=APPROVAL_ON_REQUEST)[0],
                JUDGE_ALLOW,
            )

    def test_protected_subdirs_stay_enforced_in_non_git_dir(self):
        from aaa.sandbox.macos import build_seatbelt_profile

        with tempfile.TemporaryDirectory() as tmp:
            ws = Path(tmp).resolve()
            # 非 Git 目录：不预先创建 .git / .agents / .aws / .aaa
            policy = sandbox_policy(MODE_WRITE, ws)
            for name in (".git", ".agents", ".aws", ".aaa"):
                self.assertFalse(policy.can_write(ws / name), name)
                self.assertFalse(policy.can_write(ws / name / "config"), name)
            profile = build_seatbelt_profile(policy)
            for name in (".git", ".agents", ".aws", ".aaa"):
                self.assertIn(f'(deny file-write* (literal "{ws / name}")', profile)
            # bwrap 仅对已存在目录挖只读洞，不在非 Git 工作区造占位目录
            bwrap_argv = list(build_bwrap_argv(["/bin/echo", "hi"], cwd=ws, policy=policy, executable="/usr/bin/bwrap"))
            self.assertNotIn("--ro-bind", [bwrap_argv[i] for i in range(len(bwrap_argv)) if bwrap_argv[i] == "--ro-bind" and i + 1 < len(bwrap_argv) and str(ws) in bwrap_argv[i + 1]])
            for name in (".git", ".agents", ".aws", ".aaa"):
                self.assertFalse((ws / name).exists())


if __name__ == "__main__":
    unittest.main()
