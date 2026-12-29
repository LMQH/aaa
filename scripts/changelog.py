#!/usr/bin/env python3
"""生成待审 CHANGELOG 草稿，校验并提取正式版本正文。"""

from __future__ import annotations

import argparse
import re
import subprocess
from collections.abc import Iterator
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TAG = r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)"
VERSION_HEADING = re.compile(rf"## \[({TAG})\] - ([0-9]{{4}}-[0-9]{{2}}-[0-9]{{2}})")
GROUPS = ("新增", "变更", "弃用", "移除", "修复", "安全", "已知限制")
COMMIT_GROUPS = {
    "feat": "新增",
    "deprecate": "弃用",
    "remove": "移除",
    "fix": "修复",
    "security": "安全",
}
CONVENTIONAL = re.compile(r"([a-z]+)(?:\([^)]+\))?!?:\s+(.+)")
FENCE = re.compile(r" {0,3}(`{3,}|~{3,})(.*)")
SECTION = r" {0,3}##[ \t]+"
BULLET = re.compile(r" {0,3}[-*+][ \t]+(?![ \t]|<!--)\S")
VERSION_LINK = re.compile(rf"\[(?:Unreleased|{TAG})\]:[ \t]+\S.*")


def markdown_lines(lines: list[str]) -> Iterator[tuple[int, str]]:
    fence = ""
    comment = False
    for index, line in enumerate(lines):
        if not fence and (comment or line.lstrip().startswith("<!--")):
            comment = "-->" not in line
            continue
        match = FENCE.fullmatch(line)
        if fence:
            if match and match[1].startswith(fence) and not match[2].strip():
                fence = ""
        elif match:
            fence = match[1]
        else:
            yield index, line


def validate_tag(tag: str) -> None:
    if not re.fullmatch(TAG, tag):
        raise ValueError(f"版本必须形如 vX.Y.Z：{tag}")


def version_body(markdown: str, tag: str) -> str:
    validate_tag(tag)
    lines = markdown.splitlines()
    headings = [(index, line) for index, line in markdown_lines(lines) if re.match(SECTION, line)]
    target = re.compile(rf"{SECTION}\[?{re.escape(tag)}(?![\w.])")
    matches = [position for position, (_, line) in enumerate(headings) if target.match(line)]
    if not matches:
        raise ValueError(f"缺少 {tag} 版本节")
    if len(matches) != 1:
        raise ValueError(f"{tag} 版本节重复")

    position = matches[0]
    start, heading = headings[position]
    match = VERSION_HEADING.fullmatch(heading)
    if not match:
        raise ValueError(f"{tag} 标题须使用 ## [{tag}] - YYYY-MM-DD")
    try:
        date.fromisoformat(match[2])
    except ValueError as exc:
        raise ValueError(f"{tag} 发布日期无效：{match[2]}") from exc
    end = headings[position + 1][0] if position + 1 < len(headings) else len(lines)
    body = lines[start + 1:end]
    # 文末的链接定义属于整份 CHANGELOG。
    while body and (not body[-1].strip() or VERSION_LINK.fullmatch(body[-1])):
        body.pop()

    groups: dict[str, bool] = {}
    group = ""
    for _, line in markdown_lines(body):
        if line.startswith("### "):
            group = line[4:]
            if group not in GROUPS or group in groups:
                raise ValueError(f"{tag} 分类未知或重复：{group}")
            groups[group] = False
        elif BULLET.match(line):
            if not group:
                raise ValueError(f"{tag} 的条目须放在分类标题下")
            groups[group] = True
    if not groups or not all(groups.values()):
        raise ValueError(f"{tag} 需要非空分类，每个分类至少包含一条列表项")
    return "\n".join(body).strip("\n")


def git(*args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=ROOT, encoding="utf-8", capture_output=True, check=True,
    )
    return result.stdout.strip()


def draft_between(base: str, head: str) -> str:
    for tag in (base, head):
        validate_tag(tag)
    start, end = [git("rev-parse", "--verify", f"refs/tags/{tag}^{{commit}}") for tag in (base, head)]
    try:
        git("merge-base", "--is-ancestor", start, end)
    except subprocess.CalledProcessError as exc:
        if exc.returncode != 1:
            raise
        raise ValueError(f"{base} 不是 {head} 的祖先") from exc
    subjects = git("log", "--no-merges", "--format=%s", f"{start}..{end}", "--")
    if not subjects:
        raise ValueError(f"{base} 到 {head} 没有可列入草稿的非合并提交")
    groups: dict[str, list[str]] = {group: [] for group in GROUPS}
    for subject in subjects.splitlines():
        if not subject.strip():
            continue
        match = CONVENTIONAL.fullmatch(subject)
        group = COMMIT_GROUPS.get(match[1], "变更") if match else "变更"
        groups[group].append(f"- {match[2] if match else subject}")
    sections = ["## [Unreleased]"]
    for group, entries in groups.items():
        if entries:
            sections.append(f"### {group}\n\n" + "\n".join(entries))
    return "\n\n".join(sections)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    draft = commands.add_parser("draft", help="输出两个本地 tag 之间的待审草稿")
    draft.add_argument("base")
    draft.add_argument("head")
    commands.add_parser("check", help="校验指定版本节").add_argument("tag")
    commands.add_parser("extract", help="输出指定版本节的 Markdown 正文").add_argument("tag")
    args = parser.parse_args()

    try:
        if args.command == "draft":
            print(draft_between(args.base, args.head))
            return
        body = version_body((ROOT / "CHANGELOG.md").read_text(encoding="utf-8"), args.tag)
        print(body if args.command == "extract" else f"CHANGELOG.md 的 {args.tag} 版本节校验通过")
    except subprocess.CalledProcessError as exc:
        parser.exit(1, f"错误：Git 查询失败：{exc.stderr.strip() or exc}\n")
    except (OSError, ValueError) as exc:
        parser.exit(1, f"错误：{exc}\n")


if __name__ == "__main__":
    main()
