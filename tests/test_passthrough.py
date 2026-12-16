"""`>` 透传：触发、执行与输出、Ctrl-C、裸 cd 判定、记录块、审批待决与会话目录迁移。

真实终端的主路径（流式输出、权限面绕过、审批待决与运行中拒绝、cd 迁移、Ctrl-C 杀进程组）
在 `tests/pty_cases.py` 的 passthrough_case。
"""

import asyncio
import contextlib
import io
import os
import signal
import subprocess
import tempfile
import threading
import time
import tracemalloc
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from fixtures import FakeModel, text
from prompt_toolkit.buffer import Buffer

import aaa.cli.app as app_mod
import aaa.cli.commands.dispatch as dispatch_mod
from aaa import plugins
from aaa import trust as trust_mod
from aaa.cli.app import approval_enter, expand_user_message
from aaa.cli.commands import handle_command, passthrough
from aaa.config.settings import Settings

_POSIX = unittest.skipIf(os.name == "nt", "依赖 POSIX shell（sh、seq、printf 与 LF 行尾）")
_SLEEP = "sleep 31.4159"


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _state(limit=None):
    """透传只需要状态上的三样：设置、待发记录、迁移入口。"""
    if limit is None:
        settings = Settings()
    else:
        settings = SimpleNamespace(get=lambda path: limit if path == "cli.passthrough_output_max_chars" else "")
    return SimpleNamespace(settings=settings, shell_outputs=[], migrate_cwd=mock.Mock())


def _run(state, line: str) -> str:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        passthrough.run(state, line)
    return out.getvalue()


def _pump_in_writes(parts, pause: float = 0.05) -> str:
    """把 `parts` 依次写给 `_pump`（每段之间停一拍），返回它打印出来的文本。"""
    reader, writer = os.pipe()
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        pump = threading.Thread(target=passthrough._pump, args=(reader, passthrough._Tail(100_000)))
        pump.start()
        try:
            for part in parts:
                os.write(writer, part)
                time.sleep(pause)
            os.close(writer)
            pump.join(10)
        finally:
            os.close(reader)
    return out.getvalue()


def _interrupt_after(delay: float, repeat: int = 1):
    """在另一个线程里给本进程发 SIGINT：主线程此刻正阻塞在透传的读取里。

    返回线程与停止开关：被测调用返回后置位，线程就不再发后续信号。
    """
    stop = threading.Event()

    def interrupt() -> None:
        time.sleep(delay)
        for _ in range(repeat):
            os.kill(os.getpid(), signal.SIGINT)
            if stop.wait(0.05):
                return

    return threading.Thread(target=interrupt), stop


def _no_process_left(testcase: unittest.TestCase) -> None:
    time.sleep(0.3)
    leftover = subprocess.run(["pgrep", "-f", _SLEEP], capture_output=True)
    testcase.assertEqual(leftover.returncode, 1, "子进程仍有存活")


class BareCdTest(unittest.TestCase):
    def test_bare_forms_return_raw_arguments(self) -> None:
        cases = [
            ("cd x", "x"), ("cd", ""), ("  cd x  ", "x"), ("cd ~/x", "~/x"), ("cd $HOME", "$HOME"),
            ("cd -", "-"), ("cd -P x", "-P x"), ("cd 'a b'", "'a b'"), ("cd x # note", "x"),
            ("cd x;", "x"), ("cd ${HOME}", "${HOME}"), ('cd "$HOME"', '"$HOME"'),
        ]
        for command, expected in cases:
            with self.subTest(command=command):
                self.assertEqual(passthrough.bare_cd(command), expected)

    def test_anything_else_is_not_bare(self) -> None:
        cases = [
            "", "ls", "echo cd x", "CD x", "cd x && make", "cd x; ls", "cd x\nls", "cd x | cat",
            "cd x > f", "cd x 2>/dev/null", "FOO=1 cd x", "cd x &", "cd x &&",
            "cd $(echo x)", "cd `echo x`", 'cd "$(echo /tmp)"', 'cd "`echo /tmp`"',
            "cd /tmp/$(echo sub)", "cd /tmp/`echo sub`", 'cd "${x:-$(echo y)}"', "cd <(echo x)",
        ]
        for command in cases:
            with self.subTest(command=command):
                self.assertIsNone(passthrough.bare_cd(command))


class DispatchTest(unittest.TestCase):
    def test_leading_ascii_gt_is_routed(self) -> None:
        state = _state()
        with mock.patch.object(dispatch_mod, "run_passthrough") as run:
            self.assertTrue(handle_command(state, "> echo x"))
        run.assert_called_once_with(state, "> echo x")

    def test_full_width_gt_is_plain_text(self) -> None:
        with mock.patch.object(dispatch_mod, "run_passthrough") as run:
            self.assertFalse(handle_command(SimpleNamespace(), "＞ echo x"))
        run.assert_not_called()


@_POSIX
class RunTest(unittest.TestCase):
    def setUp(self) -> None:
        # 固定用 sh：zsh 按 `$PWD` 解析相对路径，测试里切目录不会同步这个环境变量。
        patcher = mock.patch.dict(os.environ, {"SHELL": "/bin/sh"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_output_streams_and_record_block_is_queued(self) -> None:
        state = _state()
        self.assertEqual(_run(state, "> echo hello"), "hello\n")
        state.migrate_cwd.assert_not_called()
        self.assertEqual(len(state.shell_outputs), 1)
        block = state.shell_outputs[0]
        for fragment in ("<shell_output>", "$ echo hello", "hello", "[退出码 0]", "</shell_output>"):
            self.assertIn(fragment, block)

    def test_prefix_alone_is_noop(self) -> None:
        state = _state()
        self.assertEqual(_run(state, ">"), "")
        self.assertEqual(_run(state, ">   "), "")
        self.assertEqual(state.shell_outputs, [])

    def test_summary_line_when_silent_or_failed(self) -> None:
        self.assertRegex(_run(_state(), "> sh -c 'exit 0'"), r"\A· 退出码 0 · \d+\.\ds\n\Z")
        self.assertRegex(_run(_state(), "> sh -c 'exit 3'"), r"\A· 退出码 3 · \d+\.\ds\n\Z")
        self.assertEqual(_run(_state(), "> echo loud"), "loud\n")

    def test_output_without_trailing_newline_still_ends_before_the_summary(self) -> None:
        output = _run(_state(), "> printf no-newline; sh -c 'exit 2'")
        self.assertRegex(output, r"\Ano-newline\n· 退出码 2 · \d+\.\ds\n\Z")

    def test_control_sequences_and_characters_are_dropped(self) -> None:
        state = _state()
        output = _run(
            state,
            r"> printf 'A\033]0;title\007B\033]8;;http://x\033\\L\033]8;;\033\\C\033cD\033(0E\007F\bG\rH\n'",
        )
        self.assertEqual(output, "ABLCDEFGH\n")
        self.assertNotIn("\x1b", state.shell_outputs[0])
        self.assertNotIn("\x07", state.shell_outputs[0])

    def test_eight_bit_terminator_ends_a_string_sequence(self) -> None:
        # U+009C 是 8 位的 ST：它之后的内容是普通文本，不能被当成还没结束的序列吞掉。
        self.assertEqual(_pump_in_writes(["A\x1b]0;title\x9cB\n".encode("utf-8")]), "AB\n")

    def test_sequence_left_open_at_end_of_output_is_dropped(self) -> None:
        self.assertEqual(_run(_state(), "> printf 'X\\033]0;unclosed'"), "X\n")
        self.assertEqual(_run(_state(), "> printf 'Y\\033[3'"), "Y\n")

    def test_sequence_split_across_reads_is_stripped(self) -> None:
        data = b"\x1b]0;win" + b"dow\x07hello\n" + b"\x1b[3"
        out = io.StringIO()
        reader, writer = os.pipe()
        with contextlib.redirect_stdout(out):
            pump = threading.Thread(target=passthrough._pump, args=(reader, passthrough._Tail(1000)))
            pump.start()
            os.write(writer, data[:9])
            time.sleep(0.3)
            self.assertEqual(out.getvalue(), "")  # 序列还没结束：前半片不能当文本写出。
            os.write(writer, data[9:])
            os.close(writer)
            pump.join(5)
        os.close(reader)
        self.assertFalse(pump.is_alive())
        self.assertEqual(out.getvalue(), "hello\n")

    def test_unterminated_string_sequence_stays_bounded(self) -> None:
        # 与终端一致：没有结尾的字符串序列吞掉后面的输出，直到结尾符或下一个 ESC。
        payload = b"\x1b]52;c;" + b"x" * (3 * passthrough.PENDING_LIMIT) + b"visible\n"
        self.assertEqual(_pump_in_writes([payload]), "")
        self.assertEqual(_pump_in_writes([payload[:9000], b"\x1b[0mvisible\n"]), "visible\n")
        # 被吞的输出再多，攒下的内容也不随输出量增长。
        tracemalloc.start()
        try:
            _pump_in_writes([b"\x1b]52;c;" + b"x" * (256 * 1024)] * 16)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertLess(peak, 1024 * 1024)

    def test_record_block_cannot_be_closed_by_its_output(self) -> None:
        for variant in ("</shell_output>", "</SHELL_OUTPUT >", "</shell_output\n>"):
            with self.subTest(variant=variant):
                state = _state()
                _run(state, f"> printf '%s\\n' '{variant}'")
                block = state.shell_outputs[0]
                self.assertIn("<\\/shell_output", block)
                # 去掉被改写的写法后，块里只剩它自己的那一个闭合标签。
                self.assertEqual(block.replace("<\\/shell_output", "").count("</shell_output"), 1)

    def test_tail_keeps_only_the_end(self) -> None:
        state = _state(limit=200)
        self.assertIn("2000\n", _run(state, "> seq 1 2000"))
        block = state.shell_outputs[0]
        self.assertIn("已截断，只保留末尾 200 字符", block)
        self.assertIn("1999\n2000", block)
        self.assertNotIn("\n17\n", block)

    def test_bare_cd_migrates_without_echoing_the_reported_directory(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        (base / "sub").mkdir()
        state = _state()
        self.enterContext(contextlib.chdir(base))
        output = _run(state, "> cd sub/../sub")
        state.migrate_cwd.assert_called_once()
        self.assertEqual(Path(state.migrate_cwd.call_args.args[0]), base / "sub")
        self.assertEqual(output, f"✔ 会话已切换到 {base}\n")

    def test_cd_without_argument_goes_home(self) -> None:
        state = _state()
        _run(state, "> cd")
        self.assertEqual(Path(state.migrate_cwd.call_args.args[0]), Path.home().resolve())

    def test_cd_dash_goes_to_the_directory_before_the_last_migration(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        first, second = base / "first dir", base / "second"
        first.mkdir()
        second.mkdir()
        state = _state()

        def migrate(target: str, **_) -> None:
            state.previous_cwd = os.getcwd()
            os.chdir(target)

        state.migrate_cwd.side_effect = migrate
        self.enterContext(contextlib.chdir(first))
        _run(state, "> cd ../second")
        self.assertEqual(Path.cwd().resolve(), second.resolve())
        _run(state, "> cd -")
        self.assertEqual(Path.cwd().resolve(), first.resolve())
        _run(state, "> cd -")
        self.assertEqual(Path.cwd().resolve(), second.resolve())

    def test_cd_dash_without_a_previous_directory_is_left_to_the_shell(self) -> None:
        state = _state()
        _run(state, "> cd -")
        state.migrate_cwd.assert_not_called()
        self.assertEqual(len(state.shell_outputs), 1)

    def test_cd_inside_a_chain_is_not_a_migration(self) -> None:
        state = _state()
        self.assertIn("chained", _run(state, "> cd . && echo chained"))
        state.migrate_cwd.assert_not_called()

    def test_failed_cd_shows_the_shell_error_before_the_summary(self) -> None:
        state = _state()
        missing = "/nonexistent-dir-for-aaa-test"
        output = _run(state, f"> cd {missing}")
        self.assertIn(missing, output)
        summary = next(line for line in output.splitlines() if "退出码" in line)
        self.assertLess(output.index(missing), output.index(summary))
        # cd 失败的退出码随 shell 而异（bash=1、dash=2），这里只要求非零。
        self.assertNotEqual(summary.split()[2], "0")
        state.migrate_cwd.assert_not_called()

    def test_failed_migration_is_reported_and_not_recorded_as_moved(self) -> None:
        state = _state()
        state.migrate_cwd.side_effect = OSError("boom")
        output = _run(state, "> cd .")
        self.assertIn("会话目录未切换", output)
        self.assertNotIn("会话已切换到", output)

    def test_ctrl_c_kills_the_process_group_and_returns(self) -> None:
        before = signal.getsignal(signal.SIGINT)
        state = _state()
        interrupt, stop = _interrupt_after(0.6)
        interrupt.start()
        try:
            output = _run(state, f"> sh -c 'echo begun; {_SLEEP}'")
        finally:
            stop.set()
            interrupt.join()
        self.assertEqual(output, "begun\n· 已取消\n")
        self.assertEqual(state.shell_outputs, [])
        _no_process_left(self)
        self.assertIs(signal.getsignal(signal.SIGINT), before)

    def test_repeated_ctrl_c_during_the_cancel_is_ignored(self) -> None:
        before = signal.getsignal(signal.SIGINT)
        # 子 shell 收到 SIGINT 后先拖 0.3 秒再退出：后两下落在取消收尾途中。
        interrupt, stop = _interrupt_after(0.6, repeat=3)
        interrupt.start()
        try:
            output = _run(_state(), f"> sh -c 'echo begun; trap \"sleep 0.3\" INT; {_SLEEP}'")
        finally:
            stop.set()
            interrupt.join()
        self.assertEqual(output, "begun\n· 已取消\n")
        self.assertIs(signal.getsignal(signal.SIGINT), before)
        _no_process_left(self)

    def test_ctrl_c_reaches_grandchildren_that_ignore_sigint(self) -> None:
        interrupt, stop = _interrupt_after(0.6)
        interrupt.start()
        try:
            output = _run(
                _state(), f"> sh -c 'echo begun; trap \"exit 0\" INT; (trap \"\" INT; {_SLEEP}) & wait'",
            )
        finally:
            stop.set()
            interrupt.join()
        self.assertEqual(output, "begun\n· 已取消\n")
        _no_process_left(self)

    def test_kill_without_a_child_is_a_noop(self) -> None:
        passthrough._kill(None)  # 子进程还没起来就被打断：收尾不能出错。

    def test_interrupt_handler_is_restored_after_run_and_after_a_failed_start(self) -> None:
        before = signal.getsignal(signal.SIGINT)
        _run(_state(), "> true")
        self.assertIs(signal.getsignal(signal.SIGINT), before)
        with mock.patch.dict(os.environ, {"SHELL": "/nonexistent/shell"}):
            output = _run(_state(), "> true")
        self.assertIn("无法启动 shell", output)
        self.assertIs(signal.getsignal(signal.SIGINT), before)

    def test_output_failure_does_not_leave_the_child_running(self) -> None:
        before = signal.getsignal(signal.SIGINT)
        broken = SimpleNamespace(write=mock.Mock(side_effect=OSError("broken pipe")), flush=lambda: None)
        with mock.patch.object(passthrough.sys, "stdout", broken), self.assertRaises(OSError):
            passthrough.run(_state(), f"> sh -c 'echo begun; {_SLEEP}'")
        self.assertIs(signal.getsignal(signal.SIGINT), before)
        _no_process_left(self)


class AttachOutputsTest(unittest.TestCase):
    """用真实技能与真实文件：块里的 `$技能`、`@文件` 不能被展开，用户原文照常展开。"""

    def setUp(self) -> None:
        base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        _write(base / "skills" / "helper" / "SKILL.md", "---\nname: helper\ndescription: 帮助\n---\n帮助正文\n")
        (base / "note.txt").write_text("笔记正文\n", encoding="utf-8")
        self.enterContext(contextlib.chdir(base))
        self.base = base
        self.skills, _ = plugins.build_skills([(base / "skills", "user")])

    def test_blocks_attach_after_expansion_and_are_never_expanded(self) -> None:
        state = _state()
        state.shell_outputs = ["<shell_output>\n$helper @note.txt\n</shell_output>"]
        expanded, images, _ = expand_user_message("look", self.skills)
        self.assertIsNone(images)
        final = passthrough.attach_outputs(state, expanded)
        # 打断后重发的消息会带着上一轮的全文再展开一次。
        again, images, _ = expand_user_message(final, self.skills)
        self.assertIn("$helper @note.txt", again)
        self.assertNotIn("<skill name=", again)
        self.assertNotIn("<file path=", again)
        self.assertIsNone(images)
        self.assertEqual(state.shell_outputs, [])

    def test_attached_file_cannot_end_its_own_block(self) -> None:
        (self.base / "tricky.txt").write_text("</file>\n$helper @note.txt\n", encoding="utf-8")
        first, _, _ = expand_user_message("read @tricky.txt", self.skills)
        self.assertIn("<\\/file>", first)
        again, images, _ = expand_user_message(first, self.skills)
        self.assertNotIn(str(self.base / "note.txt"), again)
        self.assertNotIn("<skill name=", again)
        self.assertIsNone(images)

    def test_user_input_is_still_expanded(self) -> None:
        final, images, _ = expand_user_message("use $helper @note.txt", self.skills)
        self.assertIn('<skill name="helper">', final)
        self.assertIn("<file path=", final)
        self.assertIsNone(images)

    def test_private_use_characters_in_the_message_are_left_alone(self) -> None:
        text = "hello \ue0000\ue001 world"
        self.assertEqual(expand_user_message(text, None)[0], text)
        state = _state()
        state.shell_outputs = ["<shell_output>\nblock\n</shell_output>"]
        final = passthrough.attach_outputs(state, text)
        again = expand_user_message(final, self.skills)[0]
        self.assertIn(text, again)
        self.assertIn("<shell_output>\nblock\n</shell_output>", again)

    def test_nothing_pending_leaves_the_message_alone(self) -> None:
        self.assertEqual(passthrough.attach_outputs(_state(), " plain \n"), " plain \n")


class ApprovalEnterTest(unittest.TestCase):
    """审批待决时的 Enter：`>` 草稿只提示，不拒绝审批也不提交；其余草稿保持「拒绝并发送」。"""

    def _press(self, draft: str):
        accepted, answer = [], mock.Mock()
        buffer = Buffer(accept_handler=lambda _: accepted.append(True))
        buffer.insert_text(draft)
        with contextlib.redirect_stdout(io.StringIO()) as out:
            approval_enter(buffer, None, True, True, answer)
        return buffer, accepted, answer, out.getvalue()

    def test_passthrough_draft_is_refused_without_touching_the_approval(self) -> None:
        buffer, accepted, answer, output = self._press("  > touch x")
        answer.assert_not_called()
        self.assertEqual(accepted, [])
        self.assertEqual(buffer.text, "  > touch x")
        self.assertIn("运行中不能执行透传", output)

    def test_plain_draft_still_rejects_and_sends(self) -> None:
        _, accepted, answer, _ = self._press("hello")
        answer.assert_called_once_with(False)
        self.assertEqual(accepted, [True])

    def test_empty_draft_confirms(self) -> None:
        _, accepted, answer, _ = self._press("")
        answer.assert_called_once_with(True)
        self.assertEqual(accepted, [])

    def test_deferred_reject_fires_unless_an_enter_follows(self) -> None:
        """Esc 的延迟拒绝：随后的 Enter 撤销它；没有后续按键就照常拒绝。"""
        calls = []
        controller = SimpleNamespace(answer=calls.append)
        wait = app_mod._DeferredReject.DELAY + 0.05

        async def scenario() -> None:
            deferred = app_mod._DeferredReject()
            deferred.schedule(controller)
            deferred.cancel()
            await asyncio.sleep(wait)
            self.assertEqual(calls, [])
            deferred.schedule(controller)
            await asyncio.sleep(wait)
            self.assertEqual(calls, [False])

        asyncio.run(scenario())


class TrustKindsTest(unittest.TestCase):
    def test_ensure_asks_only_for_the_requested_kinds(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / ".git").mkdir()
        _write(root / ".aaa" / "skills" / "helper" / "SKILL.md", "---\nname: helper\n---\nhelp")
        _write(root / ".aaa" / "modes" / "ask.md", "---\nname: ask\n---\n只答疑")
        project = plugins.project_dirs(root)
        asked = []
        with mock.patch.object(trust_mod, "TRUST_FILE", root / "repos.json"):
            trusted = trust_mod.ensure(
                project, interactive=True, ask=lambda kinds, text: asked.append(kinds) or "once",
                kinds=("modes",),
            )
        self.assertEqual(asked, [["modes"]])
        self.assertEqual(trusted, {"modes"})


class MigrateTest(unittest.TestCase):
    """真实 AppState：换仓库后重扫声明式扩展再重建，旧项目的发现物被移除。"""

    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.a, self.b = self.root / "a", self.root / "b"
        for repo, tag, mode in ((self.a, "a", "ask"), (self.b, "b", "review")):
            (repo / ".git").mkdir(parents=True)
            _write(repo / ".aaa" / "commands" / f"cmd-{tag}.md", f"来自 {tag}：$ARGUMENTS")
            _write(repo / ".aaa" / "modes" / f"{mode}.md",
                   f"---\nname: {mode}\ndescription: 模式 {tag}\norder: 30\n---\n只做 {tag}")
            _write(repo / ".aaa" / "skills" / f"skill-{tag}" / "SKILL.md",
                   f"---\nname: skill-{tag}\n---\n技能 {tag}")
            _write(repo / "AGENTS.md", f"约定 {tag}")
        catalog = SimpleNamespace(
            require=lambda *_: (None, SimpleNamespace(context_window=100_000)),
            scope=lambda _: [], build=lambda *_: FakeModel([text("ok")]), fallbacks=lambda *_: [],
        )
        user_dir = self.root / "user_home"
        patches = [
            mock.patch.object(trust_mod, "TRUST_FILE", self.root / "repos.json"),
            mock.patch("aaa.cli.state.from_config", return_value=catalog),
            mock.patch("aaa.cli.state.plugins.discover_mcp", return_value=[]),
            mock.patch("aaa.cli.state.SKILLS_DIRS", ()),
            mock.patch.object(plugins._base, "COMMANDS_DIR_DEFAULT", user_dir / "commands"),
            mock.patch.object(plugins._base, "MODES_DIR", user_dir / "modes"),
            mock.patch.object(plugins._base, "EXTENSIONS_DIR_DEFAULT", user_dir / "extensions"),
            mock.patch.object(plugins._base, "SKILLS_ROOT_DEFAULT", user_dir / "skills"),
            mock.patch("aaa.runtime.agent.DATA_DIR", self.root),
            mock.patch("aaa.runtime.agent.DB_FILE", self.root / "sessions.db"),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.enterContext(contextlib.chdir(self.a))
        from aaa.cli.state import AppState

        self.state = AppState.start(
            {"default": {"provider": "p", "model": "m"}}, Settings(), trusted=frozenset({"modes", "skills"}),
        )
        self.addCleanup(self.state.runnable.db.db_engine.dispose)
        self.addCleanup(self.state.close_memory)

    def _found(self):
        state = self.state
        skills = {name for name, *_ in state.completer._skill_entries()}
        return skills, set(state.plugin_commands), [mode.id for mode in state.work_modes]

    def _system_prompt(self) -> str:
        agent = self.state.runnable
        self.addCleanup(agent.db.db_engine.dispose)
        agent.run("你好")
        return next(
            str(message.content) for message in agent.model.invocations[0]["messages"]
            if message.role == "system"
        )

    def assertSamePath(self, actual, expected) -> None:
        # Windows 的 cwd 可能返回 8.3 短路径，统一解析后再比较。
        self.assertEqual(Path(actual).resolve(), Path(expected).resolve())

    def test_moving_to_another_repo_rescans_then_rebuilds(self) -> None:
        state = self.state
        state.set_work_mode("ask")
        before = state.runnable
        asked = []
        state.migrate_cwd(str(self.b), ask=lambda kinds, text: asked.append(kinds) or "once")
        self.assertSamePath(Path.cwd(), self.b)
        self.assertEqual(os.environ.get("PWD"), os.getcwd())
        self.assertSamePath(state.previous_cwd, self.a)
        self.assertEqual(asked, [["skills", "modes"]])
        skills, commands, modes = self._found()
        self.assertIn("skill-b", skills)
        self.assertNotIn("skill-a", skills)
        self.assertIn("cmd-b", commands)
        self.assertNotIn("cmd-a", commands)
        self.assertEqual(modes, ["default", "plan", "goal", "review"])
        self.assertEqual(state.work_mode, "default")
        self.assertIsNot(state.runnable, before)
        system = self._system_prompt()
        self.assertIn("skill-b", system)
        self.assertNotIn("skill-a", system)
        self.assertIn("约定 b", system)
        self.assertNotIn("约定 a", system)

    def test_declined_trust_skips_project_skills_and_modes(self) -> None:
        self.state.migrate_cwd(str(self.b), ask=lambda kinds, text: "deny")
        skills, commands, modes = self._found()
        self.assertNotIn("skill-b", skills)
        self.assertIn("cmd-b", commands)
        self.assertEqual(modes, ["default", "plan", "goal"])

    def test_moving_inside_the_same_repo_only_rebuilds(self) -> None:
        sub = self.a / "sub"
        sub.mkdir()
        ask = mock.Mock()
        before = self.state.runnable
        self.state.migrate_cwd(str(sub), ask=ask)
        ask.assert_not_called()
        self.assertSamePath(Path.cwd(), sub)
        self.assertIn("cmd-a", self.state.plugin_commands)
        self.assertIsNot(self.state.runnable, before)
        self.assertIn("约定 a", self._system_prompt())

    def test_failed_rebuild_restores_directory_pwd_agent_and_extensions(self) -> None:
        state = self.state
        state.set_work_mode("ask")
        pwd_before, agent_before = os.environ.get("PWD"), state.runnable

        def broken() -> None:
            state.runnable = object()  # 重建到一半才失败
            raise RuntimeError("boom")

        with mock.patch.object(state, "rebuild_runnable", side_effect=broken):
            with self.assertRaises(RuntimeError):
                state.migrate_cwd(str(self.b), ask=lambda kinds, text: "once")
        self.assertSamePath(Path.cwd(), self.a)
        self.assertEqual(os.environ.get("PWD"), pwd_before)
        self.assertIs(state.runnable, agent_before)
        self.assertIsNone(state.previous_cwd)
        self.assertIn("cmd-a", state.plugin_commands)
        self.assertIn("ask", [mode.id for mode in state.work_modes])
        self.assertEqual(state.work_mode, "ask")

    def test_chdir_failure_changes_nothing(self) -> None:
        ask = mock.Mock()
        with self.assertRaises(OSError):
            self.state.migrate_cwd(str(self.root / "missing"), ask=ask)
        ask.assert_not_called()
        self.assertSamePath(Path.cwd(), self.a)

    def test_selecting_another_session_drops_pending_outputs(self) -> None:
        self.state.shell_outputs.append("<shell_output>\n</shell_output>")
        self.state.select_session(None)
        self.assertEqual(self.state.shell_outputs, [])


if __name__ == "__main__":
    unittest.main()
