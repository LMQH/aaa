"""粘贴处理：纯逻辑、临时文件、标签整块编辑与历史展开。"""

import os
import stat
import tempfile
import unittest
from pathlib import Path

from prompt_toolkit.buffer import Buffer

from aaa.cli import paste as paste_mod
from aaa.cli.app import PasteAwareFileHistory, PasteBufferGuard


class PasteLogicTests(unittest.TestCase):
    def test_normalize_and_thresholds(self) -> None:
        text = paste_mod.normalize_paste("a\r\nb\rc")
        self.assertEqual(text, "a\nb\nc")
        self.assertEqual(paste_mod.paste_stats(text)[:2], (3, 5))
        self.assertTrue(paste_mod.is_large_paste("a\nb", 2, 100))
        self.assertTrue(paste_mod.is_large_paste("x" * 100, 200, 100))
        self.assertFalse(paste_mod.is_large_paste("abc", 2, 100))

    def test_labels_and_expansion_preserve_position(self) -> None:
        label = paste_mod.fold_label(2)
        text = f"分析前{label}分析后"
        tag = paste_mod.PasteTag(3, 3 + len(label), "fold", 2, 11, "隐含\n正文", label)
        submission = paste_mod.submission(text, [tag])
        self.assertTrue(submission.had_tags)
        self.assertEqual(submission.clean_text.strip(), "分析前 分析后")
        self.assertEqual(submission.expanded_text, "分析前隐含\n正文分析后")

    def test_file_tag_expands_to_reference(self) -> None:
        label = paste_mod.file_label(2)
        text = f"看{label}这个"
        tag = paste_mod.PasteTag(1, 1 + len(label), "file", 2, 20, "/tmp/paste-1.txt", label)
        submission = paste_mod.submission(text, [tag])
        self.assertEqual(submission.clean_text.strip(), "看 这个")
        self.assertIn("/tmp/paste-1.txt", submission.expanded_text)
        self.assertIn("2 行", submission.expanded_text)
        self.assertNotIn(label, submission.expanded_text)

    def test_clean_content_starting_with_command_markers_stays_message(self) -> None:
        label = paste_mod.fold_label(1)
        text = label
        tag = paste_mod.PasteTag(0, len(label), "fold", 1, 10, "> rm -rf /", label)
        submission = paste_mod.submission(text, [tag])
        self.assertEqual(submission.clean_text.strip(), "")
        self.assertEqual(submission.expanded_text, "> rm -rf /")

    def test_clamp_cursor_and_snap_range(self) -> None:
        tag = paste_mod.PasteTag(2, 6, "fold", 1, 3, "abc", "标签")
        self.assertEqual(paste_mod.clamp_cursor(4, 3, [tag]), 6)
        self.assertEqual(paste_mod.clamp_cursor(4, 5, [tag]), 2)
        self.assertEqual(paste_mod.snap_range(1, 3, [tag]), (1, 6))
        self.assertEqual(paste_mod.snap_range(6, 8, [tag]), (6, 8))

    def test_sync_tags_shifts_and_drops_whole_tag_deletion(self) -> None:
        tag = paste_mod.PasteTag(3, 7, "fold", 1, 3, "abc", "标签")
        shifted = paste_mod.sync_tags("ab标签cd", "abcdef标签cd", [tag])
        self.assertEqual([(t.start, t.end) for t in shifted], [(7, 11)])
        deleted = paste_mod.sync_tags("ab标签cd", "abcd", [tag])
        self.assertEqual(deleted, [])


class TempPasteFilesTests(unittest.TestCase):
    def test_save_permissions_and_cleanup(self) -> None:
        files = paste_mod.TempPasteFiles(prefix="aaa-paste-test-")
        self.assertIsNone(files.directory)
        path = files.save("hello\nworld")
        self.assertTrue(path.is_file())
        self.assertEqual(path.read_text(encoding="utf-8"), "hello\nworld")
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        directory = files.directory
        files.cleanup()
        self.assertFalse(directory.exists())
        self.assertIsNone(files.directory)


class PasteBufferGuardTests(unittest.TestCase):
    def _guard(self):
        buffer = Buffer(multiline=True)
        return buffer, PasteBufferGuard(buffer)

    def test_fold_tag_moves_as_unit_and_restores_in_place(self) -> None:
        buffer, guard = self._guard()
        buffer.text = "帮我分析 并判断"
        buffer.cursor_position = 5
        guard.insert_fold("第一行\n第二行", 2, 11)
        self.assertEqual(buffer.text, "帮我分析 〔粘贴 2 行〕并判断")
        self.assertEqual(buffer.cursor_position, 5 + len("〔粘贴 2 行〕"))
        start, end = guard.tags[0].start, guard.tags[0].end
        # 光标进入标签内部时按方向退到边缘。
        buffer.cursor_position = start + 2
        self.assertEqual(buffer.cursor_position, start)
        buffer.cursor_position = end
        buffer.cursor_position = start
        buffer.cursor_position = start + 2
        self.assertEqual(buffer.cursor_position, end)
        submission = guard.submission()
        self.assertEqual(submission.expanded_text, "帮我分析 第一行\n第二行并判断")

    def test_backspace_and_delete_remove_whole_tag(self) -> None:
        buffer, guard = self._guard()
        buffer.text = "ab"
        buffer.cursor_position = 1
        guard.insert_fold("PAYLOAD", 1, 7)
        buffer.cursor_position = guard.tags[0].end
        self.assertEqual(buffer.delete_before_cursor(1), "〔粘贴 1 行〕")
        self.assertEqual(buffer.text, "ab")
        self.assertEqual(guard.tags, [])

        buffer, guard = self._guard()
        buffer.text = "ab"
        buffer.cursor_position = 1
        guard.insert_fold("PAYLOAD", 1, 7)
        buffer.cursor_position = guard.tags[0].start
        self.assertEqual(buffer.delete(1), "〔粘贴 1 行〕")
        self.assertEqual(buffer.text, "ab")
        self.assertEqual(guard.tags, [])

    def test_backspace_before_tag_deletes_only_previous_char(self) -> None:
        buffer, guard = self._guard()
        buffer.text = "ab"
        buffer.cursor_position = 1
        guard.insert_fold("PAYLOAD", 1, 7)
        buffer.cursor_position = guard.tags[0].start
        self.assertEqual(buffer.delete_before_cursor(1), "a")
        self.assertEqual(buffer.text, "〔粘贴 1 行〕b")
        self.assertEqual([(t.start, t.end) for t in guard.tags], [(0, 8)])

    def test_multiple_tags_stay_independent(self) -> None:
        buffer, guard = self._guard()
        buffer.text = ""
        guard.insert_fold("A" * 3, 1, 3)
        buffer.insert_text(" 与 ")
        guard.insert_fold("B" * 4, 1, 4)
        self.assertEqual(len(guard.tags), 2)
        submission = guard.submission()
        self.assertEqual(submission.expanded_text, "AAA 与 BBBB")
        # 删除中间标签，只丢它自己的内容。
        buffer.cursor_position = guard.tags[1].end
        buffer.delete_before_cursor(1)
        self.assertEqual([t.payload for t in guard.tags], ["AAA"])

    def test_selection_includes_whole_tag(self) -> None:
        buffer, guard = self._guard()
        buffer.text = "ab"
        buffer.cursor_position = 1
        guard.insert_fold("PAYLOAD", 1, 7)
        buffer.cursor_position = 0
        buffer.start_selection()
        buffer.cursor_position = guard.tags[0].start + 2
        self.assertEqual(buffer.cursor_position, guard.tags[0].end)
        data = buffer.cut_selection()
        self.assertEqual(data.text, "a〔粘贴 1 行〕")
        self.assertEqual(buffer.text, "b")
        self.assertEqual(guard.tags, [])

    def test_adjacent_same_label_deletion_keeps_correct_payload(self) -> None:
        buffer, guard = self._guard()
        buffer.text = ""
        guard.insert_fold("first", 10, 5)
        guard.insert_fold("second", 10, 6)
        self.assertEqual(buffer.text, "〔粘贴 10 行〕〔粘贴 10 行〕")
        buffer.cursor_position = guard.tags[0].end
        self.assertEqual(buffer.delete_before_cursor(1), "〔粘贴 10 行〕")
        self.assertEqual(guard.submission().expanded_text, "second")

        buffer, guard = self._guard()
        buffer.text = ""
        guard.insert_fold("first", 10, 5)
        guard.insert_fold("second", 10, 6)
        buffer.cursor_position = guard.tags[0].start
        self.assertEqual(buffer.delete(1), "〔粘贴 10 行〕")
        self.assertEqual(guard.submission().expanded_text, "second")

    def test_undo_and_redo_restore_tag_payload(self) -> None:
        buffer, guard = self._guard()
        buffer.text = ""
        guard.insert_fold("PAYLOAD", 1, 7)
        buffer.save_to_undo_stack()
        buffer.cursor_position = guard.tags[0].end
        buffer.delete_before_cursor(1)
        self.assertEqual(buffer.text, "")
        buffer.undo()
        self.assertEqual(buffer.text, "〔粘贴 1 行〕")
        self.assertEqual(guard.submission().expanded_text, "PAYLOAD")
        buffer.redo()
        self.assertEqual(buffer.text, "")
        self.assertEqual(guard.submission().expanded_text, "")

    def test_history_navigation_restores_draft_tags(self) -> None:
        buffer, guard = self._guard()
        # 模拟 prompt_toolkit 异步历史载入：前插旧条目并抬升当前草稿索引。
        buffer._working_lines.appendleft("older")
        buffer.working_index = 1
        guard.insert_fold("PAYLOAD", 10, 7)
        buffer.history_backward()
        self.assertEqual(buffer.text, "older")
        self.assertEqual(guard.tags, [])
        buffer.history_forward()
        self.assertEqual(buffer.text, "〔粘贴 10 行〕")
        self.assertEqual(guard.submission().expanded_text, "PAYLOAD")

    def test_same_text_history_entry_does_not_inherit_draft_tags(self) -> None:
        buffer, guard = self._guard()
        literal = "〔粘贴 10 行〕"
        buffer._working_lines.appendleft(literal)
        buffer.working_index = 1
        guard.insert_fold("PAYLOAD", 10, 7)
        self.assertEqual(buffer.text, literal)
        buffer.history_backward()
        self.assertEqual(buffer.text, literal)
        self.assertEqual(guard.tags, [])
        submission = guard.submission()
        self.assertFalse(submission.had_tags)
        self.assertEqual(submission.expanded_text, literal)

    def test_plain_message_marker_is_string_compatible(self) -> None:
        marked = paste_mod.PlainMessage("> echo hi")
        self.assertTrue(getattr(marked, "plain_message", False))
        self.assertEqual(marked, "> echo hi")
        self.assertIsInstance(marked, str)

    def test_file_tag_expands_to_reference(self) -> None:
        buffer, guard = self._guard()
        buffer.text = "x"
        buffer.cursor_position = 1
        guard.insert_file("/tmp/paste-7.txt", 4, 40)
        submission = guard.submission()
        self.assertIn("/tmp/paste-7.txt", submission.expanded_text)
        self.assertIn("4 行", submission.expanded_text)
        self.assertEqual(submission.clean_text.strip(), "x")

    def test_pasted_reference_is_atomic_for_backspace_and_delete(self) -> None:
        buffer, guard = self._guard()
        buffer.text = "看 "
        buffer.cursor_position = len(buffer.text)
        guard.insert_ref("@notes.md")
        self.assertEqual(buffer.text, "看 @notes.md")
        self.assertEqual(guard.refs, [paste_mod.TextSpan(2, 11)])
        submission = guard.submission()
        self.assertFalse(submission.had_tags)
        self.assertEqual(submission.clean_text, "看 @notes.md")
        self.assertEqual(submission.expanded_text, "看 @notes.md")
        self.assertEqual(buffer.delete_before_cursor(1), "@notes.md")
        self.assertEqual(buffer.text, "看 ")
        self.assertEqual(guard.refs, [])

        buffer, guard = self._guard()
        buffer.text = "看 "
        buffer.cursor_position = len(buffer.text)
        guard.insert_ref("@notes.md")
        buffer.cursor_position = 2
        self.assertEqual(buffer.delete(1), "@notes.md")
        self.assertEqual(buffer.text, "看 ")
        self.assertEqual(guard.refs, [])

    def test_selection_includes_whole_pasted_reference(self) -> None:
        buffer, guard = self._guard()
        guard.insert_ref("@a.txt")
        buffer.insert_text("x")
        self.assertEqual(buffer.text, "@a.txtx")
        buffer.cursor_position = 0
        buffer.start_selection()
        buffer.cursor_position = 2
        data = buffer.cut_selection()
        self.assertEqual(data.text, "@a.txt")
        self.assertEqual(buffer.text, "x")
        self.assertEqual(guard.refs, [])

    def test_pasted_reference_undo_redo_and_history(self) -> None:
        buffer, guard = self._guard()
        guard.insert_ref("@a.txt")
        buffer.save_to_undo_stack()
        buffer.cursor_position = len(buffer.text)
        buffer.delete_before_cursor(1)
        self.assertEqual(buffer.text, "")
        buffer.undo()
        self.assertEqual(buffer.text, "@a.txt")
        self.assertEqual(len(guard.refs), 1)
        buffer.cursor_position = len(buffer.text)
        self.assertEqual(buffer.delete_before_cursor(1), "@a.txt")
        self.assertEqual(guard.refs, [])

        buffer, guard = self._guard()
        buffer._working_lines.appendleft("older")
        buffer.working_index = 1
        guard.insert_ref("@a.txt")
        buffer.history_backward()
        self.assertEqual(buffer.text, "older")
        self.assertEqual(guard.refs, [])
        buffer.history_forward()
        self.assertEqual(buffer.text, "@a.txt")
        self.assertEqual(len(guard.refs), 1)
        buffer.cursor_position = len(buffer.text)
        self.assertEqual(buffer.delete_before_cursor(1), "@a.txt")

    def test_editing_inside_pasted_reference_drops_atomicity(self) -> None:
        buffer, guard = self._guard()
        buffer.text = "ab"
        buffer.cursor_position = 1
        guard.insert_ref("@path")
        self.assertEqual(buffer.text, "a@pathb")
        self.assertEqual(len(guard.refs), 1)
        buffer.text = "a@paXthb"
        self.assertEqual(guard.refs, [])
        buffer.cursor_position = len(buffer.text)
        self.assertEqual(buffer.delete_before_cursor(1), "b")

    def test_history_stores_expanded_text(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "history"
            submission = paste_mod.submission(
                "问〔粘贴 1 行〕",
                [paste_mod.PasteTag(1, 1 + len("〔粘贴 1 行〕"), "fold", 1, 3, "答案", "〔粘贴 1 行〕")],
            )
            accepted = {"value": submission}
            history = PasteAwareFileHistory(
                str(path),
                lambda string: accepted["value"].expanded_text
                if accepted["value"] and accepted["value"].raw_text == string else string,
            )
            history.append_string(submission.raw_text)
            history.append_string("普通消息")
            self.assertEqual(history.get_strings(), ["问答案", "普通消息"])
            self.assertIn("+问答案", path.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
