"""输入键位的可观察行为：Shift+Enter 只换行，Enter 只提交一次。"""

import os
import unittest

from prompt_toolkit.buffer import Buffer

from aaa.cli.app import enter_action, idle_editor_hint
from aaa.cli.key_input import SHIFT_ENTER_SEQUENCES, is_shift_enter


class EnterActionTest(unittest.TestCase):
    def _buffer(self, accepted):
        return Buffer(
            accept_handler=lambda buffer: accepted.append(buffer.text) or True,
            multiline=False,
        )

    def test_shift_enter_inserts_newline_without_accepting(self) -> None:
        accepted = []
        buffer = self._buffer(accepted)
        for sequence in SHIFT_ENTER_SEQUENCES:
            self.assertTrue(is_shift_enter(sequence), sequence)
            buffer.text = "a"
            buffer.cursor_position = len(buffer.text)
            enter_action(buffer, sequence)
            self.assertEqual(buffer.text, "a\n", sequence)
        self.assertEqual(accepted, [])

    def test_plain_enter_accepts_once(self) -> None:
        accepted = []
        buffer = self._buffer(accepted)
        buffer.text = "hello"
        enter_action(buffer, "\r")
        self.assertEqual(accepted, ["hello"])
        self.assertFalse(is_shift_enter("\r"))
        self.assertFalse(is_shift_enter(None))

    def test_idle_editor_hint_includes_ctrl_j_under_ssh_or_unknown(self) -> None:
        self.assertIn("Ctrl+J 换行", idle_editor_hint({"SSH_TTY": "/dev/pts/0", "TERM_PROGRAM": "iTerm.app"}))
        self.assertIn("Ctrl+J 换行", idle_editor_hint({"TMUX": "/tmp/tmux,1,0", "TERM": "tmux-256color"}))
        self.assertIn("Ctrl+J 换行", idle_editor_hint({"TERM": "xterm-256color"}))
        if os.name != "nt":
            self.assertEqual(idle_editor_hint({"TERM_PROGRAM": "iTerm.app"}), "输入 / 查看常用操作")


if __name__ == "__main__":
    unittest.main()
