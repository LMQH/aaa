"""扩展点：自定义斜杠命令、工作模式、插件（MCP）、技能的发现与装配。

三个来源，全部在启动时发现、重启生效（`/plugin` 只改 `.disabled` 标记文件）：
- 命令：`~/.aaa/commands/<name>.md`，一个文件一条命令，正文是提示词模板，
  `$ARGUMENTS` 替换为命令后的剩余文本。
- 工作模式：`~/.aaa/modes/<id>.md` 与项目级 `.aaa/modes/<id>.md`，可选
  frontmatter（name/description/badge/order）+ Markdown 协作提示词正文；
  项目级纳入仓库信任 `modes` 类别，`<id>.md.disabled` 停用。
- 插件：`~/.aaa/extensions/<name>/extension.toml`，`[mcp]` 段声明一个 MCP
  server（stdio 的 `command`，或远程的 `url` + `transport`）；目录里存在
  `.disabled` 标记文件时停用。
- 技能：装配 `agno.skills.Skills`（loader 顺序 = 优先级倒序，后者覆盖）。
  发现、披露与读取（`get_skill_instructions`/`get_skill_reference`/
  `get_skill_script`）由 Agno 原生承担；aaa 在装配点把脚本清单扩展到 `bin/`，
  `get_skill_script` 只读，脚本执行统一走受沙箱与审批约束的 `run_shell_command`。
  技能包：根下的分组目录就是包（平铺是无包），`PACK.md` 给描述，`.disabled`
  整包停用；索引里包渲染成「名字 + 描述 + 成员名单」（names-only，描述省、
  名字不省），包不改技能身份，也不参与仓库信任门控。

MCP 桥接：agno 的 MCPTools 只支持异步上下文，而 aaa 的 agent 是同步运行。
这里用一个常驻后台事件循环连接 server，把每个异步 Function 的入口换成
`run_coroutine_threadsafe(...).result(timeout)` 的同步桥。第三方 MCP 工具
名字统一加 `mcp_` 前缀，确认标记由 runtime 装配点按当前权限模式名单落
（read-only 与 danger-full-access 不问，workspace-write 每次询问）。
"""

import asyncio
import json
import logging
import os
import re
import shlex
import shutil
import threading
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Dict, List, Optional, Protocol, Sequence, Tuple
from xml.sax.saxutils import escape as _xml_escape

from agno.skills import Skills
from agno.skills.loaders.local import LocalSkills
from agno.skills.utils import read_file_safe
from agno.tools.function import Function

from .boundary.policy import set_tool_meta
from .config.paths import (
    COMMANDS_DIR,
    EXTENSIONS_DIR,
    HOME_DIR,
    MODES_DIR,
    USER_SKILLS_DEFAULT,
)
from .config.settings import _toml_value, parse_skill_dirs
from .extensions.loader import PythonExtension, discover_python_extensions
from .extensions.protocol import (
    WorkModeContext,
    WorkModeDecision,
    WorkModeRuntime,
    WorkModeSpec,
)

logger = logging.getLogger(__name__)


class SettingsLike(Protocol):
    def get(self, path: str) -> Any: ...

COMMAND_NAME = re.compile(r"[a-z0-9][a-z0-9_-]*")
MCP_CALL_TIMEOUT_FALLBACK = 120


@dataclass(frozen=True)
class CustomCommand:
    name: str
    path: Path
    template: str
    source: str = "user"


@dataclass(frozen=True)
class McpExtension:
    name: str
    path: Path
    spec: Dict[str, Any]
    enabled: bool
    source: str = "user"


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


def discover_commands(dirs) -> List[CustomCommand]:
    out: List[CustomCommand] = []
    for d, source in _pairs(dirs):
        if not d.is_dir():
            continue
        for f in sorted(d.glob("*.md")):
            if not COMMAND_NAME.fullmatch(f.stem):
                continue
            try:
                text = f.read_text(encoding="utf-8")
            except OSError:
                continue
            out.append(CustomCommand(f.stem, f, text, source))
    return out


# ---------------------------------------------------------------- 工作模式

# 内置保留名：内置工作模式（default、plan、goal）与内置系统命令；同名模式文件拒绝加载。
# 命令名与 cli.ui.COMMANDS 保持一致，测试钉住两者。
BUILTIN_COMMAND_NAMES = frozenset({
    "help", "config", "provide", "model", "permissions", "mode", "approval", "default", "todos",
    "export", "plugin", "mcp", "skills", "panel", "redo", "edit", "fork", "goal", "work",
    "compact", "usage", "models", "insight", "trust", "memory", "knowledge",
    "session", "new", "restart", "exit", "q", "agents", "roles",
})
RESERVED_MODE_IDS = frozenset({"default", "plan", "goal"})
PLAN_MODE_PROMPT_FILE = Path(__file__).parent / "runtime" / "prompts" / "plan-mode.md"
GOAL_MODE_PROMPT_FILE = Path(__file__).parent / "runtime" / "prompts" / "goal-mode.md"


def _builtin_mode_prompt(path: Path, name: str) -> str:
    """读内置工作模式的提示词；不可读时告警并回退空提示词（模式仍注册）。"""
    try:
        return path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError) as exc:
        logger.warning("内置 %s 提示词不可读：%s", name, exc)
        return ""


def builtin_work_modes() -> List[WorkModeSpec]:
    """内置工作模式：default、plan 与 goal（后两者提示词随包文件）。"""
    return [
        WorkModeSpec(
            id="default", name="default", description="默认模式：直接对话与执行，不附加模式指令", badge="",
            order=0, instructions="", source="builtin",
        ),
        WorkModeSpec(
            id="plan", name="plan", description="规划模式：先调研讨论，产出计划确认后再执行",
            badge="PLAN", order=10, instructions=_builtin_mode_prompt(PLAN_MODE_PROMPT_FILE, "plan"),
            source="builtin",
        ),
        WorkModeSpec(
            id="goal", name="goal", description="目标模式：先澄清并批准契约，再无人值守推进到达成",
            badge="GOAL", order=20, instructions=_builtin_mode_prompt(GOAL_MODE_PROMPT_FILE, "goal"),
            source="builtin",
        ),
    ]


def _declarative_runtime(meta: Dict[str, Any]) -> Tuple[Optional[WorkModeRuntime], Optional[str]]:
    """从 Markdown frontmatter 构造声明式运行配置；没有运行字段时返回 None。"""
    keys = ("judge_prompt", "continuation_prompt", "max_turns", "require_contract",
            "no_progress_turns", "completion_marker", "contract_fields")
    if not any(key in meta for key in keys):
        return None, None
    warning = None
    max_turns = None
    if "max_turns" in meta:
        try:
            max_turns = int(str(meta["max_turns"]))
            if max_turns < 1:
                raise ValueError
        except ValueError:
            return None, "max_turns 必须为正整数，已跳过"
    no_progress = 0
    raw_no_progress = meta.get("no_progress_turns")
    if raw_no_progress not in (None, ""):
        try:
            no_progress = max(0, int(str(raw_no_progress)))
        except (TypeError, ValueError):
            warning = warning or f"no_progress_turns（{raw_no_progress!r}）非法，已忽略"
    raw_contract = str(meta.get("require_contract", "false")).strip().lower()
    require_contract = raw_contract in ("1", "true", "yes", "on", "是")
    if not require_contract and raw_contract not in ("0", "false", "no", "off", "否"):
        return None, "require_contract 必须为布尔值，已跳过"
    judge_prompt = str(meta.get("judge_prompt") or "").strip()
    continuation_prompt = str(meta.get("continuation_prompt") or "").strip()
    completion_marker = str(meta.get("completion_marker") or "").strip()

    def after_turn(context: WorkModeContext) -> WorkModeDecision:
        if completion_marker and completion_marker in context.assistant_text:
            return WorkModeDecision("complete", reason="完成标记已出现")
        idle = context.state.get("idle_turns", 0)
        if no_progress and idle >= no_progress:
            return WorkModeDecision("pause", reason=f"连续 {idle} 轮没有工具调用")
        return WorkModeDecision("continue", reason="继续推进", prompt=continuation_prompt)

    def render_status(context: WorkModeContext) -> List[str]:
        data = context.state or {}
        used = int(data.get("turns", 0))
        return [f"轮次 {used}/{context.max_turns or max_turns}"]

    return WorkModeRuntime(
        after_turn=after_turn, render_status=render_status,
        judge_prompt=judge_prompt, continuation_prompt=continuation_prompt,
        max_turns=max_turns, require_contract=require_contract,
        contract_fields=str(meta.get("contract_fields") or "").strip(),
        completion_marker=completion_marker, no_progress_turns=no_progress,
    ), warning


def _parse_mode_file(path: Path, source: str) -> Tuple[Optional[WorkModeSpec], Optional[str]]:
    """解析一个 `<id>.md` 模式文件；返回 (声明, 告警)。无效定义返回 (None, 告警)。"""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        return None, f"工作模式文件不可读，已跳过：{path}（{exc}）"
    mode_id = path.stem
    if not COMMAND_NAME.fullmatch(mode_id):
        return None, f"工作模式名不合法，已跳过：{path}"
    if mode_id in RESERVED_MODE_IDS or mode_id in BUILTIN_COMMAND_NAMES:
        return None, f"工作模式 {mode_id} 与内置保留名冲突，已跳过：{path}"
    meta, body = _frontmatter(text)
    if not body.strip():
        return None, f"工作模式 {mode_id} 正文为空，已跳过：{path}"
    order = 100
    raw_order = meta.get("order")
    warning = None
    if raw_order not in (None, ""):
        try:
            order = int(str(raw_order))
        except (TypeError, ValueError):
            warning = f"工作模式 {mode_id} 的 order（{raw_order!r}）非法，回落 100：{path}"
    runtime, runtime_warning = _declarative_runtime(meta)
    if runtime_warning:
        warning = f"工作模式 {mode_id}：{runtime_warning}：{path}"
        if runtime is None:
            return None, warning
    return WorkModeSpec(
        id=mode_id,
        name=str(meta.get("name") or "").strip() or mode_id,
        description=str(meta.get("description") or "").strip(),
        badge=str(meta.get("badge") or "").strip() or mode_id.upper(),
        order=order,
        instructions=body,
        source=source,
        path=path,
        runtime=runtime,
    ), warning


def discover_modes(
    project: Optional[Dict[str, Path]] = None, *, trusted: frozenset = frozenset(),
) -> Tuple[List[WorkModeSpec], List[str]]:
    """发现工作模式：内置 + 用户级 `~/.aaa/modes/` + 已信任项目级 `.aaa/modes/`。

    返回 (按 `(order, id)` 排序的列表, 发现告警)。同 id 按 project > user
    优先（被覆盖项不报错），同层重名先到先得并记告警；`.disabled` 伴生
    标记（`<id>.md.disabled`）停用单个模式。未信任仓库的项目模式不加载。
    """
    modes: Dict[str, WorkModeSpec] = {}
    warnings: List[str] = []
    layers: List[Tuple[Path, str]] = []
    if project and "modes" in trusted:
        layers.append((project["modes"], "project"))
    layers.append((MODES_DIR, "user"))
    for d, source in layers:
        if not d.is_dir():
            continue
        seen_in_layer: set = set()
        for f in sorted(d.glob("*.md")):
            if f.name.startswith("."):
                continue
            if (d / (f.name + ".disabled")).exists():
                continue
            spec, warning = _parse_mode_file(f, source)
            if warning:
                warnings.append(warning)
            if spec is None:
                continue
            if spec.id in seen_in_layer:
                warnings.append(f"工作模式 {spec.id} 在 {source} 层重名，先到先得：{f}")
                continue
            seen_in_layer.add(spec.id)
            # 后扫的层撞上先扫的层（project 已收）时静默跳过：优先级已定，不算告警。
            modes.setdefault(spec.id, spec)
    merged = sorted([*builtin_work_modes(), *modes.values()], key=lambda s: (s.order, s.id))
    return merged, warnings


def parse_mode_order(raw: Any) -> Tuple[str, ...]:
    """解析 `modes.order`：逗号/分号/空白分隔的启用模式 id 顺序。"""
    text = str(raw or "").strip()
    if not text:
        return ()
    return tuple(dict.fromkeys(
        part for part in re.split(r"[,;\s]+", text) if part
    ))


def sort_modes(modes: Sequence[Any], order_spec: Any = "") -> List[Any]:
    """按 `modes.order` 排序：列出项优先，其余按 `(order, id)` 兜底。"""
    items = list(modes)
    listed = {mode_id: index for index, mode_id in enumerate(parse_mode_order(order_spec))}
    return sorted(items, key=lambda mode: (
        (0, listed[mode.id], 0, mode.id) if mode.id in listed
        else (1, 0, mode.order, mode.id)
    ))


def toggle_mode(path: Path) -> bool:
    """切换工作模式启停：增删 `<文件>.disabled` 伴生标记；返回切换后的启用状态。"""
    marker = path.parent / (path.name + ".disabled")
    if marker.exists():
        marker.unlink()
        return True
    marker.write_text("", encoding="utf-8")
    return False


def iter_mode_files(
    project: Optional[Dict[str, Path]] = None, *, trusted: frozenset = frozenset(),
) -> List[Tuple[Path, str]]:
    """列全部模式声明文件（含已停用）：`/plugin` 管理入口用，与加载态无关。

    返回 (路径, 来源)；已信任项目级在前。停用项照常列出，才能在重启后
    重新启用。
    """
    layers: List[Tuple[Path, str]] = []
    if project and "modes" in trusted:
        layers.append((project["modes"], "project"))
    layers.append((MODES_DIR, "user"))
    out: List[Tuple[Path, str]] = []
    for d, source in layers:
        if not d.is_dir():
            continue
        for f in sorted(d.glob("*.md")):
            if f.name.startswith("."):
                continue
            out.append((f, source))
    return out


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


# ---------------------------------------------------------------- 技能包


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


# ---------------------------------------------------------------- 技能装配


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


def _is_dir_quiet(d) -> bool:
    try:
        return Path(d).is_dir()
    except OSError:
        return False


def discover_mcp(dirs) -> List[McpExtension]:
    out: List[McpExtension] = []
    for d, source in _pairs(dirs):
        if not d.is_dir():
            continue
        for sub in sorted(d.iterdir()):
            manifest = sub / "extension.toml"
            if not sub.is_dir() or not manifest.is_file():
                continue
            try:
                data = tomllib.loads(manifest.read_text(encoding="utf-8"))
            except (OSError, tomllib.TOMLDecodeError):
                continue
            spec = data.get("mcp")
            if not isinstance(spec, dict) or not (spec.get("command") or spec.get("url")):
                continue
            out.append(McpExtension(
                name=sub.name, path=sub, spec=spec,
                enabled=not (sub / ".disabled").exists(),
                source=source,
            ))
    return out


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
    command_dirs = ([(project["commands"], "project")] if project else []) + [(COMMANDS_DIR_DEFAULT, "user")]
    commands: Dict[str, CustomCommand] = {}
    for command in discover_commands(command_dirs):
        commands.setdefault(command.name, command)

    skill_dirs = (
        ([(project["skills"], "project")] if project and "skills" in trusted else [])
        + [(d, "user") for d in skills_user_dirs]
        + [(BUILTIN_SKILLS_DIR, "builtin")]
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

    extension_dirs = [(EXTENSIONS_DIR_DEFAULT, "user")]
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


def toggle_extension(path: Path) -> bool:
    """切换插件启停：增删 `.disabled` 标记；返回切换后的启用状态。"""
    marker = path / ".disabled"
    if marker.exists():
        marker.unlink()
        return True
    path.mkdir(parents=True, exist_ok=True)
    marker.write_text("", encoding="utf-8")
    return False


# ---------------------------------------------------------------- MCP 桥接

_loop: Optional[asyncio.AbstractEventLoop] = None
_loop_lock = threading.Lock()
# 已打开并保持的 MCP 会话（MCPTools 实例）；退出时逐一显式关闭。
_mcp_sessions: List = []
_sessions_lock = threading.Lock()


def _mcp_loop() -> asyncio.AbstractEventLoop:
    """MCP 会话的常驻事件循环：后台线程里跑，进程生命周期一致。"""
    global _loop
    with _loop_lock:
        if _loop is None:
            _loop = asyncio.new_event_loop()
            threading.Thread(target=_loop.run_forever, daemon=True, name="aaa-mcp").start()
        return _loop


def _bridge(entrypoint, timeout: float):
    """把异步 MCP 工具入口换成同步桥：调度回 MCP 事件循环并等待结果。"""
    def run(**kwargs):
        fut = asyncio.run_coroutine_threadsafe(entrypoint(**kwargs), _mcp_loop())
        return fut.result(timeout=timeout)
    run.__name__ = getattr(entrypoint, "__name__", "mcp_tool").rsplit(".", 1)[-1]
    return run


def _windows_stdio_params(command: str, env: Dict[str, str]):
    """Windows 上按 Windows 规则拆 MCP 启动命令，换成 Agno 的结构化参数。

    Agno 的 `command=` 用 POSIX 规则拆词：Windows 路径里的反斜杠会被当转义符吃掉，
    带盘符的绝对路径还会被判成非法命令，连接必然失败。这里保留反斜杠、去掉分段两端的
    引号后再交给它；进程怎么启动仍由 MCP SDK 决定（它自己会把 .cmd/.bat 经 cmd /c 启动）。
    """
    from mcp import StdioServerParameters
    from mcp.client.stdio import get_default_environment

    if any(char in command for char in "&|;`$()"):
        raise ValueError("MCP 命令不能包含 shell 元字符")
    parts = []
    for raw in shlex.split(command, posix=False):
        if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
            raw = raw[1:-1]
        parts.append(raw)
    if not parts:
        raise ValueError("MCP 命令为空")
    return StdioServerParameters(
        command=parts[0], args=parts[1:], env={**get_default_environment(), **env}
    )


def _session_kwargs(spec: Dict[str, Any], timeout: float) -> Dict[str, Any]:
    """按 [mcp] 声明构造 MCPTools 连接参数：url 优先，Windows 走结构化 stdio。"""
    env = (
        {str(k): str(v) for k, v in spec["env"].items()}
        if isinstance(spec.get("env"), dict)
        else {}
    )
    kwargs: Dict[str, Any] = {"timeout_seconds": int(timeout)}
    if spec.get("url"):
        kwargs["url"] = spec["url"]
        if spec.get("transport"):
            kwargs["transport"] = spec["transport"]
    elif os.name == "nt":
        kwargs["server_params"] = _windows_stdio_params(str(spec["command"]), env)
    else:
        kwargs["command"] = str(spec["command"])
        if env:
            kwargs["env"] = env
    return kwargs


def probe_mcp(ext: McpExtension, timeout: float) -> Tuple[bool, str]:
    """连接一次并立即关闭：返回（成功, 描述）。只测连通性，不注册工具。"""
    from agno.tools.mcp import MCPTools

    spec = ext.spec
    if not isinstance(spec, dict) or not (spec.get("command") or spec.get("url")):
        return False, "声明缺少 command 或 url"

    async def _probe() -> int:
        async with MCPTools(**_session_kwargs(spec, timeout)) as mcp_tools:
            return len(mcp_tools.functions)

    try:
        count = asyncio.run_coroutine_threadsafe(_probe(), _mcp_loop()).result(timeout=timeout + 10)
    except Exception as exc:
        reason = str(exc) or exc.__class__.__name__
        return False, f"连接失败：{reason}"
    return True, f"连接成功，发现 {count} 个工具"


def open_mcp_tools(exts: List[McpExtension], timeout: float) -> Tuple[List[Function], List[str]]:
    """连接启用的 MCP 插件，返回（同步桥接后的 Function 列表, 失败名单）。

    连接失败只记名字不中断启动；桥接超时与连接共用 `timeout`（秒）。
    """
    from agno.tools.mcp import MCPTools

    functions: List[Function] = []
    failed: List[str] = []
    for ext in exts:
        if not ext.enabled:
            continue
        try:
            kwargs = _session_kwargs(ext.spec, timeout)
            mcp_tools, readonly_map = asyncio.run_coroutine_threadsafe(
                _open_mcp(kwargs, MCPTools), _mcp_loop()
            ).result(timeout=timeout + 10)
        except Exception:
            failed.append(ext.name)
            continue
        for raw_name, f in mcp_tools.functions.items():
            f.entrypoint = _bridge(f.entrypoint, timeout)
            f.name = f"mcp_{f.name}"[:64]
            f.requires_confirmation = True
            set_tool_meta(f, read_only=bool(readonly_map.get(raw_name, False)))
            functions.append(f)
    return functions, failed


async def _open_mcp(kwargs: Dict[str, Any], mcp_tools_cls):
    """打开 MCP 会话并保持，同时采集各工具的 `annotations.readOnlyHint` 元数据。"""
    mcp_tools = mcp_tools_cls(**kwargs)
    await mcp_tools.__aenter__()
    # 进入即登记：即使调用方等待超时拿不到返回值，退出清理也能关到它。
    with _sessions_lock:
        _mcp_sessions.append(mcp_tools)
    readonly_map: Dict[str, bool] = {}
    session = getattr(mcp_tools, "session", None)
    if session is not None and hasattr(session, "list_tools"):
        try:
            listed = await session.list_tools()
            items = listed if isinstance(listed, list) else getattr(listed, "tools", ())
            prefix = f"{mcp_tools.tool_name_prefix}_" if getattr(mcp_tools, "tool_name_prefix", None) else ""
            for tool in items or ():
                annotations = getattr(tool, "annotations", None)
                hint = getattr(annotations, "readOnlyHint", None)
                if hint is None and isinstance(annotations, dict):
                    hint = annotations.get("readOnlyHint")
                readonly_map[prefix + tool.name] = hint is True
        except Exception:
            pass
    return mcp_tools, readonly_map


def close_mcp_sessions(timeout: float = 10.0) -> None:
    """关闭全部已打开的 MCP 会话；进程退出清理用，失败不抛、可重复调用。"""
    with _sessions_lock:
        sessions, _mcp_sessions[:] = _mcp_sessions[:], []
    if not sessions:
        return
    loop = _mcp_loop()
    for mcp_tools in sessions:
        try:
            asyncio.run_coroutine_threadsafe(
                mcp_tools.__aexit__(None, None, None), loop
            ).result(timeout=timeout)
        except Exception:
            pass


def force_close_mcp_sessions(timeout: float = 0.5) -> None:
    """强退路径的有界 MCP 关停：短超时内尽力关闭，绝不因卡死服务阻塞退出。"""
    close_mcp_sessions(timeout=timeout)


COMMANDS_DIR_DEFAULT = COMMANDS_DIR
EXTENSIONS_DIR_DEFAULT = EXTENSIONS_DIR

MCP_NAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def add_mcp_server(name: str, *, command: str = "", url: str = "") -> Path:
    """在用户扩展目录新建 `<name>/extension.toml`（[mcp] 段）；返回声明文件路径。

    名称非法或目录已存在时抛 ValueError；`url` 与 `command` 至少给一个，url 优先。
    """
    if not MCP_NAME_PATTERN.fullmatch(name or ""):
        raise ValueError("名称只能用字母、数字与 . _ -，且以字母或数字开头")
    if not url and not command:
        raise ValueError("需要启动命令或 url")
    base = EXTENSIONS_DIR_DEFAULT / name
    if base.exists():
        raise ValueError(f"{base} 已存在")
    lines = ["[mcp]"]
    if url:
        lines.append(f"url = {_toml_value(url)}")
    else:
        lines.append(f"command = {_toml_value(command)}")
    manifest = base / "extension.toml"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return manifest


def remove_mcp_server(path: Path) -> None:
    """删除用户级 MCP 插件目录（声明与 .disabled 标记一并移除）。"""
    shutil.rmtree(path)


SKILLS_ROOT_DEFAULT = HOME_DIR / "skills"
BUILTIN_SKILLS_DIR = Path(__file__).parent / "builtin_skills"
COMMAND_NAME_RE = COMMAND_NAME


def resolve_user_skill_dirs(
    settings: Optional["SettingsLike"] = None,
    *,
    default_dirs: Optional[Sequence[Path]] = None,
) -> Tuple[Path, ...]:
    """按配置解析用户级技能扫描目录；关闭时返回空元组。

    配置仍为默认值且调用方提供 `default_dirs` 时沿用 `default_dirs`
    （与 `paths.SKILLS_DIRS` 及测试桩保持一致）；自定义值按分隔符解析并展开 `~`。
    """
    fallback = tuple(default_dirs) if default_dirs is not None else (SKILLS_ROOT_DEFAULT,)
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


def make_create_tools(settings: Optional["SettingsLike"] = None):
    """agent 创建插件的写入口：`create_plugin`（命令/MCP/工作模式）与 `create_skill`（技能）。

    `create_plugin` 写 `~/.aaa`；`create_skill` 写当前生效的首个用户级技能目录
    （用户级技能关闭时拒绝创建）。逐次确认由 `requires_confirmation` 保证；写入后提示重启生效。
    """
    def create_plugin(kind: str, name: str, content: str) -> str:
        """安装一个 aaa 插件：自定义命令、MCP 插件或工作模式。

        Args:
            kind: "command"（自定义斜杠命令）、"extension"（MCP 插件）或
                "mode"（工作模式：可选 frontmatter + Markdown 正文提示词）。
            name: 插件名；须为 [a-z0-9][a-z0-9_-]*，且不与内置命令或内置
                工作模式（default、plan、goal）重名。
            content: 文件全文——command 是提示词模板；extension 是含 [mcp]
                段的 TOML；mode 是工作模式文件全文。
        """
        if kind not in ("command", "extension", "mode"):
            return f"未知类型：{kind}（应为 command、extension 或 mode）"
        if not COMMAND_NAME_RE.fullmatch(name or ""):
            return f"名称不合法：{name}（须为 [a-z0-9][a-z0-9_-]*）"
        if not content or not content.strip():
            return "内容为空。"
        try:
            if kind == "command":
                target = COMMANDS_DIR_DEFAULT / f"{name}.md"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
            elif kind == "mode":
                if name in RESERVED_MODE_IDS or name in BUILTIN_COMMAND_NAMES:
                    return f"名称 {name} 是内置保留名，不能用作工作模式。"
                target = MODES_DIR / f"{name}.md"
                target.parent.mkdir(parents=True, exist_ok=True)
                tmp = target.with_name(target.name + ".tmp")
                tmp.write_text(content, encoding="utf-8")
                os.replace(tmp, target)
            else:
                parsed = tomllib.loads(content)
                if not isinstance(parsed.get("mcp"), dict) or not (
                    parsed["mcp"].get("command") or parsed["mcp"].get("url")
                ):
                    return "TOML 缺少 [mcp] 段或其中没有 command/url。"
                target = EXTENSIONS_DIR_DEFAULT / name / "extension.toml"
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
        except (OSError, tomllib.TOMLDecodeError) as exc:
            return f"创建失败：{exc}"
        if kind == "mode":
            hint = "重启后即可用 /%s 切入该工作模式" % name
        elif kind == "command":
            hint = "重启后即可使用 /%s" % name
        else:
            hint = "重启生效；/plugin 可见"
        return f"已创建 {kind}:{name} → {target}。{hint}。"

    def create_skill(name: str, content: str, force: bool = False) -> str:
        """安装一个技能到当前配置的用户级技能目录（默认当前 Agent 的 `skills/<name>/SKILL.md`）。

        Args:
            name: 技能名，[a-z0-9][a-z0-9_-]*；与目录名一致。
            content: SKILL.md 全文，必须以 YAML frontmatter 开头并含 name 与
                description（description 说明什么场景该读它）。
            force: 同名技能已存在时是否覆盖（默认拒绝，避免静默改写已有技能）。
        """
        if settings is not None:
            dirs = resolve_user_skill_dirs(settings, default_dirs=(SKILLS_ROOT_DEFAULT,))
            if not dirs:
                return (
                    "用户级技能发现已关闭（skills.user_enabled=false），无法创建用户级技能。"
                    "请先在 /config 中启用 skills.user_enabled 并确认 skills.user_dirs。"
                )
            skills_root = dirs[0]
        else:
            skills_root = SKILLS_ROOT_DEFAULT
        if not COMMAND_NAME_RE.fullmatch(name or ""):
            return f"名称不合法：{name}（须为 [a-z0-9][a-z0-9_-]*）"
        if not content or not content.strip():
            return "内容为空。"
        meta, body = _frontmatter(content)
        if not body.strip():
            return "缺少正文：frontmatter 之后应有技能内容。"
        if meta.get("name") != name:
            return f"frontmatter 的 name（{meta.get('name')!r}）须与技能名一致：{name}"
        if not meta.get("description"):
            return "frontmatter 缺少 description（说明什么场景该读这个技能）。"
        target = skills_root / name / "SKILL.md"
        if target.exists() and not force:
            return f"技能 {name} 已存在（{target}）。要覆盖请带 force=true，并先向用户确认。"
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        except OSError as exc:
            return f"创建失败：{exc}"
        return f"已创建 skill:{name} → {target}。重启生效；/skills 可见，模型可用 get_skill_instructions 读取。"

    create_plugin_fn = Function(
        name="create_plugin",
        description=(
            "安装 aaa 插件：kind=command 装自定义斜杠命令（提示词模板），"
            "kind=extension 装 MCP 插件（[mcp] 段的 TOML），kind=mode 装工作模式"
            "（可选 frontmatter + Markdown 协作提示词，重启后 /<名> 切入）。"
            "安装需用户确认，重启 aaa 生效。"
        ),
        entrypoint=create_plugin,
        requires_confirmation=True,
    )
    create_skill_fn = Function(
        name="create_skill",
        description=(
            "安装 aaa 技能：把 SKILL.md 全文（frontmatter 含 name/description）写到"
            "当前配置的用户级技能目录（默认当前 Agent 的 skills/<名>/；用户级技能关闭时拒绝创建）。"
            "同名已存在时默认拒绝（force=true 覆盖，需先向用户确认）。"
            "安装需用户确认，重启 aaa 生效。"
        ),
        entrypoint=create_skill,
        requires_confirmation=True,
    )
    return create_plugin_fn, create_skill_fn


def mcp_timeout(settings: SettingsLike) -> float:
    try:
        return float(settings.get("extensions.mcp_timeout"))
    except Exception:
        return MCP_CALL_TIMEOUT_FALLBACK
