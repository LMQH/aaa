"""角色运行时支撑：模型绑定解析、系统提示词块、工具范围收窄与自动技能。"""

from __future__ import annotations

from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from agno.tools.function import Function

from ..model.catalog import Ambiguous, Resolved, resolve_of
from ..model.governance import (
    MODEL_KIND_CHAT,
    ROLE_CHAT,
    ROLE_SUBAGENT,
    SERVICE_AGENT,
    THINKING_DEFAULT,
    THINKING_LEVELS,
    ModelGovernance,
    ModelTargetUnavailableError,
    ResolvedTarget,
    TableEntry,
    resolve_direct,
    resolve_role,
    resolve_table,
)
from ..roles import MODEL_AUTO, ROLE_TIERS, AgentRole


def _parse_direct_ref(catalog, text: str):
    """解析角色直绑模型 `provider/model[:thinking]`，避免含冒号模型名被误切。"""
    resolved = resolve_of(catalog, text, kind=MODEL_KIND_CHAT)
    if isinstance(resolved, Resolved):
        return resolved, THINKING_DEFAULT
    if ":" in text:
        head, suffix = text.rsplit(":", 1)
        if suffix in THINKING_LEVELS:
            candidate = resolve_of(catalog, head, kind=MODEL_KIND_CHAT)
            if isinstance(candidate, Resolved):
                return candidate, suffix
    return resolved, THINKING_DEFAULT


def resolve_role_target(
    role: Optional[AgentRole],
    scenario: str,
    gov: ModelGovernance,
    catalog: Any,
    secret_default_ref: Optional[Any] = None,
) -> ResolvedTarget:
    """按角色定义解析执行目标；主身份场景默认走 chat，子代理场景默认走 subagent。"""
    default_type = ROLE_CHAT if scenario == "main" else ROLE_SUBAGENT
    service_type = SERVICE_AGENT
    model = (getattr(role, "model", MODEL_AUTO) or MODEL_AUTO).strip()
    if not role or not model or model == MODEL_AUTO:
        return resolve_role(default_type, gov, catalog, secret_default_ref)
    upper = model.upper()
    if upper in ROLE_TIERS:
        table = upper.lower()
        return resolve_table(
            table, gov, catalog, secret_default_ref,
            service_type=service_type, role_id=default_type,
        )
    resolved, thinking = _parse_direct_ref(catalog, model)
    if isinstance(resolved, Ambiguous):
        names = "、".join(ref.display for ref in resolved.candidates)
        raise ModelTargetUnavailableError(
            f"角色 {role.id} 的模型引用有歧义：{model} 命中 {names}，请加渠道前缀。"
        )
    if not isinstance(resolved, Resolved):
        raise ModelTargetUnavailableError(f"角色 {role.id} 绑定的模型不可用：{model}")
    return resolve_direct(
        TableEntry(resolved.ref.provider, resolved.ref.model_id, thinking),
        MODEL_KIND_CHAT,
        service_type,
        catalog,
        role_id=default_type,
    )


def _skill_body(skills: Any, skill_name: str) -> str:
    if skills is None:
        return ""
    try:
        skill = skills.get_skill(skill_name)
    except Exception:
        skill = None
    if skill is None:
        return ""
    return str(getattr(skill, "instructions", "") or "").strip()


def role_prompt_block(role: Optional[AgentRole], skills: Any = None) -> str:
    """生成注入系统提示词的角色身份块；职责说明书与自动加载技能为空时返回空串。"""
    if role is None:
        return ""
    parts: List[str] = []
    instructions = (role.instructions or "").strip()
    if instructions:
        parts.append(instructions)
    for name in role.skills:
        body = _skill_body(skills, name)
        if body:
            parts.append(f'<skill name="{name}">\n{body}\n</skill>')
    if not parts:
        return ""
    return f'<role name="{role.id}">\n' + "\n\n".join(parts) + "\n</role>"


def role_skill_text(role: Optional[AgentRole], skills: Any) -> str:
    """只拼自动加载技能正文（子代理用途）；没有技能返回空串。"""
    if role is None or not role.skills:
        return ""
    parts: List[str] = []
    for name in role.skills:
        body = _skill_body(skills, name)
        if body:
            parts.append(f'<skill name="{name}">\n{body}\n</skill>')
    return "\n\n".join(parts)


def flatten_tools(tools: Iterable[Any]) -> Dict[str, Any]:
    """把工具包与独立函数展开成 名称→函数 映射，便于角色工具范围取交集。"""
    result: Dict[str, Any] = {}
    for tool in tools:
        functions = getattr(tool, "functions", None)
        if functions:
            for name, fn in functions.items():
                result[str(name)] = fn
        elif isinstance(tool, Function):
            result[tool.name] = tool
        else:
            try:
                fn = Function.from_callable(tool)
            except Exception:
                continue
            result[fn.name] = fn
    return result


def select_tools(tools: Sequence[Any], role: Optional[AgentRole]) -> Tuple[List[Any], Tuple[str, ...]]:
    """按角色声明的工具范围收窄工具；未声明（None）保持原工具面。返回 (工具, 缺失名)。"""
    if role is None or role.tools is None:
        return list(tools), ()
    available = flatten_tools(tools)
    chosen: List[Any] = []
    missing: List[str] = []
    seen = set()
    for name in role.tools:
        if name in seen:
            continue
        seen.add(name)
        if name in available:
            chosen.append(available[name])
        else:
            missing.append(name)
    return chosen, tuple(missing)
