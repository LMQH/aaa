"""系统提示词装配：工具指引只随实际装配的工具出现，顺序固定。"""

import os
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch

from aaa import plugins
from aaa.runtime import prompt as prompt_mod

READ_ONLY = ("read_file", "list_files", "grep", "todo_add", "todo_start", "todo_done", "todo_list")
WRITE = READ_ONLY + ("write_file", "edit_file", "move_file", "run_shell_command", "job_output", "job_kill")
FULL = WRITE + ("delete_file",)
DELEGATION = ("list_delegations", "register_delegation", "delegate_task", "save_delegation")
GUIDED = {
    "read_file", "list_files", "grep", "write_file", "edit_file", "move_file", "delete_file",
    "todo_add", "todo_start", "todo_done", "todo_list",
    "list_delegations", "delegate_task", "save_delegation",
}


def bullets(text):
    """正文里以工具名开头的条目所对应的工具名。"""
    return {line.split("`")[1] for line in text.split("\n") if line.startswith("- `")} & GUIDED


class PromptAssemblyTests(unittest.TestCase):
    def test_read_only_has_no_write_shell_or_delegation_guidance(self):
        text = prompt_mod.instructions_for("read-only", READ_ONLY)
        self.assertTrue(bullets(text) & {"read_file", "list_files", "grep"})
        self.assertFalse(bullets(text) & {"write_file", "edit_file", "move_file", "delete_file"})
        for absent in ("run_shell_command", "job_output", "delegate_task"):
            self.assertNotIn(f"`{absent}`", text)

    def test_full_access_brings_delete_guidance(self):
        text = prompt_mod.instructions_for("danger-full-access", FULL)
        self.assertIn("`delete_file`", text)
        self.assertIn("<permission_mode>danger-full-access</permission_mode>", text)

    def test_sections_follow_assembled_tools(self):
        text = prompt_mod.instructions_for("workspace-write", WRITE + DELEGATION)
        self.assertEqual(
            bullets(text),
            {"read_file", "list_files", "grep", "write_file", "edit_file", "move_file",
             "todo_add", "todo_start", "todo_done", "todo_list", "list_delegations",
             "delegate_task", "save_delegation"},
        )
        self.assertNotIn("`delete_file`", text)
        self.assertIn("`run_shell_command`", text)
        self.assertIn("`job_output`", text)

    def test_one_file_tool_still_brings_only_its_own_bullet(self):
        text = prompt_mod.instructions_for("workspace-write", ("write_file",))
        self.assertEqual(bullets(text), {"write_file"})

    def test_order_is_stable(self):
        text = prompt_mod.instructions_for(
            "workspace-write", WRITE + DELEGATION, "<project_instructions>规则</project_instructions>"
        )
        positions = [
            text.index("<project_instructions>规则</project_instructions>"),
            text.index("<cwd>"),
            text.index("<permission_mode>"),
            text.index("`run_shell_command`"),
            text.index("`write_file`"),
            text.index("`job_output`"),
            text.index("`todo_add`"),
            text.index("`delegate_task`"),
        ]
        self.assertEqual(positions, sorted(positions))
        self.assertEqual(positions[0], positions[1] - len("<project_instructions>规则</project_instructions>\n\n"))

    def test_cwd_is_the_working_directory(self):
        text = prompt_mod.instructions_for("read-only", READ_ONLY)
        self.assertIn(f"<cwd>{os.getcwd()}</cwd>", text)

    def test_plain_project_injects_parent_instructions_without_changing_cwd(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / "AGENTS.md").write_text("只整理会议资料。", encoding="utf-8")
            sub = root / "sub"
            sub.mkdir()
            with chdir(sub):
                self.assertEqual(plugins.project_root(), root)
                guidance = prompt_mod.project_instructions(500)
                self.assertIn("只整理会议资料。", guidance)
                for compact in (False, True):
                    text = prompt_mod.instructions_for(
                        "workspace-write", WRITE, guidance,
                        work_mode="plan", work_mode_prompt=prompt_mod._builtin("plan-mode.md"),
                        compact=compact,
                    )
                    self.assertIn("通用助手", text)
                    self.assertIn("代码", text)
                    self.assertIn("<proposed_plan>", text)
                    self.assertIn("严禁", text)
                    self.assertIn(f"<cwd>{sub}</cwd>", text)
                    for term in ("当前仓库", "编程助手", "git status", "git diff", ".git"):
                        self.assertNotIn(term, text)

    def test_nearest_plain_marker_and_git_worktree_precedence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            nested = root / "notes"
            child = nested / "sub"
            child.mkdir(parents=True)
            (root / "AGENTS.md").touch()
            (nested / ".aaa").mkdir()
            self.assertEqual(plugins.project_root(child), nested)
            self.assertIsNone(plugins.git_project_root(child))

            (root / ".git").write_text("gitdir: /fixture/worktrees/notes\n", encoding="utf-8")
            self.assertEqual(plugins.git_project_root(child), root)
            self.assertEqual(plugins.project_root(child), root)

    def test_home_projects_are_never_implicitly_discovered(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            home = root / "home"
            child = home / "sub"
            child.mkdir(parents=True)
            (root / ".git").mkdir()
            (home / ".aaa").mkdir()
            (home / "AGENTS.md").touch()
            with patch.object(Path, "home", return_value=home):
                self.assertIsNone(plugins.project_dirs(home))
                self.assertIsNone(plugins.git_project_root(child))
                self.assertEqual(plugins.project_root(child), child)
                with chdir(child):
                    self.assertEqual(prompt_mod.project_instructions(500), "")

    def test_unreadable_plain_marker_falls_back_to_current_folder(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            sub = root / "sub"
            sub.mkdir()
            (root / "AGENTS.md").touch()
            with patch.object(plugins._base.os, "access", return_value=False):
                self.assertEqual(plugins.project_root(sub), sub)

    @patch.object(prompt_mod, "SYSTEM_PROMPT_FILE")
    def test_user_system_file_replaces_only_the_base(self, system_file):
        system_file.read_text.return_value = "自定义基础指令\n"
        text = prompt_mod.instructions_for("read-only", READ_ONLY)
        self.assertTrue(text.startswith("自定义基础指令"))
        self.assertIn("<permission_mode>read-only</permission_mode>", text)
        self.assertIn("`read_file`", text)


if __name__ == "__main__":
    unittest.main()
