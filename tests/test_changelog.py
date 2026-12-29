"""CHANGELOG 草稿与发布说明的输入输出契约。"""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import changelog

TAG = "v1.2.3"
HEADING = f"## [{TAG}] - 2024-02-29"
BODY = "### 新增\n\n- 支持中文条目。\n  保留续行与 **Markdown**。"
SECTION = f"{HEADING}\n\n{BODY}\n"


class VersionBodyTest(unittest.TestCase):
    def test_extracts_only_requested_version(self):
        text = (
            "# 变更日志\n\n## [Unreleased]\n\n"
            "## [v1.2.30] - 2024-03-01\n\n### 新增\n\n- 另一版本\n\n"
            f"{SECTION}\n## [v1.2.2] - 2024-01-01\n\n### 修复\n\n- 旧版\n"
        )
        self.assertEqual(changelog.version_body(text.replace("\n", "\r\n"), TAG), BODY)

    def test_preserves_fenced_markdown_and_excludes_file_links(self):
        example = "\n\n  ````md\n## [v1.2.3] - 2024-02-29\n```\n  ````\n"
        limits = "\n### 已知限制\n\n- 详见[使用说明][docs]。\n\n[docs]: https://example.com/docs\n"
        footer = "\n[v1.2.3]: https://example.com/release\n"
        self.assertEqual(
            changelog.version_body(SECTION.rstrip() + example + limits + footer, TAG),
            (BODY + example + limits).rstrip(),
        )

    def test_missing_duplicate_and_malformed_headings(self):
        cases = (
            ("## [Unreleased]", "缺少"),
            (SECTION * 2, "重复"),
            (SECTION + SECTION.replace("## ", "##\t", 1), "重复"),
            (SECTION.replace("[v1.2.3]", "v1.2.3"), "标题"),
            (SECTION.replace("2024-02-29", "2025-02-29"), "发布日期无效"),
        )
        for text, error in cases:
            with self.subTest(error=error), self.assertRaisesRegex(ValueError, error):
                changelog.version_body(text, TAG)

    def test_requires_entries_in_every_category(self):
        cases = (
            ("### 修复", "非空分类"),
            ("### 新增\n\n<!--\n- 隐藏内容\n-->\n- <!-- 占位 -->", "非空分类"),
            ("### 新增\n\n```\n- 示例\n```", "非空分类"),
            ("### Changes\n\n- 条目", "分类未知"),
            (BODY + "\n\n### 新增\n\n- 重复", "分类未知或重复"),
            (BODY + "\n\n### 修复", "非空分类"),
            ("- 未分类条目", "分类标题"),
        )
        for body, error in cases:
            with self.subTest(body=body), self.assertRaisesRegex(ValueError, error):
                changelog.version_body(f"{HEADING}\n\n{body}", TAG)

    def test_cli_check_and_extract_have_separate_output_and_errors(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            script = root / "scripts" / "changelog.py"
            script.parent.mkdir()
            script.write_bytes(Path(changelog.__file__).read_bytes())
            changelog_file = root / "CHANGELOG.md"
            changelog_file.write_text(SECTION, encoding="utf-8")
            commands = (
                ("check", TAG, 0, "校验通过"),
                ("extract", TAG, 0, BODY),
                ("extract", "v9.9.9", 1, "缺少"),
                ("check", "--bad", 2, "error:"),
            )
            for command, tag, status, expected in commands:
                with self.subTest(command=command, tag=tag):
                    result = subprocess.run(
                        [sys.executable, "-X", "utf8", str(script), command, tag],
                        cwd=script.parent, encoding="utf-8", capture_output=True, check=False,
                    )
                    self.assertEqual(result.returncode, status)
                    if status:
                        self.assertEqual(result.stdout, "")
                        self.assertIn(expected, result.stderr)
                    else:
                        self.assertEqual(result.stderr, "")
                        self.assertIn(expected, result.stdout)
                        if command == "extract":
                            self.assertEqual(result.stdout, BODY + "\n")
            self.assertEqual(changelog_file.read_text(encoding="utf-8"), SECTION)


class DraftTest(unittest.TestCase):
    @patch("scripts.changelog.git")
    def test_groups_commits_and_uses_only_resolved_tag_range(self, git):
        git.side_effect = [
            "base-oid", "head-oid", "",
            "fix(cli): 修复退出\nfeat!: 增加功能\ndocs: 更新文档\n原始描述\nsecurity: 收紧限制",
        ]
        self.assertEqual(
            changelog.draft_between("v1.2.2", TAG),
            "## [Unreleased]\n\n### 新增\n\n- 增加功能"
            "\n\n### 变更\n\n- 更新文档\n- 原始描述"
            "\n\n### 修复\n\n- 修复退出\n\n### 安全\n\n- 收紧限制",
        )
        self.assertEqual([call.args for call in git.call_args_list], [
            ("rev-parse", "--verify", "refs/tags/v1.2.2^{commit}"),
            ("rev-parse", "--verify", "refs/tags/v1.2.3^{commit}"),
            ("merge-base", "--is-ancestor", "base-oid", "head-oid"),
            ("log", "--no-merges", "--format=%s", "base-oid..head-oid", "--"),
        ])

    @patch("scripts.changelog.git")
    def test_empty_and_non_ancestor_ranges_fail(self, git):
        git.side_effect = ["same", "same", "", ""]
        with self.assertRaisesRegex(ValueError, "没有可列入"):
            changelog.draft_between(TAG, TAG)
        git.side_effect = ["base", "head", subprocess.CalledProcessError(1, "git merge-base")]
        with self.assertRaisesRegex(ValueError, "不是.*祖先"):
            changelog.draft_between("v1.2.4", TAG)

    def test_rejects_branch_names_and_git_revision_syntax(self):
        for bad_tag in ("HEAD", "-x", "v1.2.3^", "1.2.3", "v1.02.3"):
            with self.subTest(tag=bad_tag), self.assertRaisesRegex(ValueError, "版本必须"):
                changelog.draft_between(bad_tag, TAG)
