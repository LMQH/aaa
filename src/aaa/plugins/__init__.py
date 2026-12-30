"""扩展点：自定义斜杠命令、工作模式、插件（MCP）、技能的发现与装配。

三个来源，全部在启动时发现、重启生效（`/plugin` 只改 `.disabled` 标记文件）：
- 命令：`~/.aaa/commands/<name>.md`，一个文件一条命令，正文是提示词模板，
  `$ARGUMENTS` 替换为命令后的剩余文本。
- 工作模式：`~/.aaa/agents/<实例>/modes/<id>.md` 与项目级 `.aaa/modes/<id>.md`，
  可选 frontmatter（name/description/badge/order）+ Markdown 提示词正文；
  项目级纳入仓库信任 `modes` 类别，`<id>.md.disabled` 停用。
- 插件：`~/.aaa/extensions/<name>/extension.toml`，`[mcp]` 段声明一个 MCP
  server（stdio 的 `command`，或远程的 `url` + `transport`）；目录里存在
  `.disabled` 标记文件时停用。
- 技能：装配 `agno.skills.Skills`（loader 顺序 = 优先级倒序，后者覆盖）。

本包按扩展面分模块：`_base` 路径与共享叶子、`commands` 命令模板、`modes`
工作模式、`skills` 技能与技能包、`mcp` MCP 桥接与声明读写、`create` 写入口；
统一发现 `ExtensionDiscovery` / `discover_extensions` 在本文件。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from agno.skills import Skills

from ..config.paths import MODES_DIR
from ..extensions.loader import PythonExtension, discover_python_extensions
from ..extensions.protocol import (
    WorkModeContext,
    WorkModeDecision,
    WorkModeRuntime,
    WorkModeSpec,
)
from . import _base
from ._base import (
    BUILTIN_SKILLS_DIR,
    COMMAND_NAME,
    COMMAND_NAME_RE,
    COMMANDS_DIR_DEFAULT,
    EXTENSIONS_DIR_DEFAULT,
    SKILLS_ROOT_DEFAULT,
    SettingsLike,
    _frontmatter,
    _is_dir_quiet,
    _pairs,
    git_project_root,
    project_dirs,
    project_root,
)
from .commands import CustomCommand, discover_commands
from .create import make_create_tools
from .mcp import (
    MCP_CALL_TIMEOUT_FALLBACK,
    MCP_NAME_PATTERN,
    McpExtension,
    _bridge,
    _loop,
    _loop_lock,
    _mcp_loop,
    _mcp_sessions,
    _open_mcp,
    _session_kwargs,
    _sessions_lock,
    _windows_stdio_params,
    add_mcp_server,
    close_mcp_sessions,
    discover_mcp,
    force_close_mcp_sessions,
    mcp_timeout,
    open_mcp_tools,
    probe_mcp,
    remove_mcp_server,
    toggle_extension,
)
from .modes import (
    BUILTIN_COMMAND_NAMES,
    GOAL_MODE_PROMPT_FILE,
    PLAN_MODE_PROMPT_FILE,
    RESERVED_MODE_IDS,
    _builtin_mode_prompt,
    _declarative_runtime,
    _parse_mode_file,
    builtin_work_modes,
    discover_modes,
    iter_mode_files,
    parse_mode_order,
    sort_modes,
    toggle_mode,
)
from .skills import (
    SKILL_SUPPORT_DIRS,
    PackSkills,
    SkillPack,
    _assemble,
    _entry_enabled,
    _pack_description,
    _scan_skills,
    _skill_name,
    _SkillEntry,
    build_skills,
    iter_skill_dirs,
    pack_infos,
    resolve_user_skill_dirs,
)


@dataclass(frozen=True)
class ExtensionDiscovery:
    """五类扩展的统一发现结果；只做扫描与信任门控，激活由宿主进行。"""

    commands: Dict[str, CustomCommand]
    skills: Optional[Skills]
    skill_sources: Dict[str, str]
    mcp: List[McpExtension]
    python: List[PythonExtension]
    animations_dir: Optional[Path]
    skill_packs: Dict[str, str] = field(default_factory=dict)
    pack_info: List[SkillPack] = field(default_factory=list)


def discover_extensions(
    project: Optional[Dict[str, Path]],
    *,
    trusted: frozenset = frozenset(),
    skills_user_dirs: Sequence[Path] = (),
) -> ExtensionDiscovery:
    """统一发现入口（aaa 翻译层）：命令、技能、MCP、编程扩展、动画目录。

    `trusted` 是已确认的仓库信任类别；项目级 skills/extensions/animations
    仅在对应类别受信任时纳入。技能包由技能根的目录结构投射，包目录的
    `.disabled` 停用整包。
    """
    command_dirs = ([(project["commands"], "project")] if project else []) + [(_base.COMMANDS_DIR_DEFAULT, "user")]
    commands: Dict[str, CustomCommand] = {}
    for command in discover_commands(command_dirs):
        commands.setdefault(command.name, command)

    skill_dirs = (
        ([(project["skills"], "project")] if project and "skills" in trusted else [])
        + [(d, "user") for d in skills_user_dirs]
        + [(_base.BUILTIN_SKILLS_DIR, "builtin")]
    )
    entries = _scan_skills(skill_dirs)
    skills, skill_sources = _assemble([e for e in entries if _entry_enabled(e)])
    skill_packs: Dict[str, str] = {}
    for entry in entries:
        if not _entry_enabled(entry):
            continue
        # 与 _assemble 的 member_pack 同一规则：装配赢家定归属，平铺赢家记 ""（无包）。
        if entry.name not in skill_packs:
            skill_packs[entry.name] = entry.pack_name or ""

    extension_dirs = [(_base.EXTENSIONS_DIR_DEFAULT, "user")]
    if project and "extensions" in trusted:
        extension_dirs.insert(0, (project["extensions"], "project"))
    mcp = discover_mcp(extension_dirs)
    python = discover_python_extensions(extension_dirs)

    animations_dir = project["animations"] if project and "animations" in trusted else None
    return ExtensionDiscovery(
        commands=commands, skills=skills, skill_sources=skill_sources,
        skill_packs=skill_packs,
        pack_info=pack_infos(entries),
        mcp=mcp, python=python, animations_dir=animations_dir,
    )


__all__ = [
    "BUILTIN_COMMAND_NAMES", "BUILTIN_SKILLS_DIR", "COMMAND_NAME", "COMMAND_NAME_RE",
    "COMMANDS_DIR_DEFAULT", "CustomCommand", "EXTENSIONS_DIR_DEFAULT",
    "ExtensionDiscovery", "GOAL_MODE_PROMPT_FILE", "MCP_CALL_TIMEOUT_FALLBACK",
    "MCP_NAME_PATTERN", "MODES_DIR", "McpExtension", "PLAN_MODE_PROMPT_FILE",
    "PackSkills", "RESERVED_MODE_IDS", "SKILLS_ROOT_DEFAULT", "SKILL_SUPPORT_DIRS",
    "SettingsLike", "SkillPack", "WorkModeContext", "WorkModeDecision",
    "WorkModeRuntime", "WorkModeSpec", "_SkillEntry", "_assemble", "_bridge",
    "_builtin_mode_prompt", "_declarative_runtime", "_entry_enabled",
    "_frontmatter", "_is_dir_quiet", "_loop", "_loop_lock", "_mcp_loop",
    "_mcp_sessions", "_open_mcp", "_pack_description", "_pairs",
    "_parse_mode_file", "_scan_skills", "_session_kwargs", "_sessions_lock",
    "_skill_name", "_windows_stdio_params", "add_mcp_server",
    "builtin_work_modes", "build_skills", "close_mcp_sessions",
    "discover_commands", "discover_extensions", "discover_mcp", "discover_modes",
    "force_close_mcp_sessions", "iter_mode_files", "iter_skill_dirs",
    "make_create_tools", "mcp_timeout", "open_mcp_tools", "pack_infos",
    "git_project_root", "parse_mode_order", "probe_mcp", "project_dirs", "project_root",
    "remove_mcp_server", "resolve_user_skill_dirs", "sort_modes",
    "toggle_extension", "toggle_mode",
]
