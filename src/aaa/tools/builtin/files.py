"""文件与检索类工具：在 Agno Workspace 上落 aaa 的统一工具面与进程内写策略强校验。

- 三模式下全部读写与检索工具统一装配，不再按权限模式裁剪。
- 取消 `.env*` / `*.pem` / `.ssh` 等敏感文件读排除，与命令读语义彻底一致；
  `grep` 与 `find` 仅保留大目录与构建产物的性能检索剪枝。
- 所有写类操作（write / edit / move / delete）落盘前按规范化路径消费 `SandboxPolicy.can_write`，
  越界仅在持有宿主 HITL 颁发的单次覆盖令牌时放行。
- 写路径挂 per-file 串行队列，避免并行子代理交错写坏同一文件。
"""

import fnmatch
import json
import os
import re
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from threading import Lock
from typing import Dict, Iterator, List, Optional, Set

from agno.media import Image
from agno.tools.function import ToolResult
from agno.tools.workspace import Workspace

from ...boundary.policy import (
    MODE_READ,
    MODE_WRITE,
    SandboxPolicy,
    consume_override,
    override_key,
    sandbox_policy,
)
from ...media import IMAGE_SUFFIXES
from ...media import describe as describe_image

# 统一文件能力；三模式始终全量装配。
FILE_TOOLS = ("read", "list", "write", "edit", "move", "delete")
FILE_CAPS = {"max_file_lines": 2_000, "max_file_length": 200_000}
GREP_TIMEOUT_SECONDS = 30
GREP_MAX_FILE_BYTES = 1_000_000
GREP_SNIFF_BYTES = 8_192

# 仅用于 grep / find 遍历时的性能剪枝，不阻断 read_file / list_files 对任意文件的访问。
SEARCH_PRUNE_DIRS = frozenset({
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".tox",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    "dist",
    "build",
    "target",
})

_MUTATION_GUARD = Lock()
_FILE_LOCKS: Dict[str, Lock] = {}


@contextmanager
def _mutation_queue(key: str):
    """同一 realpath 的写操作串行化；不同文件互不等待。"""
    with _MUTATION_GUARD:
        lock = _FILE_LOCKS.setdefault(key, Lock())
    with lock:
        yield


def _read_text(file: Path) -> Optional[List[str]]:
    """按 UTF-8 读入文本行；二进制、超限或读不了的文件返回 None。"""
    try:
        if file.stat().st_size > GREP_MAX_FILE_BYTES:
            return None
        with open(file, "rb") as handle:
            if b"\0" in handle.read(GREP_SNIFF_BYTES):
                return None
            handle.seek(0)
            return handle.read().decode("utf-8", "ignore").split("\n")
    except OSError:
        return None


def _fs_anchor(base: Path) -> Path:
    return Path(base.anchor) if base.anchor else Path("/")


class WorkspaceTools(Workspace):
    """统一文件与检索工具集：读不设敏感排除，写经 `SandboxPolicy` 强校验。"""

    def __init__(
        self,
        base: Path,
        policy: Optional[SandboxPolicy] = None,
        *,
        changed: Optional[Set[str]] = None,
        vision: Optional[bool] = None,
        max_image_bytes: int = 5_000_000,
        **kwargs,
    ) -> None:
        self.base = Path(base).resolve()
        self.policy = policy or sandbox_policy(MODE_WRITE, self.base)
        self.changed = changed
        self.vision = vision
        self.max_image_bytes = max_image_bytes
        # 取消 Agno 默认的敏感文件读排除，统一读写语义；写边界由 SandboxPolicy 负责。
        kwargs.setdefault("exclude_patterns", [])
        kwargs.setdefault("allowed", list(FILE_TOOLS))
        super().__init__(root=_fs_anchor(self.base), **kwargs)
        self.register(self.grep)
        self.register(self.find)

    def _read_file(self, path: str, start_line, end_line, encoding):
        if Path(path).suffix.lower() in IMAGE_SUFFIXES and start_line is None and end_line is None:
            return self._read_image(path)
        return super()._read_file(path, start_line, end_line, encoding)

    def _read_image(self, path: str):
        try:
            error, file_path = self._resolve(path)
            if error:
                return error
            if not file_path.is_file():
                return f"Error: file not found: {path}"
            data = file_path.read_bytes()
            if len(data) > self.max_image_bytes:
                return (
                    f"Error: 图片过大（{len(data)} 字节 > 上限 {self.max_image_bytes}），"
                    "请先用命令压缩或裁剪后再读"
                )
            self._read_paths.add(file_path)
            meta = describe_image(file_path, data)
            if self.vision is True:
                return ToolResult(
                    content=f"图片已附上，可直接查看：{meta}",
                    images=[Image(filepath=str(file_path))],
                )
            return ToolResult(content=f"图片：{meta}。当前模型不支持图片输入，看不到画面内容。")
        except Exception as exc:
            return f"Error reading image: {exc}"

    def _resolve(self, path: str, what: str = "path"):
        """读路径解析：展开 `~`，相对路径按启动目录解析，无敏感文件排除。"""
        candidate = Path(path).expanduser()
        if not candidate.is_absolute():
            candidate = self.base / candidate
        return None, candidate.resolve()

    def _check_write(self, tool_name: str, args: Dict[str, str], targets: List[Path]) -> Optional[str]:
        denied = [str(target) for target in targets if not self.policy.can_write(target)]
        if not denied:
            return None
        key = override_key(tool_name, args, self.base)
        if consume_override(key):
            return None
        if self.policy.mode == MODE_READ:
            return f"Error: 写入被沙箱策略拒绝（当前为 {MODE_READ} 模式）：{'，'.join(denied)}"
        return f"Error: 写入被沙箱策略拒绝（目标不在可写范围内或位于只读保护目录）：{'，'.join(denied)}"

    def _record(self, key: Optional[str], result: str) -> str:
        if self.changed is not None and key and not str(result).startswith("Error"):
            self.changed.add(key)
        return result

    def write_file(self, path: str, content: str, overwrite: bool = True, encoding: str = "utf-8") -> str:
        """Write a file, creating parent directories if needed.

        Args:
            path: File path relative to the starting directory, or an absolute path.
            content: Full text content to write.
            overwrite: Overwrite the file if it already exists (default True).
            encoding: Text encoding used when writing (default utf-8).
        """
        _, target = self._resolve(path)
        error = self._check_write("write_file", {"path": path}, [target])
        if error:
            return error
        key = str(target)
        with _mutation_queue(key):
            result = super().write_file(str(target), content, overwrite=overwrite, encoding=encoding)
        return self._record(key, result)

    def edit_file(
        self,
        path: str,
        old_str: str,
        new_str: str,
        replace_all: bool = False,
        encoding: str = "utf-8",
    ) -> str:
        """Edit a file by replacing an exact occurrence of old_str with new_str.

        Args:
            path: File path relative to the starting directory, or an absolute path.
            old_str: Exact text to replace.
            new_str: Replacement text.
            replace_all: Replace every occurrence instead of only the first (default False).
            encoding: Text encoding used when reading and writing (default utf-8).
        """
        _, target = self._resolve(path)
        error = self._check_write("edit_file", {"path": path}, [target])
        if error:
            return error
        key = str(target)
        with _mutation_queue(key):
            result = super().edit_file(
                str(target), old_str, new_str, replace_all=replace_all, encoding=encoding,
            )
        return self._record(key, result)

    def move_file(self, src: str, dst: str, overwrite: bool = False) -> str:
        """Move or rename a file.

        Args:
            src: Source file path.
            dst: Destination file path.
            overwrite: Overwrite the destination if it exists (default False).
        """
        _, src_target = self._resolve(src, what="src")
        _, dst_target = self._resolve(dst, what="dst")
        error = self._check_write("move_file", {"src": src, "dst": dst}, [src_target, dst_target])
        if error:
            return error
        src_key, dst_key = str(src_target), str(dst_target)
        with ExitStack() as locks:
            for key in sorted({src_key, dst_key}):
                locks.enter_context(_mutation_queue(key))
            result = super().move_file(str(src_target), str(dst_target), overwrite=overwrite)
        self._record(src_key, result)
        return self._record(dst_key, result)

    def delete_file(self, path: str) -> str:
        """Delete a file.

        Args:
            path: File path to delete.
        """
        _, target = self._resolve(path)
        error = self._check_write("delete_file", {"path": path}, [target])
        if error:
            return error
        key = str(target)
        with _mutation_queue(key):
            result = super().delete_file(str(target))
        return self._record(key, result)

    def _display(self, file: Path) -> str:
        try:
            return file.relative_to(self.base).as_posix()
        except ValueError:
            return str(file)

    def _pruned_for_search(self, path: Path, root: Path) -> bool:
        try:
            parts = path.relative_to(root).parts
        except ValueError:
            return False
        return any(part in SEARCH_PRUNE_DIRS for part in parts)

    def list_files(
        self,
        directory: str = ".",
        pattern: Optional[str] = None,
        recursive: bool = False,
        max_depth: int = 3,
    ) -> str:
        """List entries in a directory.

        Args:
            directory: Directory to list, relative to the directory aaa was started in (default ".").
            pattern: Optional glob pattern to filter entry names, e.g. '*.py'.
            recursive: If True, walk the tree up to `max_depth` levels (default False).
            max_depth: Depth limit when `recursive=True` (default 3).
        """
        _, target = self._resolve(directory)
        anchor = _fs_anchor(target)
        if anchor != self.root:
            # Windows 跨盘符（如工作区在 D:\、目标在 C:\）：按目标盘根临时列举，避免 relative_to 抛 ValueError。
            scoped = Workspace(root=anchor, exclude_patterns=[], allowed=list(FILE_TOOLS))
            rel = target.relative_to(anchor).as_posix()
            output = scoped._list_files(rel, pattern, recursive, max_depth)
        else:
            output = super().list_files(str(target), pattern, recursive, max_depth)
        try:
            listing = json.loads(output)
        except ValueError:
            return output
        if anchor != self.root:
            listing["directory"] = str(target)
        for entry in listing.get("files", []):
            entry["path"] = self._display(anchor / entry["path"])
        return json.dumps(listing, indent=2)

    def find(self, pattern: str, path: Optional[str] = None, limit: int = 500) -> str:
        """Find files by glob pattern; large build/VCS directories are pruned.

        Args:
            pattern: Glob pattern to match, e.g. '*.py' or '**/*.json'.
            path: Directory to search in (default: the directory aaa was started in).
            limit: Maximum number of results (default 500).
        """
        if not pattern:
            return "Error: Pattern cannot be empty"
        if ".." in Path(pattern).parts:
            return "Error: parent traversal is not allowed in the pattern"
        _, directory = self._resolve(path) if path else (None, self.base)
        if not directory.exists():
            return f"Error: Path not found: {path or '.'}"
        if not directory.is_dir():
            return f"Error: Not a directory: {path}"
        limit = max(1, int(limit or 500))
        matches: List[str] = []
        for match in sorted(directory.glob(pattern)):
            if match.is_symlink() or not match.exists():
                continue
            if self._pruned_for_search(match, directory):
                continue
            matches.append(self._display(match) + ("/" if match.is_dir() else ""))
            if len(matches) >= limit:
                break
        if not matches:
            return f"No files found matching pattern: {pattern}"
        result = "\n".join(sorted(matches))
        if len(matches) >= limit:
            result += f"\n[Results limited to {limit} entries]"
        return result

    def _searchable(self, directory: Path, include: Optional[str]) -> Iterator[Path]:
        for dirpath, dirnames, filenames in os.walk(directory):
            dirnames.sort()
            dirnames[:] = [name for name in dirnames if name not in SEARCH_PRUNE_DIRS]
            for name in filenames:
                if include and not fnmatch.fnmatch(name, include):
                    continue
                full = Path(dirpath) / name
                if not full.is_symlink():
                    yield full

    def grep(
        self,
        pattern: str,
        path: Optional[str] = None,
        ignore_case: bool = False,
        include: Optional[str] = None,
        context: int = 0,
        limit: int = 100,
    ) -> str:
        """Search file contents for a regular expression; large build/VCS directories are pruned.

        Args:
            pattern: Regular expression to search for.
            path: Directory or file to search in (default: the directory aaa was started in).
            ignore_case: Case-insensitive search.
            include: Only search files whose name matches this glob, e.g. '*.py'.
            context: Number of context lines to show before and after each match (default 0).
            limit: Maximum number of matching lines returned (default 100).
        """
        if not pattern:
            return "Error: Pattern cannot be empty"
        _, target = self._resolve(path) if path else (None, self.base)
        if not target.exists():
            return f"Error: Path not found: {path or '.'}"
        try:
            regex = re.compile(pattern, re.IGNORECASE if ignore_case else 0)
        except re.error as exc:
            return f"Error: Invalid pattern: {exc}"
        context = max(0, int(context or 0))
        limit = max(1, int(limit or 100))
        deadline = time.monotonic() + GREP_TIMEOUT_SECONDS
        files = [target] if target.is_file() else self._searchable(target, include)
        rows: List[str] = []
        matches = 0
        for file in files:
            if matches > limit or time.monotonic() > deadline:
                break
            lines = _read_text(file)
            if lines is None:
                continue
            shown: Dict[int, str] = {}
            for index, line in enumerate(lines):
                if regex.search(line):
                    matches += 1
                    if matches > limit:
                        break
                    for position in range(max(0, index - context), min(len(lines), index + context + 1)):
                        shown.setdefault(position, ":" if position == index else "-")
            for position, separator in sorted(shown.items()):
                rows.append(f"{self._display(file)}{separator}{position + 1}{separator}{lines[position].rstrip()}")
        if time.monotonic() > deadline:
            rows.append(f"[Search stopped after {GREP_TIMEOUT_SECONDS}s]")
        elif matches > limit:
            rows.append(f"[Results limited to {limit} matches]")
        return "\n".join(rows) if rows else f"No matches found for pattern: {pattern}"


def workspace_tool(
    policy: SandboxPolicy,
    *,
    base: Optional[Path] = None,
    file_caps: Optional[Dict[str, int]] = None,
    changed: Optional[Set[str]] = None,
    vision: Optional[bool] = None,
) -> WorkspaceTools:
    """装配统一文件与检索工具集，写操作在进程内消费 `policy` 强校验。"""
    caps = dict(file_caps or FILE_CAPS)
    max_image_bytes = int(caps.pop("max_image_bytes", 5_000_000))
    return WorkspaceTools(
        base=base if base is not None else Path.cwd(),
        policy=policy,
        changed=changed,
        vision=vision,
        max_image_bytes=max_image_bytes,
        **caps,
    )
