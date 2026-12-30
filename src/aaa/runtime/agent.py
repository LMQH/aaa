"""Agent 装配：把 Provider、Tools、Context、Boundary、Memory 与持久化拼成 Agent。"""

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import (
    Any,
    Callable,
    FrozenSet,
    List,
    Optional,
    Protocol,
    Sequence,
    Set,
    Tuple,
    Union,
)

from agno.agent import Agent
from agno.compaction import Compaction
from agno.db.sqlite import SqliteDb
from agno.memory import MemoryManager
from agno.models.base import Model
from agno.offload.store import ResultStore
from agno.run import RunContext
from agno.run.agent import RunOutput
from agno.session import AgentSession
from agno.skills import Skills
from agno.tools.function import Function
from sqlalchemy import event
from sqlalchemy.schema import CreateIndex, CreateTable

from ..boundary.dangerous_command import set_powershell_executable
from ..boundary.policy import (
    ALWAYS_ASK_TOOLS,
    APPROVAL_NEVER,
    APPROVAL_ON_REQUEST,
    JUDGED_TOOLS,
    SandboxPolicy,
    sandbox_policy,
)
from ..config.paths import DATA_DIR, DB_FILE
from ..context.params import (
    SmallModelProfile,
    compact_threshold,
    compaction_budget,
    history_runs,
    resolve_small_model_profile,
)
from ..extensions.loader import ExtensionRegistry, tool_guard
from ..memory import MemoryEngineError
from ..memory.host import ActiveMemory, MemoryHost
from ..model.binding import build_entry_model
from ..model.catalog import Catalog, ModelRef, vision_of, window_of
from ..model.governance import THINKING_DEFAULT, ModelGovernance, TableEntry
from ..plugins import PackSkills
from ..roles import AgentRole
from ..sandbox import Sandbox, default_sandbox
from ..tools.assemble import build_tools, tool_names
from ..tools.builtin.powershell import find_powershell
from ..tools.builtin.web_fetch import (
    DEFAULT_MAX_CHARS as WEB_FETCH_DEFAULT_MAX_CHARS,
)
from ..tools.builtin.web_fetch import (
    DEFAULT_TIMEOUT_SECONDS as WEB_FETCH_DEFAULT_TIMEOUT,
)
from ..tools.builtin.web_fetch import build_web_fetch
from ..tools.builtin.web_search import build_web_search
from ..workflow.registry import WorkflowRegistry
from .actors import ActorFactory
from .delegation import make_delegation_tools
from .delegation_registry import DelegationRegistry
from .prompt import instructions_for, project_instructions
from .roles import role_prompt_block, select_tools
from .workflow_runtime import make_workflow_runtime
from .workflow_tools import make_workflow_tools


class SettingsLike(Protocol):
    def get(self, path: str) -> Any: ...


logger = logging.getLogger("aaa.runtime")


def _tool_function_names(tools: Sequence[Any]) -> set[str]:
    """展开工具对象为唯一函数名；同一 Toolkit 的同步/异步同名入口只计一次。"""
    names: set[str] = set()
    for tool in tools or ():
        functions = getattr(tool, "functions", None)
        async_functions = getattr(tool, "async_functions", None)
        has_group = False
        for group in (functions, async_functions):
            if isinstance(group, dict) and group:
                names.update(name for name in group if isinstance(name, str) and name)
                has_group = True
        if not has_group:
            name = getattr(tool, "name", None) or getattr(tool, "__name__", None)
            if isinstance(name, str) and name:
                names.add(name)
    return names


def model_tool_count(runnable: Any, session_id: Optional[str] = None) -> int:
    """返回模型实际可见的唯一工具函数数。

    启动状态块使用该口径，避免把 Toolkit/Function 容器数误报为工具数；
    Agno 原生追加的技能读取、记忆更新和结果回读工具也计入模型可见工具。
    """
    provided = getattr(runnable, "tools", None) or ()
    resolved = None
    if isinstance(runnable, Agent):
        try:
            if getattr(runnable, "offload_tool_results", False):
                _ = runnable.result_store
            sid = session_id or "startup"
            resolved = runnable.get_tools(
                RunOutput(),
                RunContext(run_id="startup", session_id=sid),
                AgentSession(session_id=sid),
            )
        except Exception:
            logger.debug("解析模型可见工具失败，回退到已装配工具", exc_info=True)
    return len(_tool_function_names(resolved if resolved is not None else provided))


def tools_for_policy(
    policy: SandboxPolicy,
    settings: SettingsLike,
    *,
    cwd: Optional[Path] = None,
    sandbox: Optional[Sandbox] = None,
    changed: Optional[Set[str]] = None,
    vision: Optional[bool] = None,
    core_only: bool = False,
    file_max_lines: Optional[int] = None,
    file_max_length: Optional[int] = None,
    shell_tail: Optional[int] = None,
) -> list:
    """按统一工具面装配内置工具，写边界由 `policy` 与 `sandbox` 共同承担。

    `core_only=True`（小模型适配模式）仅保留核心单兵工具（文件 8 工具 + 前台命令/PowerShell），
    停装 Todo、后台作业查询/终止与网页搜索，但不改变任何权限与沙箱写策略。
    """
    base = Path(cwd).resolve() if cwd is not None else Path.cwd().resolve()
    set_powershell_executable(find_powershell())
    tools = build_tools(
        policy=policy,
        cwd=base,
        sandbox=sandbox if sandbox is not None else default_sandbox(),
        confirm_tools=JUDGED_TOOLS,
        changed=changed,
        vision=vision,
        file_caps={
            "max_file_lines": int(
                settings.get("tools.file_max_lines") if file_max_lines is None else file_max_lines
            ),
            "max_file_length": int(
                settings.get("tools.file_max_length") if file_max_length is None else file_max_length
            ),
            "max_image_bytes": int(settings.get("tools.file_max_image_bytes")),
        },
        shell_timeout=int(settings.get("tools.shell_timeout")),
        shell_output_bytes=int(settings.get("tools.shell_output_bytes")),
        shell_tail=int(settings.get("tools.shell_tail") if shell_tail is None else shell_tail),
        include_todos=not core_only,
        include_jobs=not core_only,
    )
    if not core_only and (search := build_web_search(str(settings.get("tools.web_search")))) is not None:
        tools.append(search)
    if not core_only:
        try:
            fetch_enabled = bool(settings.get("tools.web_fetch"))
        except KeyError:
            fetch_enabled = True
        try:
            fetch_timeout = float(settings.get("tools.web_fetch_timeout"))
        except KeyError:
            fetch_timeout = WEB_FETCH_DEFAULT_TIMEOUT
        try:
            fetch_max_chars = int(settings.get("tools.web_fetch_max_chars"))
        except KeyError:
            fetch_max_chars = WEB_FETCH_DEFAULT_MAX_CHARS
        if (fetch := build_web_fetch(
            enabled=fetch_enabled,
            timeout_seconds=fetch_timeout,
            default_max_chars=fetch_max_chars,
        )) is not None:
            tools.append(fetch)
    return tools


def _extension_tools(extra_tools: Optional[List], mode: str) -> list:
    """合并外部工具：MCP 工具在所有模式下保持确认暂停，交由外层按只读元数据与交互偏好轴判定；
    安装类工具保持装配时置上的必问标记。"""
    out = list(extra_tools or ())
    for fn in out:
        if getattr(fn, "name", "").startswith("mcp_"):
            fn.requires_confirmation = True
    return out


def skills_for_mode(skills: Optional[Skills], mode: str) -> Optional[Skills]:
    """技能脚本只读展示；执行统一经受沙箱与审批约束的 `run_shell_command`。

    非 Skills 输入原样返回，兼容测试替身。
    """
    if not isinstance(skills, Skills):
        return skills
    if isinstance(skills, PackSkills):
        return skills
    return PackSkills(skills.loaders, member_pack={}, packs=[])


def extension_prompt_blocks(
    registry: Optional[ExtensionRegistry], mode: str, cap: int,
    work_mode: str = "default",
) -> str:
    """渲染扩展提示词块（system_tail）；`cap` 为单块字符上限，0 关闭。"""
    return registry.render_blocks(mode, cap, work_mode=work_mode) if registry is not None else ""


def _extension_hooks(extensions: Optional[ExtensionRegistry],
                     work_mode: str = "default") -> dict:
    """扩展事件的 run 前后钩子：轮前发 run.started/message.user，轮末回放
    tool.* / message.assistant / run.completed。钩子异常由总线隔离。"""
    if extensions is None:
        return {"pre_hooks": [], "post_hooks": []}
    bus = extensions.bus

    def emit(name: str, payload: dict) -> None:
        payload = dict(payload)
        payload["work_mode"] = work_mode
        bus.emit(name, payload)

    def pre_hook(run_input, run_context, user_id: Optional[str] = None) -> None:
        content = getattr(run_input, "input_content_string", lambda: "")()
        emit("run.started", {"run_id": getattr(run_context, "run_id", "")})
        emit("message.user", {"content": content})

    def post_hook(run_output, run_context, user_id: Optional[str] = None) -> None:
        seen = set()
        for record in getattr(run_output, "tools", None) or []:
            name = getattr(record, "tool_name", "") or ""
            key = (name, str(getattr(record, "tool_args", "")))
            if key in seen:
                continue
            seen.add(key)
            emit("tool.called", {"tool": name, "args": getattr(record, "tool_args", None)})
            emit("tool.returned", {"tool": name, "content": getattr(record, "result", None)})
        for message in getattr(run_output, "messages", None) or []:
            if getattr(message, "role", "") == "assistant":
                emit("message.assistant", {"content": getattr(message, "content", "")})
        emit("run.completed", {"run_id": getattr(run_output, "run_id", "")})

    return {"pre_hooks": [pre_hook], "post_hooks": [post_hook]}


def _idempotent_session_ddl(conn, cursor, statement, parameters, context, executemany):
    """让 SQLite 原子处理 Agno 首次建表时的并发 check-then-create。"""
    ddl = getattr(context.compiled, "statement", None)
    if isinstance(ddl, (CreateTable, CreateIndex)) and not ddl.if_not_exists:
        statement = str(type(ddl)(ddl.element, if_not_exists=True).compile(dialect=conn.dialect))
    return statement, parameters


def _session_db() -> SqliteDb:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    db = SqliteDb(db_file=str(DB_FILE))
    event.listen(db.db_engine, "before_cursor_execute", _idempotent_session_ddl, retval=True)
    return db


def _memory_tool_entrypoint(memory: MemoryHost, name: str):
    """工具入口：Agno 注入当轮 RunContext，aaa 只把窄上下文交给引擎。"""

    def _call(_agno_run_context=None, **arguments):
        identity = memory.identity(
            user_id=getattr(_agno_run_context, "user_id", None),
            session_id=getattr(_agno_run_context, "session_id", None),
            run_id=memory.continued_run_id.get() or getattr(_agno_run_context, "run_id", None),
        )
        return memory.call_tool(name, arguments, identity)

    return _call


def _memory_tool_functions(memory: ActiveMemory, existing: list) -> list:
    """把外置引擎声明的工具包装成 Agno Function；与现有工具重名时拒绝装配。"""
    if not isinstance(memory, MemoryHost):
        return []
    functions: list = []
    taken = set(tool_names(existing))
    for spec in memory.tool_specs():
        if spec.name in taken:
            raise MemoryEngineError(f"记忆工具与现有工具重名：{spec.name}")
        taken.add(spec.name)
        functions.append(Function(
            name=spec.name,
            description=spec.description,
            parameters=spec.parameters or {"type": "object", "properties": {}, "required": []},
            entrypoint=_memory_tool_entrypoint(memory, spec.name),
            requires_confirmation=spec.requires_confirmation,
            skip_entrypoint_processing=True,
        ))
    return functions


def _with_memory_guidance(memory: MemoryHost, instructions: str) -> str:
    """把工具清单和引擎提示块追加到 system prompt；引擎不改宿主模板。"""
    extras: list = []
    specs = memory.tool_specs()
    if specs:
        lines = "\n".join(f"- {spec.name}: {spec.description}".rstrip() for spec in specs)
        extras.append(f"<memory_tools>\n{lines}\n</memory_tools>")
    block = memory.prompt_block()
    if block:
        extras.append(block)
    if not extras:
        return instructions
    return f"{instructions}\n\n" + "\n\n".join(extras)


def _host_instructions(memory: MemoryHost, instructions: str) -> str:
    """外置记忆的提示词合成：工具清单 + 引擎提示块 + 宿主召回模板。"""
    return memory.instructions(_with_memory_guidance(memory, instructions))


def _knowledge_context(knowledge: Any) -> str:
    """知识库的静态说明块；失败不阻断装配，只记日志。"""
    builder = getattr(knowledge, "build_context", None)
    if not callable(builder):
        return ""
    try:
        return str(builder() or "").strip()
    except Exception as exc:
        logger.warning("知识库说明块生成失败：%s", type(exc).__name__)
        return ""


def _append_instruction_block(instructions: Any, block: str) -> Any:
    """把静态提示块追加到系统指令末尾；外置记忆返回渲染闭包时保持闭包语义。"""
    if not block:
        return instructions
    if callable(instructions):
        def _render(run_context):
            rendered = instructions(run_context)
            return f"{rendered}\n\n{block}" if rendered else block
        return _render
    return f"{instructions}\n\n{block}" if instructions else block


def system_instructions(
    mode: str, tools: list, memory: ActiveMemory, knowledge: Any = None, *,
    project_max_chars: int = 0,
    approval: str = APPROVAL_ON_REQUEST,
    sandbox_available: bool = True,
    work_mode: str = "default",
    work_mode_prompt: str = "",
    active_goal: str = "",
    role_prompt: str = "",
    compact: bool = False,
) -> Any:
    """系统提示词正文（技能索引由 Agno skills 注入，不在这里）；build_agent 与 /insight 同源。"""
    instructions: Any = instructions_for(
        mode,
        tool_names(tools),
        project_instructions(project_max_chars),
        approval=approval,
        sandbox_available=sandbox_available,
        work_mode=work_mode,
        work_mode_prompt=work_mode_prompt,
        active_goal=active_goal,
        role_prompt=role_prompt,
        compact=compact,
    )
    if isinstance(memory, MemoryHost):
        instructions = _host_instructions(memory, instructions)
    if knowledge is not None:
        block = _knowledge_context(knowledge)
        if block:
            instructions = _append_instruction_block(instructions, block)
    return instructions


def _memory_options(
    memory: ActiveMemory, settings: SettingsLike, model: Model, db: SqliteDb, instructions: str
) -> dict:
    """调用方须传入 system_instructions 的合成结果；这里不再重复追加记忆引导。"""
    if memory == "builtin":
        return {
            "instructions": instructions,
            "memory_manager": MemoryManager(
                model=model,
                db=db,
                delete_memories=bool(settings.get("memory.delete_memories")),
                clear_memories=bool(settings.get("memory.clear_memories")),
            ),
            "enable_agentic_memory": True,
            "add_memories_to_context": True,
        }
    options = {"instructions": instructions, "add_memories_to_context": False}
    if isinstance(memory, MemoryHost):
        options.update(
            pre_hooks=[memory.recall_hook],
            post_hooks=[memory.observe_hook],
        )
    return options


@dataclass(frozen=True)
class AgentBlueprint:
    """不可变的 Agent 装配蓝图：build_agent 与 insight/collect 的单一事实源。"""

    provider: str
    model_id: str
    window: int
    profile: SmallModelProfile
    effective_mode: str
    approval: str
    sandbox_available: bool
    work_mode: str
    work_mode_prompt: str
    active_goal: str
    role_id: str
    role_prompt: str
    instructions: Any
    extension_blocks: str
    skills_bundle: Optional[Skills]
    tools: Tuple[Any, ...]
    builtin_tool_names: FrozenSet[str]
    custom_tool_names: FrozenSet[str]
    memory_tool_names: FrozenSet[str]
    compact_at: int
    compaction_budget: int
    history_runs: int
    offload_store: ResultStore
    tool_call_limit: Optional[int]
    missing_role_tools: Tuple[str, ...] = ()


def blueprint_of(runnable: Any) -> Optional[AgentBlueprint]:
    """读取由 build_agent 挂载的只读装配蓝图；测试替身未挂时返回 None。"""
    bp = getattr(runnable, "_aaa_blueprint", None)
    return bp if isinstance(bp, AgentBlueprint) else None


def plan_agent_assembly(
    catalog: Catalog,
    provider: str,
    model_id: str,
    mode: str,
    settings: SettingsLike,
    extra_tools: Optional[List] = None,
    *,
    skills: Optional[Skills] = None,
    memory: ActiveMemory = None,
    knowledge: Any = None,
    delegation: Optional[DelegationRegistry] = None,
    delegation_models: Sequence[ModelRef] = (),
    workflows: Optional[WorkflowRegistry] = None,
    background_delegation=None,
    extensions: Optional[ExtensionRegistry] = None,
    sandbox: Optional[Sandbox] = None,
    cwd: Optional[Path] = None,
    approval: str = APPROVAL_ON_REQUEST,
    work_mode: str = "default",
    work_mode_prompt: str = "",
    active_goal: str = "",
    governance: Optional[Union[ModelGovernance, Callable[[], ModelGovernance]]] = None,
    secret_default_ref: Optional[ModelRef] = None,
    role: Optional[AgentRole] = None,
) -> AgentBlueprint:
    """计算完整的只读 Agent 装配蓝图（窗口、小模型档、工具与来源归属、系统提示词、技能与压缩参数）。"""
    model = catalog.require(provider, model_id)[1]
    window = window_of(catalog, provider, model_id, model)
    profile = resolve_small_model_profile(window, settings)
    effective_history_runs = history_runs(settings, window=window)
    effective_compact_at = compact_threshold(window, settings)
    effective_compaction_budget = compaction_budget(settings, window=window)

    vision = vision_of(catalog, provider, model_id)
    base = Path(cwd).resolve() if cwd is not None else Path.cwd().resolve()
    active_sandbox = sandbox if sandbox is not None else default_sandbox()
    policy = sandbox_policy(mode, base)
    core_tools = tools_for_policy(
        policy,
        settings,
        cwd=base,
        sandbox=active_sandbox,
        vision=vision,
        core_only=profile.active,
        file_max_lines=profile.file_max_lines,
        file_max_length=profile.file_max_length,
        shell_tail=profile.shell_tail,
    )
    all_tools: list = list(core_tools)
    builtin_names: set[str] = _tool_function_names(core_tools)
    custom_names: set[str] = set()
    if not profile.active:
        extra_list = _extension_tools(extra_tools, mode)
        for item in extra_list:
            item_names = _tool_function_names([item])
            builtin_names |= item_names & ALWAYS_ASK_TOOLS
            custom_names |= item_names - ALWAYS_ASK_TOOLS
        all_tools += extra_list
        if extensions is not None:
            ext_list = extensions.tools_for(mode)
            all_tools += ext_list
            custom_names |= _tool_function_names(ext_list)
    sandbox_ok = active_sandbox.probe().available

    def build_child_tools(changed=None, vision=None, child_policy=None):
        return tools_for_policy(
            child_policy or policy, settings, cwd=base, sandbox=active_sandbox, changed=changed, vision=vision
        )

    workflow_runtime = None
    if not profile.active and delegation is not None:
        shared_actor_factory = ActorFactory(
            catalog, delegation_models, ModelRef(provider, model_id),
            build_child_tools, settings,
            mode=mode, base=base, parent_policy=policy,
            sandbox=active_sandbox, sandbox_available=sandbox_ok,
            governance=governance, secret_default_ref=secret_default_ref,
            skills=skills, approval=APPROVAL_NEVER,
        )
        if workflows is not None:
            workflow_runtime = make_workflow_runtime(
                workflows, delegation, catalog, delegation_models, ModelRef(provider, model_id),
                build_child_tools, settings, mode=mode, base=base,
                parent_policy=policy, sandbox=active_sandbox, sandbox_available=sandbox_ok,
                background_runner=background_delegation, governance=governance,
                secret_default_ref=secret_default_ref, skills=skills,
                actor_factory=shared_actor_factory,
            )
            wf_tools = make_workflow_tools(workflow_runtime)
            all_tools += wf_tools
            builtin_names |= _tool_function_names(wf_tools)
        del_tools = make_delegation_tools(
            delegation, catalog, delegation_models, ModelRef(provider, model_id),
            build_child_tools, settings, mode=mode, base=base,
            background_runner=background_delegation,
            parent_policy=policy,
            sandbox=active_sandbox,
            sandbox_available=sandbox_ok,
            governance=governance,
            secret_default_ref=secret_default_ref,
            skills=skills,
            workflows=workflow_runtime,
            actor_factory=shared_actor_factory,
        )
        all_tools += del_tools
        builtin_names |= _tool_function_names(del_tools)
    # 记忆与知识库默认关闭；用户显式启用时，小模型适配模式同样保留其工具。
    mem_tools = _memory_tool_functions(memory, all_tools)
    all_tools += mem_tools
    memory_names: set[str] = _tool_function_names(mem_tools)
    builtin_names |= memory_names

    missing_tools: Tuple[str, ...] = ()
    if role is not None and role.tools is not None:
        all_tools, missing_tools = select_tools(all_tools, role)
        if missing_tools:
            logger.warning("角色 %s 声明的工具不可用：%s", role.id, "、".join(missing_tools))
        kept = _tool_function_names(all_tools)
        builtin_names &= kept
        custom_names &= kept
        memory_names &= kept

    skills_bundle = None if profile.active else skills_for_mode(skills, mode)
    if memory == "builtin":
        builtin_names.add("update_user_memory")
    if knowledge is not None:
        builtin_names.add("search_knowledge_base")
    skills_tools_fn = getattr(skills_bundle, "get_tools", None)
    if callable(skills_tools_fn):
        try:
            builtin_names |= _tool_function_names(skills_tools_fn())
        except Exception:
            pass

    role_id = str(getattr(role, "id", "") or "")
    role_prompt = role_prompt_block(role, skills)
    instructions = system_instructions(
        mode, all_tools, memory, knowledge,
        project_max_chars=profile.project_max_chars,
        approval=approval,
        sandbox_available=sandbox_ok,
        work_mode=work_mode,
        work_mode_prompt=work_mode_prompt,
        active_goal=active_goal,
        role_prompt=role_prompt,
        compact=profile.active,
    )
    blocks_text = (
        ""
        if profile.active
        else extension_prompt_blocks(
            extensions, mode, cap=profile.project_max_chars,
            work_mode=work_mode,
        )
    )
    if blocks_text:
        instructions = _append_instruction_block(instructions, blocks_text)

    offload_store = ResultStore(
        threshold_chars=profile.offload_threshold_chars,
        preview_chars=profile.offload_preview_chars,
    )
    return AgentBlueprint(
        provider=provider,
        model_id=model_id,
        window=window,
        profile=profile,
        effective_mode=mode,
        approval=approval,
        sandbox_available=sandbox_ok,
        work_mode=work_mode,
        work_mode_prompt=work_mode_prompt,
        active_goal=active_goal,
        role_id=role_id,
        role_prompt=role_prompt,
        instructions=instructions,
        extension_blocks=blocks_text,
        skills_bundle=skills_bundle,
        tools=tuple(all_tools),
        builtin_tool_names=frozenset(builtin_names),
        custom_tool_names=frozenset(custom_names),
        memory_tool_names=frozenset(memory_names),
        compact_at=effective_compact_at,
        compaction_budget=effective_compaction_budget,
        history_runs=effective_history_runs,
        offload_store=offload_store,
        tool_call_limit=profile.tool_call_limit,
        missing_role_tools=missing_tools,
    )


def build_agent(
    catalog: Catalog,
    provider: str,
    model_id: str,
    mode: str,
    settings: SettingsLike,
    extra_tools: Optional[List] = None,
    *,
    skills: Optional[Skills] = None,
    memory: ActiveMemory = None,
    knowledge: Any = None,
    delegation: Optional[DelegationRegistry] = None,
    delegation_models: Sequence[ModelRef] = (),
    workflows: Optional[WorkflowRegistry] = None,
    background_delegation=None,
    extensions: Optional[ExtensionRegistry] = None,
    sandbox: Optional[Sandbox] = None,
    cwd: Optional[Path] = None,
    approval: str = APPROVAL_ON_REQUEST,
    work_mode: str = "default",
    work_mode_prompt: str = "",
    active_goal: str = "",
    thinking: str = THINKING_DEFAULT,
    fallback_entries: Sequence[TableEntry] = (),
    memory_entry: Optional[TableEntry] = None,
    governance: Optional[Union[ModelGovernance, Callable[[], ModelGovernance]]] = None,
    secret_default_ref: Optional[ModelRef] = None,
    role: Optional[AgentRole] = None,
) -> Agent:
    """构造 Agent 实例：Provider + Tools + 会话持久化 + 原生压缩 + 记忆。

    切换模型、权限模式、交互偏好、工作模式、已批准的目标或相关配置都重建 Agent，不做原地改：
    Agno 只在构造时把 fallback_models 转成 fallback_config，原地改两个字段迟早漏掉一个。
    """
    blueprint = plan_agent_assembly(
        catalog, provider, model_id, mode, settings, extra_tools,
        skills=skills, memory=memory, knowledge=knowledge,
        delegation=delegation, delegation_models=delegation_models,
        workflows=workflows, background_delegation=background_delegation,
        extensions=extensions, sandbox=sandbox, cwd=cwd,
        approval=approval, work_mode=work_mode,
        work_mode_prompt=work_mode_prompt, active_goal=active_goal,
        governance=governance, secret_default_ref=secret_default_ref,
        role=role,
    )
    main_entry = TableEntry(provider, model_id, thinking)
    fallback_models = [build_entry_model(catalog, entry) for entry in fallback_entries]
    compaction = Compaction(
        compact_at_tokens=blueprint.compact_at,
        uncompacted_runs=blueprint.history_runs,
        compacted_token_budget=blueprint.compaction_budget,
        store_compacted_messages=True,
        search_compacted_messages=True,
        on_context_overflow=True,
        # 对齐 Agno 默认值：避免上下文已满或爆窗时因折叠比低于阈值跳过压缩而锁死。
        enforce_min_fold_ratio=False,
    )
    model_instance = build_entry_model(catalog, main_entry)
    memory_model_instance = (
        build_entry_model(catalog, memory_entry)
        if memory == "builtin" and memory_entry is not None
        else model_instance
    )
    db = _session_db()
    memory_options = _memory_options(memory, settings, memory_model_instance, db, blueprint.instructions)
    extension_hooks = _extension_hooks(extensions, work_mode=work_mode)
    if extension_hooks["pre_hooks"]:
        memory_options["pre_hooks"] = memory_options.get("pre_hooks", []) + extension_hooks["pre_hooks"]
    if extension_hooks["post_hooks"]:
        memory_options["post_hooks"] = memory_options.get("post_hooks", []) + extension_hooks["post_hooks"]

    # 扩展的工具拦截器挂 Agno 原生 tool_hooks（装配点）；没有拦截器就不挂。
    tool_hooks = (
        [tool_guard(extensions, float(settings.get("extensions.hook_timeout")), work_mode)]
        if extensions is not None and extensions.interceptors else None
    )

    agent_kwargs: dict[str, Any] = {}
    if blueprint.tool_call_limit is not None:
        agent_kwargs["tool_call_limit"] = blueprint.tool_call_limit

    agent = Agent(
        model=model_instance,
        fallback_models=fallback_models or None,
        compaction=compaction,
        # 超过阈值的工具结果落 AgentFS，上下文只留信封与回读方式；小窗口/小模型自动收紧。
        offload_tool_results=blueprint.offload_store,
        # MCP 桥接作为常规工具传给 Agno；小模型适配模式不注入自动技能索引，保留手动 $skill。
        tools=list(blueprint.tools),
        skills=blueprint.skills_bundle,
        tool_hooks=tool_hooks,
        # 知识库：检索工具由 Agno 原生注入；说明块已并入 instructions，避免重复。
        knowledge=knowledge,
        add_knowledge_to_context=False,
        search_knowledge=knowledge is not None,
        add_search_knowledge_instructions=False,
        **memory_options,
        # 内置记忆沿用会话库；外置引擎不接触该库。
        db=db,
        # Agno 把 session metadata 写进会话记录；`-c` 据此只续接当前目录的会话。
        metadata={"cwd": str(Path.cwd())},
        # 把同一 session 的历史消息带进下一轮；轮数上限只是防止无限增长。
        add_history_to_context=True,
        num_history_runs=blueprint.history_runs,
        markdown=False,
        telemetry=False,
        **agent_kwargs,
    )
    agent._aaa_blueprint = blueprint
    return agent
