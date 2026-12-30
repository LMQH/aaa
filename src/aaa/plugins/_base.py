"""扩展点共享叶子：路径常量、项目目录定位、frontmatter 与目录对展开。"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Dict, Optional, Protocol, Tuple

from ..config.paths import COMMANDS_DIR, EXTENSIONS_DIR, HOME_DIR, MODES_DIR

__all__ = [
    "BUILTIN_SKILLS_DIR", "COMMAND_NAME", "COMMAND_NAME_RE", "COMMANDS_DIR_DEFAULT",
    "EXTENSIONS_DIR_DEFAULT", "MODES_DIR", "PACKAGE_DIR", "SKILLS_ROOT_DEFAULT",
    "SettingsLike", "_frontmatter", "_is_dir_quiet", "_pairs", "project_dirs",
    "project_root", "git_project_root",
]


class SettingsLike(Protocol):
    def get(self, path: str) -> Any: ...


COMMAND_NAME = re.compile(r"[a-z0-9][a-z0-9_-]*")
COMMAND_NAME_RE = COMMAND_NAME

PACKAGE_DIR = Path(__file__).parent.parent
COMMANDS_DIR_DEFAULT = COMMANDS_DIR
EXTENSIONS_DIR_DEFAULT = EXTENSIONS_DIR
SKILLS_ROOT_DEFAULT = HOME_DIR / "skills"
BUILTIN_SKILLS_DIR = PACKAGE_DIR / "builtin_skills"


def _pairs(dirs):
    """目录项可为 Path 或 (Path, 来源)；纯 Path 视为 user 级。"""
    for item in dirs:
        if isinstance(item, tuple):
            yield Path(item[0]), str(item[1])
        else:
            yield Path(item), "user"


def _git_marker(path: Path) -> bool:
    if path.is_dir():
        return os.access(path, os.R_OK | os.X_OK)
    if not path.is_file():
        return False
    with path.open("rb") as stream:
        return stream.read(8) == b"gitdir: "


def _discover_root(start: Optional[Path]) -> tuple[Path, bool]:
    """在家目录以内或家目录之外的路径中，先找版本目录，再找最近的本地项目标记。"""
    current = Path(start) if start is not None else Path.cwd()
    try:
        current = current.resolve()
        home = Path.home().resolve()
        marked = None
        for candidate in (current, *current.parents):
            if candidate == home or candidate == candidate.parent:
                break
            if _git_marker(candidate / ".git"):
                return candidate, True
            if marked is None:
                agents = candidate / "AGENTS.md"
                local = candidate / ".aaa"
                if (agents.is_file() and os.access(agents, os.R_OK)) or (
                    local.is_dir() and os.access(local, os.R_OK | os.X_OK)
                ):
                    marked = candidate
        return marked or current, False
    except (OSError, RuntimeError):
        return current.absolute(), False


def project_root(start: Optional[Path] = None) -> Path:
    return _discover_root(start)[0]


def git_project_root(start: Optional[Path] = None) -> Optional[Path]:
    root, is_git = _discover_root(start)
    return root if is_git else None


def project_dirs(start: Optional[Path] = None) -> Optional[Dict[str, Path]]:
    """项目扩展与 AGENTS.md 的路径；家目录不作为隐式项目。"""
    root = project_root(start)
    if root == Path.home().resolve():
        return None
    base = root / ".aaa"
    return {
        "root": root,
        "commands": base / "commands",
        "skills": base / "skills",
        "extensions": base / "extensions",
        "animations": base / "animations",
        "memory_engines": base / "memory_engines",
        "knowledge_engines": base / "knowledge_engines",
        "modes": base / "modes",
        "agents_md": root / "AGENTS.md",
    }


def _is_dir_quiet(d) -> bool:
    try:
        return Path(d).is_dir()
    except OSError:
        return False


def _frontmatter(text: str) -> Tuple[Dict[str, Any], str]:
    if not text.startswith("---"):
        return {}, text
    _, _, rest = text.partition("---")
    header, _, body = rest.partition("---")
    meta: Dict[str, Any] = {}
    key: Optional[str] = None
    for line in header.splitlines():
        if not line.strip() or line.strip().startswith("#"):
            continue
        if line.startswith((" ", "\t")) and key:
            meta[key] = f"{meta[key]} {line.strip()}".strip()
            continue
        if ":" in line:
            key, _, value = line.partition(":")
            key = key.strip()
            meta[key] = value.strip().strip('"').strip("'")
    return meta, body.strip()
