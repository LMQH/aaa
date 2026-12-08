"""工具的作用范围：统一工具面、读语义放开、检索大目录剪枝与进程内写边界校验。"""

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from aaa.boundary.policy import MODE_FULL, MODE_READ, MODE_WRITE, sandbox_policy
from aaa.config.settings import Settings
from aaa.runtime.agent import tools_for_policy
from aaa.tools.builtin import files as files_mod

TOKEN = "NEEDLE_TOKEN_7f3a"


class ToolScopeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=Path.cwd())
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "ws"
        self.root.mkdir()
        previous = Path.cwd()
        os.chdir(self.root)
        self.addCleanup(os.chdir, previous)
        (self.root / "app.py").write_text(f"{TOKEN} = 1\nsecond line\nthird line\n", encoding="utf-8")
        (self.root / "notes.txt").write_text(f"{TOKEN} in notes\n", encoding="utf-8")
        (self.root / ".env").write_text(f"{TOKEN}=secret\n", encoding="utf-8")
        (self.root / ".env.example").write_text(f"{TOKEN}=placeholder\n", encoding="utf-8")
        (self.root / "node_modules").mkdir()
        (self.root / "node_modules" / "dep.js").write_text(f"const {TOKEN} = 1;\n", encoding="utf-8")
        (self.root / "sub").mkdir()
        (self.root / "sub" / "deep.py").write_text(f"{TOKEN} deep\n", encoding="utf-8")

    def tools(self, mode):
        found = {}
        for tool in tools_for_policy(sandbox_policy(mode, self.root), Settings(), cwd=self.root):
            for name in getattr(tool, "functions", None) or {}:
                found[name] = getattr(tool, name)
        return found

    def test_shell_runs_in_launch_directory_in_every_mode(self):
        command = ["cmd", "/c", "cd"] if os.name == "nt" else ["pwd"]
        for mode in (MODE_READ, MODE_WRITE, MODE_FULL):
            with self.subTest(mode=mode):
                out = self.tools(mode)["run_shell_command"](command).strip()
                if os.name == "nt" and mode != MODE_FULL:
                    # Windows OS 沙箱为后置专项，受限模式无逐条批准时显式拒绝。
                    self.assertIn("沙箱不可用", out)
                    continue
                self.assertTrue(Path(out).samefile(self.root), out)

    def test_relative_paths_resolve_against_launch_directory_in_full_access(self):
        tools = self.tools(MODE_FULL)
        self.assertIn(TOKEN, tools["read_file"](path="app.py"))
        listing = tools["list_files"]()
        self.assertIn("app.py", listing)
        self.assertIn("notes.txt", listing)

    def test_full_access_reads_and_writes_git_and_sensitive_files(self):
        (self.root / ".git").mkdir()
        (self.root / ".git" / "config").write_text("orig\n", encoding="utf-8")
        tools = self.tools(MODE_FULL)
        self.assertIn("orig", tools["read_file"](path=".git/config"))
        written = tools["write_file"](path=".git/config", content="hacked\n")
        self.assertFalse(written.startswith("Error"), written)
        self.assertEqual("hacked\n", (self.root / ".git" / "config").read_text(encoding="utf-8"))

    def test_grep_prunes_large_dirs_while_allowing_env_read(self):
        for mode in (MODE_READ, MODE_FULL):
            with self.subTest(mode=mode):
                grep = self.tools(mode)["grep"]
                out = grep(TOKEN)
                self.assertIn("app.py:1:", out)
                self.assertIn("notes.txt:1:", out)
                self.assertIn(".env:1:", out)
                self.assertIn(".env.example:1:", out)
                self.assertNotIn("node_modules", out)
                direct = grep(TOKEN, path=".env")
                self.assertIn(".env:1:", direct)

    def test_grep_context_include_case_and_limit(self):
        grep = self.tools(MODE_READ)["grep"]
        self.assertEqual(
            grep("second", context=1).split("\n"),
            [f"app.py-1-{TOKEN} = 1", "app.py:2:second line", "app.py-3-third line"],
        )
        self.assertEqual(grep(TOKEN, include="*.txt").split("\n"), [f"notes.txt:1:{TOKEN} in notes"])
        self.assertEqual(grep("needle_token"), "No matches found for pattern: needle_token")
        self.assertIn("app.py:1:", grep("needle_token", ignore_case=True))
        self.assertEqual(grep(TOKEN, limit=5).count("\n"), 4)  # 恰好等于上限：不加提示
        limited = grep(TOKEN, limit=3).split("\n")
        self.assertEqual(len(limited), 4)
        self.assertEqual(limited[-1], "[Results limited to 3 matches]")

    def test_grep_ignores_binary_files(self):
        (self.root / "blob.bin").write_bytes(b"\x00\x01" + TOKEN.encode() + b"\x00")
        self.assertNotIn("blob.bin", self.tools(MODE_READ)["grep"](TOKEN))

    def test_grep_deadline_stops_the_walk(self):
        for index in range(20):
            (self.root / f"d{index}").mkdir()
            (self.root / f"d{index}" / "f.py").write_text(f"{TOKEN} = {index}\n", encoding="utf-8")
        visited = []
        real_walk = os.walk

        def counting_walk(top):
            for item in real_walk(top):
                visited.append(item[0])
                yield item

        with mock.patch.object(os, "walk", counting_walk):
            with mock.patch.object(files_mod, "GREP_TIMEOUT_SECONDS", -1):
                out = self.tools(MODE_READ)["grep"](TOKEN)
        self.assertLessEqual(len(visited), 1)
        self.assertIn("[Search stopped", out)

    def test_find_matches_by_glob_and_prunes_large_dirs(self):
        for mode in (MODE_READ, MODE_WRITE, MODE_FULL):
            tools = self.tools(mode)
            self.assertIn("find", tools)
            out = tools["find"]("*.py")
            self.assertEqual(out.splitlines(), ["app.py"])
        deep = tools["find"]("**/*.py", path="sub")
        self.assertEqual(deep.splitlines(), ["sub/deep.py"])

        all_top = {line.rstrip("/") for line in self.tools(MODE_READ)["find"]("*").splitlines()}
        self.assertIn("app.py", all_top)
        self.assertIn(".env", all_top)
        self.assertIn(".env.example", all_top)
        self.assertNotIn("node_modules", all_top)

    def test_file_tools_read_outside_and_enforce_write_boundary(self):
        outside = self.root.parent / "outside"
        outside.mkdir()
        (outside / "hosts.txt").write_text("localhost\n", encoding="utf-8")
        (self.root / ".git").mkdir()
        (self.root / ".git" / "config").write_text("[core]\n", encoding="utf-8")
        (self.root / "server.pem").write_text("KEY\n", encoding="utf-8")

        tools = self.tools(MODE_WRITE)
        # 读语义放开：区外、.env、.pem、.git 均可读
        self.assertIn("localhost", tools["read_file"](path=str(outside / "hosts.txt")))
        self.assertIn("KEY", tools["read_file"](path="server.pem"))
        self.assertIn("[core]", tools["read_file"](path=".git/config"))
        self.assertIn("localhost", tools["grep"]("localhost", path=str(outside)))
        self.assertTrue(tools["find"]("*.txt", path=str(outside)).strip().endswith("hosts.txt"))

        # 写边界严格强制：写区外与写 .git 被进程内策略拦下
        self.assertTrue(tools["write_file"](path=str(outside / "hosts.txt"), content="x").startswith("Error:"))
        self.assertTrue(tools["write_file"](path=".git/config", content="x").startswith("Error:"))
        self.assertEqual((outside / "hosts.txt").read_text(encoding="utf-8"), "localhost\n")
        self.assertEqual((self.root / ".git" / "config").read_text(encoding="utf-8"), "[core]\n")

    def test_listed_paths_read_back_in_full_access(self):
        tools = self.tools(MODE_FULL)
        files = json.loads(tools["list_files"](recursive=True))["files"]
        paths = sorted(entry["path"] for entry in files if entry["type"] == "file")
        for expected in (".env", ".env.example", "app.py", "notes.txt", "sub/deep.py"):
            self.assertIn(expected, paths)
            self.assertIn(TOKEN, tools["read_file"](path=expected))
        outside = Path(tempfile.mkdtemp(prefix="aaa-outside-"))
        self.addCleanup(shutil.rmtree, outside, ignore_errors=True)
        (outside / "hosts").write_text("localhost\n", encoding="utf-8")
        listing = json.loads(tools["list_files"](str(outside)))["files"]
        target = next(entry["path"] for entry in listing if entry["path"].endswith("hosts"))
        self.assertIn("localhost", tools["read_file"](path=target))


if __name__ == "__main__":
    unittest.main()
