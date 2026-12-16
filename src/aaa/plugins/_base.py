"""扩展点共享叶子：路径常量、项目目录定位、frontmatter 与目录对展开。"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, Optional, Protocol, Tuple

from ..config.paths import COMMANDS_DIR, EXTENSIONS_DIR, HOME_DIR, MODES_DIR

__all__ = [
    "BUILTIN_SKILLS_DIR", "COMMAND_NAME", "COMMAND_NAME_RE", "COMMANDS_DIR_DEFAULT",
    "EXTENSIONS_DIR_DEFAULT", "MODES_DIR", "PACKAGE_DIR", "SKILLS_ROOT_DEFAULT",
    "SettingsLike", "_frontmatter", "_is_dir_quiet", "_pairs", "project_dirs",
    "project_root",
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


def project_root(start: Optional[Path] = None) -> Path:
    """向上找含 .git 的项目根；没有 git 时取起点自身。"""
    current = (Path(start) if start is not None else Path.cwd()).resolve()
    for candidate in (current, *current.parents):
        if (candidate / ".git").exists():
            return candidate
    return current


def project_dirs(start: Optional[Path] = None) -> Dict[str, Path]:
    """项目级扩展目录与 AGENTS.md 位置。"""
    root = project_root(start)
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
