"""文件与检索类工具：在 Agno Workspace 上加 aaa 的路径与检索语义，按能力清单装配。

能力名（read / list / write / edit / move / delete）由 `boundary.policy` 决定。
工具层不判权限：`workspace-write` 下文件工具的根放开到文件系统根，能不能写由宿主在
工具调用前的暂停处判定；排除规则（环境与密钥文件、私钥、凭据目录等）照常生效。
写路径挂 per-file 串行队列：按 realpath 为键锁同一文件，不同文件并行——委派批内多个
子代理并行写时，交错写同一文件由队列串行化。shell 改文件绕过队列，属固有边界，不治理。
"""

import fnmatch
import json
import os
import re
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path
from threading import Lock
from typing import Collection, Dict, Iterator, List, Optional, Set

from agno.media import Image
from agno.tools.function import ToolResult
from agno.tools.workspace import Workspace

from ...media import IMAGE_SUFFIXES
from ...media import describe as describe_image

# Workspace 能提供的能力；顺序即装配顺序。
FILE_TOOLS = ("read", "list", "write", "edit", "move", "delete")
# 单文件读取上限的默认值；实际值由 `config.toml` 的 `tools.file_max_*` 传入。
FILE_CAPS = {"max_file_lines": 2_000, "max_file_length": 200_000}
# grep 的单次检索时限、单文件读取上限，以及判断二进制时读入的首段字节数。
GREP_TIMEOUT_SECONDS = 30
GREP_MAX_FILE_BYTES = 1_000_000
GREP_SNIFF_BYTES = 8_192

# per-file 变更队列：realpath → 锁。登记项只增不减，进程生命周期内有限。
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


class WorkspaceTools(Workspace):
    """Agno Workspace 加三处 aaa 语义：相对路径按启动目录解析；grep/find 与文件工具共用
    遍历剪枝；`unrestricted` 时读写不受工作区根限制。

    依赖 Agno 的 `_is_excluded` 与 `_hidden`；Agno 升级时由 `tests/test_tools_scope.py`
    拦截变化。
    """

    def __init__(self, root: Path, base: Path, grep: bool = False, find: bool = False,
                 changed: Optional[Set[str]] = None, unrestricted: bool = False,
                 readonly_dirs: Collection[str] = (), vision: Optional[bool] = None,
                 max_image_bytes: int = 5_000_000, **kwargs) -> None:
        self.base = Path(base).resolve()
        self.changed = changed  # 批内共享收集器：写/编辑/移动成功的 realpath
        self.unrestricted = unrestricted
        # 当前模型能否看图：None 表示未知，与「看不了」同义——不发图。
        self.vision = vision
        self.max_image_bytes = max_image_bytes
        # 工作区顶层的只读子目录：可读，写入由宿主在调用前的暂停处判定。
        self.readonly_dirs = {str(name).casefold() for name in readonly_dirs}
        super().__init__(root=root, **kwargs)
        if grep:
            self.register(self.grep)
        if find:
            self.register(self.find)

    def _read_file(self, path: str, start_line, end_line, encoding):
        """图片走附件通道，其余照 Agno 的文本读取。

        能力未知或明确不支持时只回元数据与一句说明，不发图、不报错。
        """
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
                return (f"Error: 图片过大（{len(data)} 字节 > 上限 {self.max_image_bytes}），"
                        "请先用命令压缩或裁剪后再读")
            self._read_paths.add(file_path)
            meta = describe_image(file_path, data)
            if self.vision is True:
                return ToolResult(content=f"图片已附上，可直接查看：{meta}",
                                  images=[Image(filepath=str(file_path))])
            return ToolResult(content=f"图片：{meta}。当前模型不支持图片输入，看不到画面内容。")
        except Exception as exc:  # 与 Agno 的文本读取保持一致：错误以文本返回
            return f"Error reading image: {exc}"

    def _resolve(self, path: str, what: str = "path"):
        if self.unrestricted:
            # 读不限位置；写能否执行由宿主在调用前的暂停处判定。排除规则照常生效，只有
            # 工作区顶层的只读子目录例外。相对路径按启动目录，不展开 `~`，与判定一致。
            candidate = Path(path)
            if not candidate.is_absolute():
                candidate = self.base / candidate
            resolved = candidate.resolve()
            return self._excluded(resolved, what, path), resolved
        # 根不是启动目录时（danger-full-access 的根是 /），相对路径仍按启动目录解析。
        if not Path(path).is_absolute() and self.root != self.base:
            path = str(self.base / path)
        if self.root.parent == self.root and Path(path).is_absolute():
            # 锚点根（POSIX 的 `/`、Windows 的盘符根）下任何绝对路径都在范围内，但 Agno 的越界
            # 检查只收相对子路径，且用 Windows 规则判绝对：`/x` 恰好能过，`C:\x` 会被判越界。
            # 先折算成根相对路径再交给它，排除规则与报错格式保持不变。
            resolved = Path(path).resolve()
            try:
                path = resolved.relative_to(self.root).as_posix()
            except ValueError:
                if os.name != "nt":
                    return f"Error: {what} escapes workspace root", resolved
                # 其他盘符也属于全盘范围，但排除规则照常生效。
                anchor = Path(resolved.anchor)
                if any(self._component_excluded(part) for part in resolved.relative_to(anchor).parts):
                    return f"Error: {what} is excluded from this workspace: {path}", resolved
                return None, resolved
        return super()._resolve(path, what)

    def _excluded(self, resolved: Path, what: str, path: str) -> Optional[str]:
        """`unrestricted` 下的排除规则：工作区外与嵌套的子目录按完整清单，工作区顶层的只读子目录放行。"""
        try:
            inside = resolved.relative_to(self.base).parts
            outside = ()
        except ValueError:
            inside, outside = (), resolved.parts[1:]
        for part in outside:
            if self._component_excluded(part):
                return f"Error: {what} is excluded from this workspace: {path}"
        for index, part in enumerate(inside):
            if self._component_excluded(part) and not (index == 0 and part.casefold() in self.readonly_dirs):
                return f"Error: {what} is excluded from this workspace: {path}"
        return None

    def _mutation(self, path: str):
        """解析路径并返回 (队列键, 错误文本)；解析失败时键为 None。"""
        error, target = self._resolve(path)
        if error:
            return None, error
        return str(Path(target).resolve()), None

    def _record(self, key: Optional[str], result: str) -> str:
        if self.changed is not None and key and not str(result).startswith("Error"):
            self.changed.add(key)
        return result

    def write_file(self, path: str, content: str, overwrite: bool = True, encoding: str = "utf-8") -> str:
        """Write a file to the workspace, creating parent directories if needed.

        Args:
            path: File path relative to the workspace root.
            content: Full text content to write.
            overwrite: Overwrite the file if it already exists (default True).
            encoding: Text encoding used when writing (default utf-8).
        """
        key, error = self._mutation(path)
        if error:
            return error
        with _mutation_queue(key):
            result = super().write_file(path, content, overwrite=overwrite, encoding=encoding)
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
            path: File path relative to the workspace root.
            old_str: Exact text to replace.
            new_str: Replacement text.
            replace_all: Replace every occurrence instead of only the first (default False).
            encoding: Text encoding used when reading and writing (default utf-8).
        """
        key, error = self._mutation(path)
        if error:
            return error
        with _mutation_queue(key):
            result = super().edit_file(
                path, old_str, new_str, replace_all=replace_all, encoding=encoding,
            )
        return self._record(key, result)

    def move_file(self, src: str, dst: str, overwrite: bool = False) -> str:
        """Move or rename a file within the workspace.

        Args:
            src: Source file path relative to the workspace root.
            dst: Destination file path relative to the workspace root.
            overwrite: Overwrite the destination if it exists (default False).
        """
        src_key, src_error = self._mutation(src)
        dst_key, dst_error = self._mutation(dst)
        if src_error:
            return src_error
        if dst_error:
            return dst_error
        with ExitStack() as locks:
            for key in sorted({src_key, dst_key}):
                locks.enter_context(_mutation_queue(key))
            result = super().move_file(src, dst, overwrite=overwrite)
        self._record(src_key, result)
        return self._record(dst_key, result)

    def _display(self, file: Path) -> str:
        try:
            return file.relative_to(self.base).as_posix()
        except ValueError:
            return str(file)

    def list_files(
        self,
        directory: str = ".",
        pattern: Optional[str] = None,
        recursive: bool = False,
        max_depth: int = 3,
    ) -> str:
        """List entries in a directory; excluded paths are skipped.

        Args:
            directory: Directory to list, relative to the directory aaa was started in (default ".").
            pattern: Optional glob pattern to filter entry names, e.g. '*.py'.
            recursive: If True, walk the tree up to `max_depth` levels (default False).
            max_depth: Depth limit when `recursive=True` (default 3).
        """
        output = super().list_files(directory, pattern, recursive, max_depth)
        if self.root == self.base:
            return output
        try:
            listing = json.loads(output)
        except ValueError:
            return output  # Agno 返回的错误文本
        # Agno 给出的路径相对根；根不是启动目录时换成启动目录相对路径（或绝对路径），才能原样传回其他工具。
        for entry in listing.get("files", []):
            entry["path"] = self._display(self.root / entry["path"])
        return json.dumps(listing, indent=2)

    def find(self, pattern: str, path: Optional[str] = None, limit: int = 500) -> str:
        """Find files by glob pattern; excluded paths are skipped.

        Args:
            pattern: Glob pattern to match, e.g. '*.py' or '**/*.json'.
            path: Directory to search in (default: the directory aaa was started in).
            limit: Maximum number of results (default 500).
        """
        if not pattern:
            return "Error: Pattern cannot be empty"
        if ".." in Path(pattern).parts:
            return "Error: parent traversal is not allowed in the pattern"
        if path:
            error, directory = self._resolve(path)
            if error:
                return error
        else:
            directory = self.base
        if not directory.exists():
            return f"Error: Path not found: {path or '.'}"
        if not directory.is_dir():
            return f"Error: Not a directory: {path}"
        limit = max(1, int(limit or 500))
        matches: List[str] = []
        for match in sorted(directory.glob(pattern)):
            if match.is_symlink() or not match.exists():
                continue
            try:
                if self._hidden(match):
                    continue
            except (OSError, ValueError):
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
        """逐个产出目录下可检索的文件：跳过被排除的路径与符号链接，可按文件名过滤。

        边走边产出，检索时限才能在 `grep` 里按文件生效；否则巨大目录光列文件就会超时。
        """
        for dirpath, dirnames, filenames in os.walk(directory):
            dirnames.sort()
            dirnames[:] = [name for name in dirnames if not self._is_excluded(Path(dirpath) / name)]
            for name in filenames:
                if include and not fnmatch.fnmatch(name, include):
                    continue
                full = Path(dirpath) / name
                if not full.is_symlink() and not self._hidden(full):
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
        """Search file contents for a regular expression; excluded paths are skipped.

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
        error, target = self._resolve(path) if path else (None, self.base)
        if error:
            return error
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
    root: Path,
    capabilities: Collection[str],
    file_caps: Optional[Dict[str, int]] = None,
    base: Optional[Path] = None,
    changed: Optional[Set[str]] = None,
    unrestricted: bool = False,
    readonly_dirs: Collection[str] = (),
    vision: Optional[bool] = None,
) -> WorkspaceTools:
    """按能力清单装配文件与检索工具；未允许的能力不会出现在 schema 里。

    `root` 是文件工具的根，`base` 是相对路径与 grep 的默认起点（启动目录）。
    `unrestricted` 为真时读写不受工作区根限制（能否写入由宿主在暂停处判定），
    `readonly_dirs` 是此时仍可读的工作区顶层只读子目录。
    `changed` 是批内共享的改动收集器。`vision` 是当前模型能否看图。
    """
    allowed = [name for name in FILE_TOOLS if name in capabilities]
    caps = dict(file_caps or FILE_CAPS)
    max_image_bytes = int(caps.pop("max_image_bytes", 5_000_000))
    return WorkspaceTools(
        root=root,
        base=base if base is not None else root,
        allowed=allowed,
        grep="grep" in capabilities,
        find="find" in capabilities,
        changed=changed,
        unrestricted=unrestricted,
        readonly_dirs=readonly_dirs,
        vision=vision,
        max_image_bytes=max_image_bytes,
        **caps,
    )
