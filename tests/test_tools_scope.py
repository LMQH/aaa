"""工具的作用范围：命令与相对路径都以启动目录为准，grep 不越过文件工具的排除规则。"""

import json
import os
import re
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from aaa.boundary.policy import MODE_FULL, MODE_READ, MODE_WRITE
from aaa.config.settings import Settings
from aaa.runtime.agent import tools_for_mode
from aaa.tools.builtin import files as files_mod

TOKEN = "NEEDLE_TOKEN_7f3a"


class ToolScopeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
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
        for tool in tools_for_mode(mode, Settings()):
            for name in getattr(tool, "functions", None) or {}:
                found[name] = getattr(tool, name)
        return found

    def test_shell_runs_in_launch_directory_in_every_mode(self):
        # Windows 上 `pwd` 可能落到 Git Bash 的 POSIX 实现；用 cmd 的内建命令取原生工作目录。
        command = ["cmd", "/c", "cd"] if os.name == "nt" else ["pwd"]
        for mode in (MODE_WRITE, MODE_FULL):
            with self.subTest(mode=mode):
                out = self.tools(mode)["run_shell_command"](command).strip()
                self.assertTrue(Path(out).samefile(self.root), out)

    def test_relative_paths_resolve_against_launch_directory_in_full_access(self):
        tools = self.tools(MODE_FULL)
        self.assertIn(TOKEN, tools["read_file"](path="app.py"))
        listing = tools["list_files"]()
        self.assertIn("app.py", listing)
        self.assertIn("notes.txt", listing)

    def test_full_access_reaches_workspace_top_readonly_subdirs(self):
        # 完全访问档不该比 workspace-write 更严：工作区顶层的只读子目录可读可写；嵌套的照常排除。
        (self.root / ".git").mkdir()
        (self.root / ".git" / "config").write_text("orig\n", encoding="utf-8")
        (self.root / "sub" / ".git").mkdir()
        (self.root / "sub" / ".git" / "inner").write_text("inner\n", encoding="utf-8")
        tools = self.tools(MODE_FULL)
        self.assertIn("orig", tools["read_file"](path=".git/config"))
        written = tools["write_file"](path=".git/config", content="hacked\n")
        self.assertFalse(written.startswith("Error"), written)
        self.assertEqual("hacked\n", (self.root / ".git" / "config").read_text(encoding="utf-8"))
        nested = tools["read_file"](path="sub/.git/inner")
        self.assertTrue(nested.startswith("Error:"), nested)

    def test_grep_skips_excluded_paths_in_every_mode(self):
        for mode in (MODE_READ, MODE_FULL):
            with self.subTest(mode=mode):
                grep = self.tools(mode)["grep"]
                out = grep(TOKEN)
                self.assertIn("app.py:1:", out)
                self.assertIn("notes.txt:1:", out)
                self.assertIn(".env.example:1:", out)  # 豁免项照常可搜
                self.assertIsNone(re.search(r"(?m)^\.env:", out))
                self.assertNotIn("node_modules", out)
                refused = grep(TOKEN, path=".env")
                self.assertTrue(refused.startswith("Error:"), refused)
                self.assertIn("excluded", refused)

    def test_grep_stays_inside_the_file_root(self):
        grep = self.tools(MODE_READ)["grep"]
        self.assertTrue(grep(TOKEN, path="/etc").startswith("Error:"))

    def test_grep_context_include_case_and_limit(self):
        grep = self.tools(MODE_READ)["grep"]
        self.assertEqual(
            grep("second", context=1).split("\n"),
            [f"app.py-1-{TOKEN} = 1", "app.py:2:second line", "app.py-3-third line"],
        )
        self.assertEqual(grep(TOKEN, include="*.txt").split("\n"), [f"notes.txt:1:{TOKEN} in notes"])
        self.assertEqual(grep("needle_token"), "No matches found for pattern: needle_token")
        self.assertIn("app.py:1:", grep("needle_token", ignore_case=True))
        self.assertEqual(grep(TOKEN, limit=4).count("\n"), 3)  # 恰好等于上限：不加提示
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
        # 时限已过就不再往下走：只列了第一个目录就停，不先把整棵树列完。
        self.assertLessEqual(len(visited), 1)
        self.assertIn("[Search stopped", out)

    def test_find_matches_by_glob_in_every_mode(self):
        for mode in (MODE_READ, MODE_WRITE, MODE_FULL):
            tools = self.tools(mode)
            self.assertIn("find", tools)
            out = tools["find"]("*.py")
            self.assertEqual(out.splitlines(), ["app.py"])
        deep = tools["find"]("**/*.py", path="sub")
        self.assertEqual(deep.splitlines(), ["sub/deep.py"])

    def test_find_skips_excluded_paths(self):
        out = self.tools(MODE_READ)["find"]("*")
        names = {line.rstrip("/") for line in out.splitlines()}
        self.assertIn("app.py", names)
        self.assertIn(".env.example", names)  # 豁免项照常可见
        self.assertNotIn(".env", names)
        self.assertNotIn("node_modules", names)

    def test_find_refuses_excluded_start(self):
        out = self.tools(MODE_READ)["find"]("*", path=".env")
        self.assertTrue(out.startswith("Error:"), out)
        self.assertIn("excluded", out)

    def test_file_tools_reach_outside_the_workspace_in_workspace_write(self):
        # 读与检索不受工作区根约束；写能不能落到工作区外由决议处判定（见 test_units 的拦截用例），
        # 工具层不再按工作区根硬拒。
        outside = Path(tempfile.mkdtemp(prefix="aaa-outside-"))
        self.addCleanup(shutil.rmtree, outside, ignore_errors=True)
        (outside / "hosts.txt").write_text("localhost\n", encoding="utf-8")
        tools = self.tools(MODE_WRITE)
        self.assertIn("localhost", tools["read_file"](path=str(outside / "hosts.txt")))
        listing = json.loads(tools["list_files"](str(outside)))["files"]
        self.assertTrue([entry["path"] for entry in listing][0].endswith("hosts.txt"), listing)
        self.assertIn("localhost", tools["grep"]("localhost", path=str(outside)))
        self.assertTrue(tools["find"]("*.txt", path=str(outside)).strip().endswith("hosts.txt"))

    def test_excluded_paths_stay_excluded_in_workspace_write(self):
        # 放开工作区根不等于放开排除规则：环境与密钥文件、私钥、嵌套或工作区外的版本库照常拒绝读写。
        (self.root / ".git").mkdir()
        (self.root / ".git" / "config").write_text("[core]\n", encoding="utf-8")
        (self.root / ".agents").mkdir()
        (self.root / ".agents" / "x.md").write_text("agent doc\n", encoding="utf-8")
        (self.root / "sub" / ".git").mkdir()
        (self.root / "sub" / ".git" / "config").write_text("[core]\n", encoding="utf-8")
        (self.root / "server.pem").write_text("KEY\n", encoding="utf-8")
        outside = Path(tempfile.mkdtemp(prefix="aaa-outside-"))
        self.addCleanup(shutil.rmtree, outside, ignore_errors=True)
        (outside / ".git").mkdir()
        (outside / ".git" / "config").write_text("[core]\n", encoding="utf-8")
        tools = self.tools(MODE_WRITE)
        for path in (".env", "server.pem", "sub/.git/config", str(outside / ".git" / "config")):
            with self.subTest(path=path):
                for out in (tools["read_file"](path=path), tools["write_file"](path=path, content="x")):
                    self.assertTrue(str(out).startswith("Error:"), out)
                    self.assertIn("excluded", str(out))
        self.assertEqual((self.root / ".env").read_text(encoding="utf-8"), f"{TOKEN}=secret\n")
        self.assertEqual((self.root / "server.pem").read_text(encoding="utf-8"), "KEY\n")
        # 工作区顶层的只读子目录可读；写入由决议处转审批（见 test_units 的拦截用例）。
        self.assertIn("agent doc", tools["read_file"](path=".agents/x.md"))
        self.assertIn("[core]", tools["read_file"](path=".git/config"))

    def test_listed_paths_read_back_in_full_access(self):
        tools = self.tools(MODE_FULL)
        files = json.loads(tools["list_files"](recursive=True))["files"]
        paths = sorted(entry["path"] for entry in files if entry["type"] == "file")
        self.assertEqual(paths, [".env.example", "app.py", "notes.txt", "sub/deep.py"])
        for path in paths:
            self.assertIn(TOKEN, tools["read_file"](path=path))
        # 启动目录之外同样可读：列一个无关临时目录，再按列出的路径读回内容。
        outside = Path(tempfile.mkdtemp(prefix="aaa-outside-"))
        self.addCleanup(shutil.rmtree, outside, ignore_errors=True)
        (outside / "hosts").write_text("localhost\n", encoding="utf-8")
        listing = json.loads(tools["list_files"](str(outside)))["files"]
        target = next(entry["path"] for entry in listing if entry["path"].endswith("hosts"))
        self.assertIn("localhost", tools["read_file"](path=target))


if __name__ == "__main__":
    unittest.main()
