"""技能与技能包：发现、装配、包视图与用户技能目录解析。

发现、披露与读取（`get_skill_instructions` / `get_skill_reference` /
`get_skill_script`）由 Agno 原生承担；aaa 在装配点把脚本清单扩展到 `bin/`，
`get_skill_script` 只读，脚本执行统一走受沙箱与审批约束的 `run_shell_command`。
技能包是根下分组目录的视图：`PACK.md` 给描述，`.disabled` 整包停用。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
from xml.sax.saxutils import escape as _xml_escape

from agno.skills import Skills
from agno.skills.loaders.local import LocalSkills
from agno.skills.utils import read_file_safe
from agno.tools.function import Function

from ..config.paths import USER_SKILLS_DEFAULT
from ..config.settings import parse_skill_dirs
from . import _base
from ._base import (
    SettingsLike,
    _frontmatter,
    _is_dir_quiet,
    _pairs,
)


@dataclass(frozen=True)
class SkillPack:
    """技能包：根下的一个分组目录；`PACK.md` 给描述，`.disabled` 整包停用。

    包是目录组织投射出的视图：包名就是目录名，成员是包内任意深度的技能，
    平铺在根上的技能不属于任何包。
    """

    name: str
    path: Path
    description: str = ""
    enabled: bool = True
    members: Tuple[str, ...] = ()


@dataclass(frozen=True)
class _SkillEntry:
    """一个待装配的技能目录：路径、来源、生效名与所属包。"""

    path: Path
    source: str
    name: str
    pack_name: Optional[str]
    pack_dir: Optional[Path]


SKILL_SUPPORT_DIRS = frozenset({"references", "scripts", "templates", "assets"})
_SKILL_BLOCK_RE = re.compile(r"<skill>\n.*?\n</skill>\n?", re.DOTALL)


def iter_skill_dirs(root: Path) -> List[Path]:
    """任意深度找技能目录：含 `SKILL.md` 的目录是技能，且不再下钻。

    点目录与符号链接目录跳过；没有 `SKILL.md` 的分组目录（技能包）继续下钻；
    技能自身的 `references/` 等支持目录因「含 SKILL.md 即止」不会成为技能根。
    """
    found: List[Path] = []

    def walk(directory: Path) -> None:
        try:
            children = sorted(directory.iterdir())
        except OSError:
            return
        if any(child.name == "SKILL.md" and child.is_file() for child in children):
            found.append(directory)
            return
        for child in children:
            if child.name.startswith(".") or child.name in SKILL_SUPPORT_DIRS:
                continue
            if child.is_dir() and not child.is_symlink():
                walk(child)

    walk(root)
    return found


def _is_manual_only(skill) -> bool:
    """frontmatter 的 `disable-model-invocation: true`：仅限用户手动 `$<技能名>` 调用。"""
    try:
        meta, _ = _frontmatter(
            (Path(skill.source_path) / "SKILL.md").read_text(encoding="utf-8", errors="replace")
        )
    except (OSError, UnicodeError):
        return False
    raw = meta.get("disable-model-invocation", meta.get("disable_model_invocation"))
    return str(raw).strip().lower() in ("true", "yes", "1")


def _pack_description(pack_dir: Path) -> str:
    """包目录里 `PACK.md` 的 `description`；缺失或读不了时为空串。"""
    try:
        meta, _ = _frontmatter((pack_dir / "PACK.md").read_text(encoding="utf-8", errors="replace"))
    except (OSError, UnicodeError):
        return ""
    return str(meta.get("description") or "").strip()


class PackSkills(Skills):
    """带技能包视图的技能束：索引里每个包渲染成「名字 + 描述 + 成员名单」。

    names-only：包内技能的描述不进索引，但名字全部保留——
    模型不会主动二次发现索引里消失的东西，名字可见即可直接
    `get_skill_instructions(成员名)`。技能脚本只读展示与读取；
    执行统一走 `run_shell_command`（不提供独立执行通道）。
    仅在装配点使用，不改 Agno 的执行路径。
    """

    def __init__(self, loaders, *, member_pack: Dict[str, str],
                 packs: Sequence[SkillPack]):
        super().__init__(loaders)
        self._member_pack = member_pack
        self._packs = list(packs)
        self._extend_bin_scripts()
        self._manual_skills = frozenset(
            name for name, skill in self._skills.items() if _is_manual_only(skill)
        )

    def _extend_bin_scripts(self) -> None:
        """脚本清单不止 scripts/：bin/ 下的文件同样递归列入（路径相对技能根）。"""
        for skill in self._skills.values():
            base = Path(skill.source_path).resolve()
            bin_dir = base / "bin"
            if not bin_dir.is_dir():
                continue
            existing = list(skill.scripts or [])
            for path in sorted(bin_dir.rglob("*")):
                if not path.is_file():
                    continue
                rel = path.relative_to(base)
                if any(part.startswith(".") for part in rel.parts):
                    continue
                entry = rel.as_posix()
                if entry not in existing:
                    existing.append(entry)
            skill.scripts = sorted(existing)

    def get_tools(self) -> List[Function]:
        tools = super().get_tools()
        for fn in tools:
            if getattr(fn, "name", "") == "get_skill_script":
                fn.description = (
                    "Read a script from a skill (read only). "
                    "To execute a script, use run_shell_command with its absolute path."
                )
        return tools

    def _get_skill_instructions(self, skill_name: str) -> str:
        if skill_name in self._manual_skills:
            return json.dumps({
                "error": f"Skill '{skill_name}' 仅限手动调用（请用 $<技能名> 或 ¥<技能名> 显式触发），模型不能主动读取",
                "skill_name": skill_name,
                "manual_only": True,
            }, ensure_ascii=False)
        result = super()._get_skill_instructions(skill_name)
        try:
            data = json.loads(result)
        except (TypeError, ValueError):
            return result
        skill = self.get_skill(skill_name)
        if skill is not None and isinstance(data, dict) and "skill_path" not in data:
            data["skill_path"] = str(Path(skill.source_path).resolve())
            return json.dumps(data, ensure_ascii=False)
        return result

    def _resolve_skill_script(self, skill, script_path: str) -> Optional[Path]:
        base = Path(skill.source_path).resolve()
        for candidate in (base / "scripts" / script_path, base / script_path):
            try:
                resolved = candidate.resolve()
            except OSError:
                continue
            if resolved.is_file() and resolved.is_relative_to(base):
                return resolved
        return None

    def _get_skill_script(self, skill_name: str, script_path: Optional[str] = None,
                          execute: bool = False, **_: Any) -> str:
        skill = self.get_skill(skill_name)
        if skill is None:
            return json.dumps({
                "error": f"Skill '{skill_name}' not found",
                "available_skills": ", ".join(self.get_skill_names()),
            })
        if not script_path:
            return json.dumps({
                "error": f"A script_path is required to read a script from skill '{skill_name}'",
                "skill_name": skill_name,
                "available_scripts": skill.scripts,
            })
        if script_path not in (skill.scripts or []):
            return json.dumps({
                "error": f"Script '{script_path}' not found in skill '{skill_name}'",
                "available_scripts": skill.scripts,
            })
        script_file = self._resolve_skill_script(skill, script_path)
        if script_file is None:
            return json.dumps({
                "error": f"Invalid script path: '{script_path}'",
                "skill_name": skill_name,
            })
        if execute:
            return json.dumps({
                "error": (
                    "get_skill_script 只读，不执行脚本；请用 run_shell_command "
                    f"运行 {script_file}"
                ),
                "skill_name": skill_name,
                "script_path": script_path,
                "path": str(script_file),
            }, ensure_ascii=False)
        try:
            return json.dumps({
                "skill_name": skill_name,
                "script_path": script_path,
                "path": str(script_file),
                "content": read_file_safe(script_file),
            })
        except Exception as exc:
            return json.dumps({
                "error": f"Error reading script file: {exc}",
                "skill_name": skill_name,
                "script_path": script_path,
            })

    def get_system_prompt_snippet(self) -> str:
        snippet = super().get_system_prompt_snippet()
        if self._manual_skills:
            def drop_manual(match: "re.Match[str]") -> str:
                block = match.group(0)
                found = re.search(r"<name>(.*?)</name>", block)
                if found and found.group(1) in self._manual_skills:
                    return ""
                return block
            snippet = _SKILL_BLOCK_RE.sub(drop_manual, snippet)
        if not self._packs:
            return snippet
        members: Dict[str, List[str]] = {pack.name: [] for pack in self._packs}

        def take(match: "re.Match[str]") -> str:
            block = match.group(0)
            found = re.search(r"<name>(.*?)</name>", block)
            name = found.group(1) if found else ""
            pack_name = self._member_pack.get(name)
            if not pack_name:
                return block
            if pack_name in members:
                members[pack_name].append(name)
            return ""

        stripped = _SKILL_BLOCK_RE.sub(take, snippet)
        pack_lines: List[str] = []
        for pack in self._packs:
            names = sorted(members.get(pack.name) or [])
            if not names:
                continue
            pack_lines.append("  <skillpack>")
            pack_lines.append(f"    <name>{_xml_escape(pack.name)}</name>")
            if pack.description:
                pack_lines.append(f"    <description>{_xml_escape(pack.description)}</description>")
            pack_lines.append(f"    <members>{_xml_escape(', '.join(names))}</members>")
            pack_lines.append("  </skillpack>")
        if not pack_lines:
            return snippet
        note = ("  (<skillpack> 是技能分组：成员照常可用，"
                "用 get_skill_instructions(成员名) 读取正文。)")
        return stripped.replace("</skills_system>", "\n".join([*pack_lines, note, "</skills_system>"]))


def _skill_name(folder: Path) -> str:
    """Agno 生效的技能名：frontmatter 的 `name`，缺省目录名。"""
    try:
        meta, _ = _frontmatter((folder / "SKILL.md").read_text(encoding="utf-8", errors="replace"))
    except (OSError, UnicodeError):
        return folder.name
    return str(meta.get("name") or "").strip() or folder.name


def _scan_skills(skill_dirs) -> List[_SkillEntry]:
    """按给定顺序扫出各根下的技能目录；顺序即来源标签先到先得的顺序。

    平铺 `<根>/<名>/SKILL.md` 是无包技能；更深的技能归 `<根>/<包>/…`，
    包名取根下第一段目录名。
    """
    entries: List[_SkillEntry] = []
    for d, source in _pairs(skill_dirs):
        if not _is_dir_quiet(d):
            continue
        base = Path(d)
        for folder in iter_skill_dirs(base):
            relative = folder.relative_to(base)
            pack_name = relative.parts[0] if len(relative.parts) > 1 else None
            pack_dir = base / pack_name if pack_name else None
            entries.append(_SkillEntry(folder, source, _skill_name(folder), pack_name, pack_dir))
    return entries


def _entry_enabled(entry: _SkillEntry) -> bool:
    """技能自身与所属包的 `.disabled` 标记都看；有任何一个即停用。"""
    return not (entry.path / ".disabled").exists() and (
        entry.pack_dir is None or not (entry.pack_dir / ".disabled").exists()
    )


def _assemble(entries: Sequence[_SkillEntry]) -> Tuple[Optional[Skills], Dict[str, str]]:
    """每个技能目录一个 loader，倒序交给 Agno：后者覆盖，等效先到先得的优先级。"""
    if not entries:
        return None, {}
    sources: Dict[str, str] = {}
    member_pack: Dict[str, str] = {}
    for entry in entries:
        sources.setdefault(entry.name, entry.source)
        # 平铺赢家也登记（记 ""），防止排在后面的包内同名技能认领归属。
        if entry.name not in member_pack:
            member_pack[entry.name] = entry.pack_name or ""
    loaders = [LocalSkills(str(e.path), validate=False) for e in reversed(entries)]
    return PackSkills(loaders, member_pack=member_pack, packs=pack_infos(entries)), sources


def build_skills(skill_dirs) -> Tuple[Optional[Skills], Dict[str, str]]:
    """装配 `agno.skills.Skills`；返回 (技能束, 技能名→来源)。

    发现任意深度：含 `SKILL.md` 的目录是技能且不再下钻；
    平铺是无包技能，`<根>/<包>/…` 归该包，包目录的 `.disabled` 整包停用，
    技能目录的 `.disabled` 停用单个技能。`skill_dirs` 按 [builtin, user…,
    project] 给出：loader 顺序是优先级的倒序，Agno 同名技能「后者覆盖」，
    等效 aaa 的先到先得（project > user > builtin）。校验保持宽容：
    `validate=False`，非法技能跳过而不是中止装配。来源标签先到先得，
    键为 Agno 生效的技能名（frontmatter `name`，缺省目录名）。
    """
    return _assemble([e for e in _scan_skills(skill_dirs) if _entry_enabled(e)])


def pack_infos(entries: Sequence[_SkillEntry]) -> List[SkillPack]:
    """扫到的技能包视图（含停用的包），按首次出现排序；同名技能只计一次。"""
    ordered: Dict[str, SkillPack] = {}
    members: Dict[str, List[str]] = {}
    seen: set = set()
    for entry in entries:
        if entry.name in seen:
            continue
        seen.add(entry.name)
        if entry.pack_name is None:
            continue
        if entry.pack_name not in ordered:
            ordered[entry.pack_name] = SkillPack(
                name=entry.pack_name,
                path=entry.pack_dir,
                description=_pack_description(entry.pack_dir),
                enabled=not (entry.pack_dir / ".disabled").exists(),
            )
            members[entry.pack_name] = []
        members[entry.pack_name].append(entry.name)
    return [replace(pack, members=tuple(members[pack.name])) for pack in ordered.values()]


def resolve_user_skill_dirs(
    settings: Optional[SettingsLike] = None,
    *,
    default_dirs: Optional[Sequence[Path]] = None,
) -> Tuple[Path, ...]:
    """按配置解析用户级技能扫描目录；关闭时返回空元组。

    配置仍为默认值且调用方提供 `default_dirs` 时沿用 `default_dirs`
    （与 `paths.SKILLS_DIRS` 及测试桩保持一致）；自定义值按分隔符解析并展开 `~`。
    """
    fallback = tuple(default_dirs) if default_dirs is not None else (_base.SKILLS_ROOT_DEFAULT,)
    if settings is None:
        return fallback
    if not bool(settings.get("skills.user_enabled")):
        return ()
    raw = str(settings.get("skills.user_dirs") or "").strip()
    if not raw:
        return ()
    if raw == USER_SKILLS_DEFAULT:
        return fallback
    return parse_skill_dirs(raw)
