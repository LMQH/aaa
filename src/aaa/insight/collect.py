"""只读采集上下文十层构成；不装配执行体、不实例化记忆引擎、不写库。"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, List, Optional

from ..boundary.policy import APPROVAL_ON_REQUEST, sandbox_policy
from ..config.paths import APPEND_SYSTEM_PROMPT_FILE, SYSTEM_PROMPT_FILE
from ..context.params import compact_threshold, resolve_small_model_profile
from ..memory.host import MemoryHost
from ..runtime.agent import (
    blueprint_of,
    extension_prompt_blocks,
    skills_for_mode,
    system_instructions,
    tool_names,
    tools_for_policy,
)
from ..runtime.prompt import project_instructions
from ..runtime.roles import role_prompt_block
from .tokens import (
    CountResult,
    count_text,
    count_tool_schemas,
    tokenizer_label,
    tool_schema_payloads,
)

_DELEGATION_TOOLS = frozenset({
    "register_delegation", "list_delegations", "delegate_task", "wait_agent", "save_delegation",
})
_WORKFLOW_TOOLS = frozenset({
    "register_workflow", "list_workflows", "run_workflow", "save_workflow",
})
_PLUGIN_CREATE_TOOLS = frozenset({"create_plugin", "create_skill"})
_BUILTIN_CATEGORIES = (
    ("文件", frozenset({
        "read_file", "write_file", "edit_file", "move_file", "delete_file",
        "list_files", "grep", "find",
    })),
    ("命令", frozenset({"run_shell_command", "run_powershell", "job_output", "job_stop"})),
    ("待办", frozenset({"todo_add", "todo_list", "todo_done", "todo_start"})),
    ("委派", _DELEGATION_TOOLS),
    ("Workflow", _WORKFLOW_TOOLS),
    ("技能", frozenset({"get_skill_instructions", "get_skill_reference", "get_skill_script"})),
    ("搜索", frozenset({"web_search", "web_fetch"})),
    ("插件创建", _PLUGIN_CREATE_TOOLS),
)


@dataclass
class Segment:
    group: str  # "fixed" | "history"
    name: str
    en_name: str
    count: CountResult
    source: str
    note: str = ""


@dataclass
class Insight:
    provider: str
    model_id: str
    window: Optional[int]
    compact_at: Optional[int]
    runs_count: int
    usage: dict
    segments: List[Segment]
    memory_status: str
    tokenizer: str
    warnings: List[str] = field(default_factory=list)
    small_model_note: Optional[str] = None


def _field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _text_of(content: Any) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    parts: list[str] = []
    for part in content:
        if isinstance(part, str):
            parts.append(part)
        elif isinstance(part, dict) and part.get("type") == "text":
            parts.append(str(part.get("text") or ""))
    return "\n".join(parts)


def _tool_calls_text(calls: Any) -> tuple[str, int]:
    lines: list[str] = []
    count = 0
    for call in calls or ():
        count += 1
        if isinstance(call, dict):
            fn = call.get("function") or {}
            name = fn.get("name") if isinstance(fn, dict) else None
            args = fn.get("arguments") if isinstance(fn, dict) else None
            name = name or call.get("name") or "?"
        else:
            fn = getattr(call, "function", None)
            name = getattr(fn, "name", None) or getattr(call, "name", "?")
            args = getattr(fn, "arguments", None) or getattr(call, "arguments", None)
        rendered = args if isinstance(args, str) else json.dumps(args, ensure_ascii=False, default=str)
        lines.append(f"{name} {rendered}")
    return "\n".join(lines), count


def _usage_of(run: Any) -> dict:
    metrics = _field(run, "metrics")
    if metrics is None:
        return {}

    def read(key: str) -> int:
        value = _field(metrics, key, 0)
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0

    return {
        "input": read("input_tokens"),
        "output": read("output_tokens"),
        "cached": read("cached_tokens"),
    }


def _window_of(state: Any) -> Optional[int]:
    catalog = getattr(state, "catalog", None)
    if catalog is None:
        return None
    try:
        value = int(catalog.window(state.provider, state.model_id))
    except Exception:
        return None
    return value if value > 0 else None


def _compact_at_of(window: Optional[int], settings: Any) -> Optional[int]:
    if not window or settings is None:
        return None
    try:
        return compact_threshold(window, settings)
    except Exception:
        return None


def _has_file_text(path: Path) -> bool:
    try:
        return bool(path.read_text(encoding="utf-8-sig").strip())
    except OSError:
        return False


def _effective_mode_of(state: Any) -> str:
    """优先取运行时实际生效的沙箱模式（如 plan 强制只读），替身无该方法时退回 state.mode。"""
    resolver = getattr(state, "effective_sandbox_mode", None)
    if callable(resolver):
        try:
            mode = str(resolver() or "").strip()
            if mode:
                return mode
        except Exception:
            pass
    return str(getattr(state, "mode", "") or "")


def _role_of(state: Any) -> Any:
    return getattr(state, "role_obj", None)


def _sandbox_available(state: Any) -> bool:
    sandbox = getattr(state, "sandbox", None)
    if sandbox is None:
        return True
    try:
        return bool(sandbox.probe().available)
    except Exception:
        return False


def _work_mode_prompt(state: Any, collab_mode: str) -> str:
    if collab_mode == "default":
        return ""
    renderer = getattr(state, "work_mode_prompt", None)
    if callable(renderer):
        try:
            return str(renderer(collab_mode) or "").strip()
        except Exception:
            return ""
    return ""


def _active_goal(state: Any) -> str:
    """已批准的目标三节；状态对象不提供时为空。"""
    renderer = getattr(state, "active_goal_sections", None)
    if not callable(renderer):
        return ""
    try:
        return str(renderer() or "").strip()
    except Exception:
        return ""


def _memory_tool_names(memory: Any) -> set[str]:
    if not isinstance(memory, MemoryHost):
        return set()
    specs_fn = getattr(memory, "tool_specs", None)
    if not callable(specs_fn):
        return set()
    try:
        return {spec.name for spec in specs_fn() if getattr(spec, "name", "")}
    except Exception:
        return set()


def _has_memory_guidance(memory: Any) -> bool:
    if not isinstance(memory, MemoryHost):
        return False
    if _memory_tool_names(memory):
        return True
    block_fn = getattr(memory, "prompt_block", None)
    if callable(block_fn):
        try:
            return bool(str(block_fn() or "").strip())
        except Exception:
            return False
    return False


def _has_knowledge_block(knowledge: Any) -> bool:
    builder = getattr(knowledge, "build_context", None)
    if not callable(builder):
        return False
    try:
        return bool(str(builder() or "").strip())
    except Exception:
        return False


def _memory_status(memory: Any) -> str:
    if memory == "builtin":
        return "内置记忆已启用（运行期注入，不落入历史估算）"
    if isinstance(memory, MemoryHost):
        engine_id = getattr(memory, "engine_id", "") or "external"
        return f"外置记忆已启用（{engine_id}，召回按轮注入，不落入历史估算）"
    return "记忆未启用"


def _skill_count(state: Any, skills_bundle: Any) -> int:
    sources = getattr(state, "skill_sources", None)
    if isinstance(sources, dict) and sources:
        return len(sources)
    get_all = getattr(skills_bundle, "get_all_skills", None)
    if callable(get_all):
        try:
            return len(get_all())
        except Exception:
            pass
    raw = getattr(skills_bundle, "_skills", None)
    return len(raw) if isinstance(raw, dict) else 0


def _describe_builtin_tools(payloads: list[dict], memory_tools: set[str]) -> str:
    if not payloads:
        return "无"
    names = {item.get("name", "") for item in payloads}
    tags = [label for label, members in _BUILTIN_CATEGORIES if names & members]
    if memory_tools and (names & memory_tools):
        tags.append("记忆")
    if tags:
        return f"{len(payloads)} 个工具（{' / '.join(tags)}）"
    return f"{len(payloads)} 个工具"


def _describe_custom_tools(payloads: list[dict]) -> str:
    if not payloads:
        return "未接入 MCP 或扩展工具"
    mcp_n = sum(1 for item in payloads if str(item.get("name", "")).startswith("mcp_"))
    ext_n = len(payloads) - mcp_n
    if mcp_n and ext_n:
        return f"{len(payloads)} 个工具（MCP {mcp_n} / 扩展 {ext_n}）"
    if mcp_n:
        return f"{mcp_n} 个 MCP 工具"
    return f"{ext_n} 个扩展工具"


def _base_prompt_source(
    *,
    project_max_chars: int,
    collab_mode: str,
    collab_prompt: str,
    active_goal: str,
    role_id: str = "",
    role_prompt: str = "",
    memory: Any,
    knowledge: Any,
    blocks_text: str,
) -> str:
    parts = ["SYSTEM.md 覆盖" if _has_file_text(SYSTEM_PROMPT_FILE) else "内置指令"]
    if _has_file_text(APPEND_SYSTEM_PROMPT_FILE):
        parts.append("APPEND_SYSTEM.md")
    if project_instructions(project_max_chars):
        parts.append("项目 AGENTS.md")
    if role_prompt:
        parts.append(f"角色 ({role_id})" if role_id else "角色提示")
    if collab_mode != "default" and collab_prompt:
        parts.append(f"工作模式 ({collab_mode})")
    if active_goal:
        parts.append("已批准的目标")
    if _has_memory_guidance(memory):
        parts.append("记忆引导")
    if knowledge is not None and _has_knowledge_block(knowledge):
        parts.append("知识库说明")
    if blocks_text:
        parts.append("扩展提示词块")
    return " + ".join(parts)


def collect(state: Any) -> Insight:
    """采集当前会话的上下文构成；任何一段失败只影响该段（降级为空），不阻断。"""
    warnings: list[str] = []
    agent = state.runnable
    tools = list(getattr(agent, "tools", None) or ())
    memory = getattr(state, "memory", None)
    knowledge = getattr(state, "knowledge", None)
    blueprint = blueprint_of(agent)

    if blueprint is not None:
        window = blueprint.window if blueprint.window > 0 else _window_of(state)
        compact_at = (
            blueprint.compact_at
            if blueprint.compact_at > 0
            else _compact_at_of(window, getattr(state, "settings", None))
        )
        profile = blueprint.profile
        project_max_chars = profile.project_max_chars
        collab_mode = blueprint.work_mode
        collab_prompt = blueprint.work_mode_prompt
        active_goal = blueprint.active_goal
        role_id = blueprint.role_id
        role_prompt = blueprint.role_prompt
        blocks_text = blueprint.extension_blocks
        instructions = blueprint.instructions
        base_note = ""
        if callable(instructions):
            # 外置记忆把 instructions 传成每轮渲染闭包（召回块按轮注入 Agno）；
            # 静态估算用空上下文取正文，召回块每轮变化无法静态计数，构成列注明。
            instructions = instructions(None)
            base_note = "召回块未计入"
        skills_bundle = blueprint.skills_bundle
        memory_tools = set(blueprint.memory_tool_names)
        builtin_names = set(blueprint.builtin_tool_names)
    else:
        window = _window_of(state)
        compact_at = _compact_at_of(window, getattr(state, "settings", None))
        profile = resolve_small_model_profile(window or 0, state.settings)
        project_max_chars = profile.project_max_chars
        effective_mode = _effective_mode_of(state)
        approval = getattr(state, "approval", APPROVAL_ON_REQUEST) or APPROVAL_ON_REQUEST
        sandbox_ok = _sandbox_available(state)
        collab_mode = getattr(state, "work_mode", "default") or "default"
        collab_prompt = _work_mode_prompt(state, collab_mode)
        active_goal = _active_goal(state)
        role = _role_of(state)
        role_id = str(getattr(role, "id", "") or "")
        role_prompt = role_prompt_block(role, getattr(state, "plugin_skills", None))

        instructions = system_instructions(
            effective_mode, tools, memory, knowledge,
            project_max_chars=project_max_chars,
            approval=approval,
            sandbox_available=sandbox_ok,
            work_mode=collab_mode,
            work_mode_prompt=collab_prompt,
            active_goal=active_goal,
            role_prompt=role_prompt,
            compact=profile.active,
        )
        base_note = ""
        if callable(instructions):
            instructions = instructions(None)
            base_note = "召回块未计入"
        blocks_text = (
            ""
            if profile.active
            else extension_prompt_blocks(
                getattr(state, "extension_registry", None), effective_mode,
                cap=project_max_chars,
                work_mode=collab_mode,
            )
        )
        if blocks_text:
            instructions = f"{instructions}\n\n{blocks_text}"

        skills_bundle = (
            None if profile.active
            else skills_for_mode(getattr(state, "plugin_skills", None), effective_mode)
        )
        memory_tools = _memory_tool_names(memory)
        try:
            builtin_names = set(tool_names(tools_for_policy(sandbox_policy(effective_mode), state.settings)))
        except Exception:
            builtin_names = set()
            warnings.append("内置工具清单读取失败，工具未按内置/自定义分栏")
        builtin_names |= _PLUGIN_CREATE_TOOLS | memory_tools
        if getattr(state, "delegation", None) is not None:
            builtin_names |= _DELEGATION_TOOLS
        if getattr(state, "workflows", None) is not None:
            builtin_names |= _WORKFLOW_TOOLS
        if memory == "builtin":
            builtin_names.add("update_user_memory")
        if knowledge is not None:
            builtin_names.add("search_knowledge_base")

    snippet_fn = getattr(skills_bundle, "get_system_prompt_snippet", None)
    skill_text = snippet_fn() if callable(snippet_fn) else ""
    skill_n = 0 if profile.active else _skill_count(state, skills_bundle)

    payloads = tool_schema_payloads(tools)
    skills_tools_fn = getattr(skills_bundle, "get_tools", None)
    if callable(skills_tools_fn):
        # Agno 的技能读取工具按轮动态追加，属扩展内置面；单独补齐并归入内置工具。
        skill_payloads = tool_schema_payloads(skills_tools_fn())
        builtin_names |= {item.get("name", "") for item in skill_payloads}
        payloads += skill_payloads

    builtin_payloads = [item for item in payloads if item.get("name") in builtin_names]
    custom_payloads = [item for item in payloads if item.get("name") not in builtin_names]

    user_text = assistant_text = reasoning_text = calls_text = results_text = summary_text = ""
    summary_count = user_count = call_count = result_count = reasoning_count = assistant_count = 0
    runs: list = []
    try:
        runs = list(agent.db.get_runs(
            session_id=state.session_id, sort_by="created_at", sort_order="asc",
        ) or ())
    except Exception:
        warnings.append("会话历史读取失败，历史段为空")

    for run in runs:
        for message in getattr(run, "messages", None) or ():
            role = _field(message, "role")
            content = _field(message, "content")
            if role == "user" and _field(message, "from_history", False):
                text = _text_of(content)
                if text:
                    summary_text += text + "\n"
                    summary_count += 1
            elif role == "user":
                text = _text_of(content)
                if text:
                    user_text += text + "\n"
                    user_count += 1
            elif role == "assistant":
                text = _text_of(content)
                if text:
                    assistant_text += text + "\n"
                    assistant_count += 1
                reasoning = str(
                    _field(message, "reasoning_content")
                    or _field(message, "redacted_reasoning_content")
                    or ""
                )
                if reasoning:
                    reasoning_text += reasoning + "\n"
                    reasoning_count += 1
                rendered_calls, n_calls = _tool_calls_text(_field(message, "tool_calls"))
                if rendered_calls:
                    calls_text += rendered_calls + "\n"
                call_count += n_calls
            elif role == "tool":
                text = _text_of(content)
                if text:
                    results_text += text + "\n"
                result_count += 1

    base_source = _base_prompt_source(
        project_max_chars=project_max_chars,
        collab_mode=collab_mode,
        collab_prompt=collab_prompt,
        active_goal=active_goal,
        role_id=role_id,
        role_prompt=role_prompt,
        memory=memory,
        knowledge=knowledge,
        blocks_text=blocks_text,
    )
    if profile.active:
        skill_source = "小模型适配已省略目录（仍可手动 $技能名 触发）"
    elif skill_text and skill_n > 0:
        skill_source = f"{skill_n} 个已启用技能目录（/plugin 可精简）"
    elif skill_text:
        skill_source = "技能目录摘要（/plugin 可精简）"
    else:
        skill_source = "未加载技能"

    def count_segment(label: str, count, *args) -> CountResult:
        """单段计数失败只影响该段（降级为 0 并记入脚注），不阻断整体。"""
        try:
            return count(*args)
        except Exception as exc:
            warnings.append(f"{label}估算失败（{type(exc).__name__}），该段按 0 计")
            return CountResult(0, False)

    segments = [
        Segment("fixed", "基础提示词", "Base Prompt",
                count_segment("基础提示词", count_text, instructions, state.model_id),
                base_source, note=base_note),
        Segment("fixed", "内置工具", "Built-in Tools",
                count_segment("内置工具", count_tool_schemas, builtin_payloads, state.model_id),
                _describe_builtin_tools(builtin_payloads, memory_tools)),
        Segment("fixed", "自定义工具", "Custom Tools",
                count_segment("自定义工具", count_tool_schemas, custom_payloads, state.model_id),
                _describe_custom_tools(custom_payloads)),
        Segment("fixed", "技能索引", "Skill Injections",
                count_segment("技能索引", count_text, skill_text, state.model_id), skill_source),
        Segment("history", "注入上下文", "Injected Context",
                count_segment("注入上下文", count_text, summary_text, state.model_id),
                f"{summary_count} 条压缩摘要" if summary_count else "未触发压缩"),
        Segment("history", "用户消息", "User Messages",
                count_segment("用户消息", count_text, user_text, state.model_id),
                f"{user_count} 条输入" if user_count else "无"),
        Segment("history", "工具调用", "Tool Calls",
                count_segment("工具调用", count_text, calls_text, state.model_id),
                f"{call_count} 次调用" if call_count else "无"),
        Segment("history", "工具结果", "Tool Results",
                count_segment("工具结果", count_text, results_text, state.model_id),
                f"{result_count} 条返回" if result_count else "无"),
        Segment("history", "思考推理", "Reasoning",
                count_segment("思考推理", count_text, reasoning_text, state.model_id),
                f"{reasoning_count} 段思考内容" if reasoning_count else "无"),
        Segment("history", "助手回复", "Answers",
                count_segment("助手回复", count_text, assistant_text, state.model_id),
                f"{assistant_count} 条回复" if assistant_count else "无"),
    ]

    usage: dict = {}
    for run in runs:
        for key, value in _usage_of(run).items():
            usage[key] = usage.get(key, 0) + value
    small_model_note: Optional[str] = None
    if profile.active:
        limit_part = f" · 工具上限 {profile.tool_call_limit}" if profile.tool_call_limit else ""
        small_model_note = f"小模型适配模式（{profile.reason} · 紧凑提示词与核心工具{limit_part}）"
    return Insight(
        provider=str(getattr(state, "provider", "") or ""),
        model_id=str(getattr(state, "model_id", "") or ""),
        window=window,
        compact_at=compact_at,
        runs_count=len(runs),
        usage=usage,
        segments=segments,
        memory_status=_memory_status(memory),
        tokenizer=tokenizer_label(state.model_id),
        warnings=warnings,
        small_model_note=small_model_note,
    )
