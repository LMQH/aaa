"""工作模式：内置模式、用户级与已信任项目级声明式模式文件。"""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..extensions.protocol import (
    WorkModeContext,
    WorkModeDecision,
    WorkModeRuntime,
    WorkModeSpec,
)
from . import _base
from ._base import COMMAND_NAME, PACKAGE_DIR, _frontmatter

logger = logging.getLogger(__name__)

# 内置保留名：内置工作模式（default、plan、goal）与内置系统命令；同名模式文件拒绝加载。
# 命令名与 cli.ui.COMMANDS 保持一致，测试钉住两者。
BUILTIN_COMMAND_NAMES = frozenset({
    "help", "config", "provide", "model", "permissions", "mode", "approval", "default", "todos",
    "export", "plugin", "mcp", "skills", "panel", "redo", "edit", "fork", "goal", "work",
    "compact", "usage", "models", "insight", "trust", "memory", "knowledge",
    "session", "new", "restart", "exit", "q", "agents", "roles", "workflow",
})
RESERVED_MODE_IDS = frozenset({"default", "plan", "goal"})
PLAN_MODE_PROMPT_FILE = PACKAGE_DIR / "runtime" / "prompts" / "plan-mode.md"
GOAL_MODE_PROMPT_FILE = PACKAGE_DIR / "runtime" / "prompts" / "goal-mode.md"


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
    layers.append((_base.MODES_DIR, "user"))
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
    layers.append((_base.MODES_DIR, "user"))
    out: List[Tuple[Path, str]] = []
    for d, source in layers:
        if not d.is_dir():
            continue
        for f in sorted(d.glob("*.md")):
            if f.name.startswith("."):
                continue
            out.append((f, source))
    return out
