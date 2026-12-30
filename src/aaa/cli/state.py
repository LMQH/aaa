"""REPL 的可变状态。每个事实只有一个写入点。"""

import logging
import os
import sys
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from threading import RLock
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from agno.agent import Agent
from agno.session import AgentSession
from agno.skills import Skills

from .. import plugins, trust
from .. import roles as role_lib
from ..boundary.policy import (
    APPROVAL_ON_REQUEST,
    APPROVAL_POLICIES,
    MODE_WRITE,
    MODES,
    narrow_mode,
)
from ..config import instances
from ..config.loader import save_config
from ..config.paths import (
    CONFIG_FILE,
    DB_FILE,
    DELEGATIONS_DIR,
    HOME_DIR,
    LOG_FILE,
    MODEL_CATALOG_CACHE,
    SECRET_FILE,
    SKILLS_DIRS,
    WORKFLOWS_DIR,
)
from ..config.settings import Settings, configuration_lock, save
from ..context.params import SmallModelProfile, resolve_small_model_profile
from ..extensions import ExtensionRegistry, load_extensions, set_default_registry
from ..extensions.protocol import RenderInfo, WorkModeSpec
from ..knowledge import (
    EmbedModelConfig,
    KnowledgeEngineError,
    KnowledgeHost,
    open_builtin,
)
from ..knowledge import get_engine as get_knowledge_engine
from ..memory import (
    HostChatModel,
    HostEmbedModel,
    HostModels,
    MemoryEngineError,
    MemoryHost,
    get_engine,
)
from ..memory.host import ActiveMemory
from ..model import capabilities
from ..model.binding import ModelBinder
from ..model.catalog import Catalog, ModelRef, from_config, scope_of, window_of
from ..model.governance import (
    CHAT_TABLE_DEEP,
    ROLE_CHAT,
    ROLE_JUDGE,
    ROLE_KNOWLEDGE_EMBED,
    ROLE_MEMORY,
    ROLE_MEMORY_EMBED,
    ROLE_SPECS,
    ROLE_TINY,
    THINKING_DEFAULT,
    ModelGovernance,
    ModelTargetUnavailableError,
    ResolvedTarget,
    RoleBinding,
    TableEntry,
    audit_target,
    build_channel_attribution,
)
from ..model.provider import MODEL_KIND_LLM, Channel, ChannelModel
from ..runtime.agent import build_agent, model_tool_count
from ..runtime.delegation_background import BackgroundDelegation
from ..runtime.delegation_registry import DelegationRegistry
from ..runtime.roles import resolve_role_target
from ..sandbox import Sandbox, default_sandbox
from ..sessions import goal_roles
from ..sessions import goals as goal_store
from ..sessions import roles as session_roles
from ..sessions import work_modes as mode_store
from ..sessions.goals import (
    PAUSE_LIMIT,
    PAUSE_PLAN,
    PAUSE_RESTORE,
    PAUSE_SWITCH,
    STATUS_ACTIVE,
    STATUS_PAUSED,
    STATUS_STOPPED,
    Goal,
)
from ..sessions.query import new_session_id
from ..workflow.registry import WorkflowRegistry
from .completer import SlashCompleter
from .errors import display_message, identify_exc
from .goal_contract import GoalContract, acceptance_items, parse_goal_contract
from .render import sanitize
from .work_mode_runtime import notify_work_mode_switch

_SOURCE_LABELS = {"project": "项目", "user": "用户", "builtin": "内置", "extension": "扩展"}


def _resolve_host_models(
    settings: Settings,
    catalog: Optional[Catalog],
    secret_default: Optional[ModelRef],
) -> Optional[HostModels]:
    if catalog is None:
        return None
    binder = ModelBinder(catalog, settings.governance, secret_default)
    host_chat: Optional[HostChatModel] = None
    host_embed: Optional[HostEmbedModel] = None
    try:
        mem_target = binder.role(ROLE_MEMORY)
        ch, mod = catalog.require(mem_target.primary.provider, mem_target.primary.model_id)
        if ch is not None and mod is not None:
            host_chat = HostChatModel(
                provider=ch.id,
                model_id=mod.id,
                api=ch.api_for(mod),
                base_url=ch.base_url,
                api_key=ch.api_key,
            )
    except (ModelTargetUnavailableError, ValueError, AttributeError):
        pass
    try:
        emb_target = binder.role(ROLE_MEMORY_EMBED)
        ch, mod = catalog.require(emb_target.primary.provider, emb_target.primary.model_id)
        if ch is not None and mod is not None:
            host_embed = HostEmbedModel(
                provider=ch.id,
                model_id=mod.id,
                api=ch.api_for(mod),
                base_url=ch.base_url,
                api_key=ch.api_key,
                dimensions=mod.dimensions,
            )
    except (ModelTargetUnavailableError, ValueError, AttributeError):
        pass
    if host_chat is None and host_embed is None:
        return None
    return HostModels(chat=host_chat, embed=host_embed)


def _resolve_knowledge_embed(
    settings: Settings,
    catalog: Optional[Catalog],
) -> Optional[EmbedModelConfig]:
    if catalog is None:
        return None
    try:
        target = ModelBinder(catalog, settings.governance).role(ROLE_KNOWLEDGE_EMBED)
        ch, mod = catalog.require(target.primary.provider, target.primary.model_id)
    except (ModelTargetUnavailableError, ValueError):
        return None
    return EmbedModelConfig(
        provider=ch.id,
        model_id=mod.id,
        api=ch.api_for(mod),
        base_url=ch.base_url,
        api_key=ch.api_key,
        dimensions=mod.dimensions,
    )


def _open_memory(
    settings: Settings,
    catalog: Optional[Catalog] = None,
    secret_default: Optional[ModelRef] = None,
    *,
    agent_id: str = "aaa-main",
) -> ActiveMemory:
    source = settings.get("memory.source")
    if source == "builtin":
        return "builtin"
    if source == "off":
        return None
    host = None
    engine = None
    try:
        if not source.startswith("external:"):
            raise MemoryEngineError(f"未知记忆引擎：{source}")
        engine_id = source.removeprefix("external:")
        extra_dir = trust.trusted_project_dir(settings, "memory_engines")
        host_models = _resolve_host_models(settings, catalog, secret_default)
        engine = get_engine(
            engine_id,
            Path(settings.get("memory.data_root")).expanduser(),
            extra_dir=extra_dir,
            host_models=host_models,
        )
        host = MemoryHost(engine, engine_id, settings, agent_id=agent_id)
        if not callable(getattr(engine, "recall", None)):
            raise MemoryEngineError(f"外置记忆引擎 {engine_id} 缺少 recall")
    except (Exception, SystemExit) as exc:
        closer = host if host is not None else engine
        if closer is not None and callable(getattr(closer, "close", None)):
            try:
                closer.close()
            except Exception:
                pass
        error_type, error_id = identify_exc(exc)
        reason = str(exc) if isinstance(exc, MemoryEngineError) else type(exc).__name__
        message = f"{sanitize(display_message(reason, error_type, error_id, fallback='启动失败'))}；本次以记忆关闭状态启动。"
        logging.getLogger(__name__).warning("%s error_type=%s error_id=%s", message, error_type, error_id)
        print(message, file=sys.stderr)
        return None
    return host


def _open_knowledge(settings: Settings, catalog: Optional[Catalog] = None):
    """按 knowledge.source 构造内置或外置知识库；失败关闭降级，不覆盖保存的选择。"""
    source = settings.get("knowledge.source")
    if source == "off":
        return None
    if source == "builtin":
        try:
            embed = _resolve_knowledge_embed(settings, catalog)
            return open_builtin(settings, embed=embed)
        except (Exception, SystemExit) as exc:
            error_type, error_id = identify_exc(exc)
            reason = str(exc) if isinstance(exc, KnowledgeEngineError) else type(exc).__name__
            message = f"{sanitize(display_message(reason, error_type, error_id, fallback='启动失败'))}；本次以知识库关闭状态启动。"
            logging.getLogger(__name__).warning("%s error_type=%s error_id=%s", message, error_type, error_id)
            print(message, file=sys.stderr)
            return None
    host = None
    engine = None
    try:
        if not source.startswith("external:"):
            raise KnowledgeEngineError(f"未知知识引擎：{source}")
        engine_id = source.removeprefix("external:")
        extra_dir = trust.trusted_project_dir(settings, "knowledge_engines")
        engine = get_knowledge_engine(
            engine_id, Path(settings.get("knowledge.data_root")).expanduser(), extra_dir=extra_dir
        )
        host = KnowledgeHost(engine, engine_id, settings)
        for name in ("search", "insert"):
            if not callable(getattr(engine, name, None)):
                raise KnowledgeEngineError(f"外置知识引擎 {engine_id} 缺少 {name}")
    except (Exception, SystemExit) as exc:
        closer = host if host is not None else engine
        if closer is not None and callable(getattr(closer, "close", None)):
            try:
                closer.close()
            except Exception:
                pass
        error_type, error_id = identify_exc(exc)
        reason = str(exc) if isinstance(exc, KnowledgeEngineError) else type(exc).__name__
        message = f"{sanitize(display_message(reason, error_type, error_id, fallback='启动失败'))}；本次以知识库关闭状态启动。"
        logging.getLogger(__name__).warning("%s error_type=%s error_id=%s", message, error_type, error_id)
        print(message, file=sys.stderr)
        return None
    return host


# 会话目录迁移时随新仓库重扫的信任类别：只有声明式扩展会重扫，其余类别既不询问也不加载。
_MIGRATED_KINDS = ("skills", "modes")


def _declarative_extensions(discovery, project, trusted, registry, order: str = ""):
    """声明式扩展的最终形态：文件模板命令与工作模式，并入编程式扩展注册的命令与模式。

    命令里文件模板优先、不覆盖已有命令；工作模式按「内置 + 用户级 + 已信任项目级文件声明优先，
    编程式注册补位」合并后以 `(order, id)` 排序。启动与 `> cd` 迁移后的重扫共用这一处。
    """
    commands = dict(discovery.commands)
    for spec in registry.commands:
        home = next((entry.path for entry in discovery.python if entry.name == spec.owner), None)
        commands.setdefault(spec.name, plugins.CustomCommand(
            spec.name, home or Path("."), spec.template, "extension",
        ))
    modes, warnings = plugins.discover_modes(project, trusted=trusted)
    seen: set = set()
    for owner, spec in registry.modes:
        if spec.id in seen:
            warnings.append(f"工作模式 {spec.id} 重复注册，先到先得（扩展 {owner}）")
            continue
        seen.add(spec.id)
        if any(mode.id == spec.id for mode in modes):
            continue
        modes.append(spec)
    modes = plugins.sort_modes(modes, order)
    for warning in warnings:
        logging.getLogger(__name__).warning("%s", warning)
    return commands, modes, warnings


class PartialConfigSaveError(RuntimeError):
    """双文件配置保存时第二步写盘失败且第一步回滚也失败。"""


@dataclass(frozen=True)
class _RuntimeCommitResult:
    """内部配置/治理试构事务的提交结果。"""

    governance: ModelGovernance
    catalog: Catalog
    main_target: Optional[ResolvedTarget]
    rebuilt: bool
    reverted_deep: Tuple[str, ...]


@dataclass
class AppState:
    """一次进程内的全部可变状态：配置、模型、权限与当前会话执行体。"""

    config: Dict
    settings: Settings
    catalog: Catalog
    provider: str
    model_id: str
    mode: str
    runnable: Agent
    session_id: str
    completer: SlashCompleter
    memory: ActiveMemory = None
    knowledge: Any = None
    context_tokens: Optional[int] = None
    # 本会话内已批准的工具调用签名（工具名 + 参数）；同一命令不再重复询问。
    approved: Set[str] = field(default_factory=set)
    # 用户在审批里选过「本会话总是允许」的工具名；按工具放行，会话结束即失效。
    tool_allows: Set[str] = field(default_factory=set)
    # 扩展点发现结果：命令模板、技能束、MCP 插件声明、桥接后的插件工具。
    plugin_commands: Dict[str, object] = field(default_factory=dict)
    plugin_skills: Optional[Skills] = None
    skill_sources: Dict[str, str] = field(default_factory=dict)
    # 技能包：技能名→包名（只含已装配的），以及 /plugin 用的包视图。
    skill_packs: Dict[str, str] = field(default_factory=dict)
    skill_pack_info: List = field(default_factory=list)
    plugin_extensions: List = field(default_factory=list)
    # 启动时每个 MCP 插件的连接结果（已加载 / 连接失败 / 已停用）；/mcp 列表展示用。
    mcp_status: Dict[str, str] = field(default_factory=dict)
    extension_registry: ExtensionRegistry = field(default_factory=ExtensionRegistry)
    extra_tools: List = field(default_factory=list)
    delegation: DelegationRegistry = field(default_factory=lambda: DelegationRegistry(DELEGATIONS_DIR))
    workflows: WorkflowRegistry = field(default_factory=lambda: WorkflowRegistry(WORKFLOWS_DIR))
    background_delegation: Optional[BackgroundDelegation] = None
    # 项目级扩展的加载摘要；仅交互启动时打印一行。
    project_note: str = ""
    # 交互偏好轴（默认边界内静默·越界才问）；与权限约束轴正交。
    approval: str = APPROVAL_ON_REQUEST
    # OS 子进程沙箱实例；启动时探测一次，供命令工具、状态提示与降级判定共用。
    sandbox: Sandbox = field(default_factory=default_sandbox)
    # 交互报告收集器：非 None 时命令把（文本, 样式）追加到这里而不是打印。
    report_lines: Optional[List] = None
    # 页内容按可用宽高生成，首项为打开时的选中页。
    report_pages: Optional[List[Callable[[int, int], list]]] = None
    report_groups: Optional[List[List[Callable[[int, int], list]]]] = None
    # 工作模式注册表（已按 (order, id) 排序）与当前工作模式：交互主会话的内存运行态，
    # 非交互固定 default；不写入 sessions.db。
    work_modes: Tuple[WorkModeSpec, ...] = ()
    work_mode: str = "default"
    # 当前挂起的计划审查提议；只在产出当轮末尾有效，面板关闭即清空。
    active_plan_proposal: Optional[Any] = None
    # 当前会话的目标契约（完成条件 + 预算 + 状态）；持久化在 sessions.db 的 aaa_session_goal。
    goal: Optional[Goal] = None
    # `/goal` 澄清阶段草案：批准前不写入正式目标、不启动无人值守续跑；澄清阶段强制只读。
    goal_clarifying: bool = False
    goal_draft_condition: str = ""
    goal_draft_token_budget: Optional[int] = None
    goal_draft_max_turns: Optional[int] = None
    goal_contract_draft: Optional[GoalContract] = None
    # 是否交互主会话：目标模式只在交互主会话加载与注入。
    interactive: bool = False
    # 当前运行的 Agent 与当前会话生效的身份角色（会话内不热切，换会话/启动时更新）。
    instance_id: str = "amaterasu"
    instance_display: str = "Amaterasu"
    role_id: str = "default"
    role_obj: Any = field(default_factory=role_lib.default_role)
    # 当前生效的主对话解析目标（单次 --model 覆盖时与持久化角色分离，不写盘）。
    active_main_target: Optional[ResolvedTarget] = None
    # `>` 透传的待发记录块：随下一条普通消息进上下文，切换会话即清空。
    shell_outputs: List[str] = field(default_factory=list)
    # 启动参数 `--trust-repo`：迁移会话目录时，新项目待决的信任类别直接按「始终信任」批准。
    trust_repo: bool = False
    # 上一次迁移前的目录；透传用它解析 `> cd -`（每条命令都是新起的 shell，没有自己的上一目录）。
    previous_cwd: Optional[str] = None
    # 无系统沙箱平台下本会话常规前台命令的临时放行（仅内存，绑定 (session_id, resolved_cwd)）。
    unsandboxed_session_grant: Optional[Tuple[str, str]] = None

    session_writer: Any = field(default=None, repr=False)
    _session_guard: Any = field(default_factory=RLock, repr=False)

    @contextmanager
    def session_title_write(self, session_id: str):
        """迟到的标题仅在本进程仍拥有该会话时写回。"""
        with self._session_guard:
            yield self.session_id == session_id and self.session_writer is not None

    def close_session_writer(self) -> None:
        with self._session_guard:
            instances.release_lock(self.session_writer)
            self.session_writer = None

    @classmethod
    def start(cls, config: Dict, settings: Settings, trusted: frozenset = frozenset(),
              *, interactive: bool = False, session_id: Optional[str] = None,
              session_writer=None) -> "AppState":
        """按归一后的配置构造主 Agent，发现扩展点。`trusted` 是已确认的仓库信任类别。"""
        catalog = from_config(config, settings, capabilities.load_cache(MODEL_CATALOG_CACHE))
        default = config["default"]
        secret_default = ModelRef(default["provider"], default["model"])
        try:
            instance = instances.get_instance(instances.current_instance_id())
        except instances.InstanceError:
            instance = instances.ensure_default_agent()
        role_id = instance.role
        role_obj = role_lib.get_role(role_id)
        if role_obj is None:
            logging.getLogger(__name__).warning("Agent 身份角色不存在，已回落 default：%s", role_id)
            role_id = role_lib.DEFAULT_ROLE_ID
            role_obj = role_lib.get_role(role_id) or role_lib.default_role()
        gov = settings.governance()
        try:
            main_target = resolve_role_target(role_obj, "main", gov, catalog, secret_default)
        except ModelTargetUnavailableError:
            gov, reverted = gov.revert_deep_bindings()
            if reverted:
                save(settings.with_governance(gov))
                settings.set_governance(gov)
                settings.warnings.append(
                    f"模型表 deep 已无有效模型，已将 {', '.join(reverted)} 自动退回 default 表"
                )
            main_target = resolve_role_target(role_obj, "main", gov, catalog, secret_default)
        for warning in main_target.warnings:
            settings.warnings.append(warning)
        provider, model_id = main_target.primary.provider, main_target.primary.model_id
        configured_mode = settings.get("boundary.default_mode")
        role_cap = getattr(role_obj, "sandbox_mode", None)
        mode = narrow_mode(configured_mode, role_cap)
        if mode != configured_mode:
            settings.warnings.append(
                f"角色 {role_id} 的权限上限为 {mode}，本次按更严模式启动。"
            )
        approval = settings.get("boundary.default_approval")
        scope = scope_of(catalog, config.get("enabled_models") or [], kind=MODEL_KIND_LLM)

        project = plugins.project_dirs() if bool(settings.get("project.enabled")) else None
        user_skill_dirs = plugins.resolve_user_skill_dirs(settings, default_dirs=SKILLS_DIRS)
        discovery = plugins.discover_extensions(project, trusted=trusted, skills_user_dirs=user_skill_dirs)
        skills, skill_sources = discovery.skills, discovery.skill_sources
        skill_packs = discovery.skill_packs
        extensions = discovery.mcp
        registry = ExtensionRegistry()
        load_extensions(discovery.python, registry, settings)
        set_default_registry(registry)
        commands, modes, mode_warnings = _declarative_extensions(
            discovery, project, trusted, registry, str(settings.get("modes.order") or ""))
        source_labels = _SOURCE_LABELS
        # 成功加载的数量只进 startup_lines；这里留失败与告警明细。
        project_note = ""
        for name in registry.disabled:
            logging.getLogger(__name__).warning("编程式扩展 %s 加载失败已禁用", name)
        mcp_functions, mcp_failed = plugins.open_mcp_tools(
            extensions, plugins.mcp_timeout(settings)
        )
        for name in mcp_failed:
            logging.getLogger(__name__).warning("MCP 插件连接失败：%s", name)
        # 加载/连接失败必须在终端可见：只进日志的话，作者只会看到「静默没生效」。
        failed = [*registry.disabled, *mcp_failed]
        if failed:
            log_path = Path(LOG_FILE)
            try:
                log_hint = "~/" + log_path.relative_to(Path.home()).as_posix()
            except ValueError:
                log_hint = str(log_path)
            project_note += f"加载失败 {len(failed)} 个：{'、'.join(failed)}（详见 {log_hint}）。"
        if mode_warnings:
            project_note += (
                f"工作模式告警 {len(mode_warnings)} 条：{mode_warnings[0]}"
                + ("…" if len(mode_warnings) > 1 else "")
            )
        extra_tools = [*mcp_functions]
        extra_tools.extend(plugins.make_create_tools(settings))
        mcp_status = {
            ext.name: ("已停用" if not ext.enabled else "连接失败" if ext.name in mcp_failed else "已加载")
            for ext in extensions
        }

        session_id = session_id or new_session_id(settings)
        delegation = DelegationRegistry(DELEGATIONS_DIR)
        workflows = WorkflowRegistry(WORKFLOWS_DIR)
        background_delegation = BackgroundDelegation(settings)
        completer = SlashCompleter(
            [ref.display for ref in scope], settings,
            extra_commands=[
                (f"/{m.id}", f"[工作模式] {m.description or m.name}")
                for m in modes if m.id not in ("default", "goal")
            ] + [
                (f"/{c.name}", f"[{source_labels[c.source]}] 自定义命令")
                for c in commands.values()
            ],
            skills=skills,
        )
        sandbox = default_sandbox()
        memory = _open_memory(settings, catalog, secret_default, agent_id=instance.id)
        knowledge = _open_knowledge(settings, catalog)
        memory_target = (
            ModelBinder(catalog, gov, secret_default).role(ROLE_MEMORY)
            if memory == "builtin"
            else None
        )
        try:
            runnable = build_agent(
                catalog, provider, model_id, mode, settings, extra_tools=extra_tools, skills=skills,
                memory=memory, knowledge=knowledge, delegation=delegation, delegation_models=scope,
                workflows=workflows,
                background_delegation=background_delegation, extensions=registry, sandbox=sandbox,
                approval=approval,
                thinking=main_target.primary.thinking,
                fallback_entries=main_target.fallbacks,
                memory_entry=memory_target.primary if memory_target is not None else None,
                governance=settings.governance,
                secret_default_ref=secret_default,
                role=role_obj,
            )
        except BaseException:
            if isinstance(memory, MemoryHost):
                memory.close()
            if isinstance(knowledge, KnowledgeHost):
                knowledge.close()
            raise

        state = cls(
            config=config,
            settings=settings,
            catalog=catalog,
            provider=provider,
            model_id=model_id,
            mode=mode,
            runnable=runnable,
            memory=memory,
            knowledge=knowledge,
            session_id=session_id,
            completer=completer,
            plugin_commands=commands,
            plugin_skills=skills,
            skill_sources=skill_sources,
            skill_packs=skill_packs,
            skill_pack_info=discovery.pack_info,
            plugin_extensions=extensions,
            mcp_status=mcp_status,
            extension_registry=registry,
            extra_tools=extra_tools,
            delegation=delegation,
            workflows=workflows,
            background_delegation=background_delegation,
            project_note=project_note,
            approval=approval,
            sandbox=sandbox,
            work_modes=tuple(modes),
            active_main_target=main_target,
            interactive=bool(interactive),
            instance_id=instance.id,
            instance_display=instance.display_name,
            role_id=role_id,
            role_obj=role_obj,
        )
        state.session_writer = session_writer
        if session_writer is not None and state.runnable.db.get_session(session_id, runs_limit=0) is not None:
            raise instances.SessionBusyError("新对话编号已存在，请重新启动 aaa。")
        try:
            session_roles.save(session_id, role_id, DB_FILE)
        except Exception:
            logging.getLogger(__name__).warning("记录会话角色失败", exc_info=True)
        state.completer.status_provider = state.command_status
        return state

    def close_memory(self) -> None:
        memory, self.memory = self.memory, None
        if isinstance(memory, MemoryHost):
            memory.close()

    def close_knowledge(self) -> None:
        knowledge, self.knowledge = self.knowledge, None
        if isinstance(knowledge, KnowledgeHost):
            knowledge.close()

    @property
    def model_ref(self) -> ModelRef:
        return ModelRef(self.provider, self.model_id)

    def selection(self) -> Tuple[Channel, ChannelModel]:
        """当前渠道与模型；一次查询，供标题生成等无状态调用使用。"""
        return self.catalog.require(self.provider, self.model_id)

    def window(self) -> int:
        """当前模型的上下文窗口；不缓存，避免与配置分叉。"""
        return self.catalog.window(self.provider, self.model_id)

    @property
    def delegation_owner(self) -> tuple[str, str]:
        return str(self.settings.get("memory.user_id")), self.session_id

    def _current_instance_role_id(self) -> str:
        try:
            return instances.get_instance(instances.current_instance_id()).role
        except instances.InstanceError:
            return role_lib.DEFAULT_ROLE_ID

    @staticmethod
    def _role_for(role_id: str) -> Any:
        role = role_lib.get_role(role_id)
        if role is None:
            logging.getLogger(__name__).warning("角色不存在，已回落 default：%s", role_id)
            return role_lib.get_role(role_lib.DEFAULT_ROLE_ID) or role_lib.default_role()
        return role

    def select_session(self, session: AgentSession | None, *, keep_work_mode: bool = False) -> None:
        """先取得目标写锁，切换失败时保留当前会话及其写锁。"""
        session_id = session.session_id if session is not None else new_session_id(self.settings)
        if session_id == self.session_id:
            if session is None:
                raise instances.SessionBusyError("新对话编号已存在，请重试 /new。")
            return
        with self._session_guard:
            previous_writer = self.session_writer
            writer = None
            if previous_writer is not None:
                writer = instances.acquire_session_writer(HOME_DIR, session_id)
                if writer is None:
                    raise instances.SessionBusyError(instances.SESSION_BUSY_MESSAGE)
            try:
                if writer is not None:
                    exists = self.runnable.db.get_session(session_id, runs_limit=0) is not None
                    if exists != (session is not None):
                        raise instances.SessionBusyError("对话已被其他终端修改，请刷新列表后重试。")
                self._switch_session(session_id, is_new=session is None, keep_work_mode=keep_work_mode)
            finally:
                if self.session_id == session_id:
                    self.session_writer = writer
                    instances.release_lock(previous_writer)
                else:
                    instances.release_lock(writer)

    def _switch_session(self, session_id: str, *, is_new: bool, keep_work_mode: bool) -> None:
        """转换会话的角色与工作模式；失败时撤回已经切换的状态。"""
        previous_session = self.session_id
        previous_work_mode = self.work_mode
        previous_goal = self.goal
        previous_injection = self.active_goal_sections()
        approved_before, context_before = set(self.approved), self.context_tokens
        previous_role_id, previous_role_obj = self.role_id, self.role_obj
        previous_target = self.active_main_target
        previous_provider, previous_model = self.provider, self.model_id
        previous_permission_mode = self.mode
        if is_new:
            role_id = self._current_instance_role_id()
            role_save_needed = True
        elif keep_work_mode:
            stored = session_roles.load(session_id, DB_FILE) or session_roles.load(previous_session, DB_FILE)
            role_id = stored or self._current_instance_role_id()
            role_save_needed = True
        else:
            stored = session_roles.load(session_id, DB_FILE)
            role_id = stored or self._current_instance_role_id()
            role_save_needed = stored is None
        role_obj = self._role_for(role_id)
        new_target = resolve_role_target(
            role_obj, "main", self.settings.governance(), self.catalog, self.secret_default_ref()
        )
        previous_signature = previous_target.signature if previous_target is not None else None
        role_changed = (
            role_id != previous_role_id
            or role_obj != previous_role_obj
            or new_target.signature != previous_signature
        )
        copied_modes = False
        if self.interactive:
            if previous_goal is not None and previous_goal.status == STATUS_ACTIVE:
                goal_store.pause(previous_session, PAUSE_RESTORE, DB_FILE)
            if keep_work_mode:
                mode_store.copy_session(previous_session, session_id, DB_FILE)
                copied_modes = True
                if previous_goal is not None:
                    goal_store.copy(previous_session, session_id, DB_FILE)
                    goal_roles.copy(previous_session, session_id, DB_FILE)
        self.session_id = session_id
        self.approved.clear()
        self.revoke_unsandboxed_session()
        self.context_tokens = None
        if role_changed:
            self.role_id = role_id
            self.role_obj = role_obj
            self.active_main_target = new_target
            self.provider, self.model_id = new_target.primary.provider, new_target.primary.model_id
            self.mode = narrow_mode(self.mode, getattr(role_obj, "sandbox_mode", None))
        loaded = goal_store.load(session_id, DB_FILE) if self.interactive else None
        target_before = loaded
        if loaded is not None:
            if loaded.pause_kind == PAUSE_PLAN:
                # 离开原会话或进程后 plan 周期已结束，不能沿用 plan 暂停语义。
                loaded = replace(loaded, pause_kind=PAUSE_RESTORE)
                goal_store.save(session_id, loaded, DB_FILE)
            if loaded.status == STATUS_ACTIVE:
                loaded = goal_store.pause(session_id, PAUSE_RESTORE, DB_FILE)
        self.goal = loaded
        try:
            # 会话切换不能在目标会话上调用源模式的 on_switch。
            if not keep_work_mode:
                self.work_mode = "default"
            if (
                self.work_mode != previous_work_mode
                or role_changed
                or self.active_goal_sections() != previous_injection
            ):
                self.rebuild_runnable()
        except Exception:
            self.work_mode = previous_work_mode
            if copied_modes:
                for item in mode_store.list_for_session(session_id, DB_FILE):
                    if item.mode_id != "goal":
                        mode_store.delete(session_id, item.mode_id, DB_FILE)
            if previous_goal is not None:
                goal_store.save(previous_session, previous_goal, DB_FILE)
            if target_before is not None:
                goal_store.save(session_id, target_before, DB_FILE)
            elif keep_work_mode:
                goal_store.delete(session_id, DB_FILE)
            self.goal = previous_goal
            self.session_id = previous_session
            self.approved.update(approved_before)
            self.context_tokens = context_before
            if role_changed:
                self.role_id = previous_role_id
                self.role_obj = previous_role_obj
                self.active_main_target = previous_target
                self.provider, self.model_id = previous_provider, previous_model
                self.mode = previous_permission_mode
            raise
        if self.interactive:
            notify_work_mode_switch(self, previous_work_mode, "default", previous_session, db_file=DB_FILE)
            for item in mode_store.list_for_session(session_id, DB_FILE):
                if item.mode_id != "goal" and (item.status == STATUS_ACTIVE or item.run_authorized):
                    mode_store.save(replace(item, status=STATUS_PAUSED, run_authorized=False,
                                            pause_reason=PAUSE_RESTORE), DB_FILE)
        if role_save_needed:
            try:
                session_roles.save(session_id, role_id, DB_FILE)
            except Exception:
                logging.getLogger(__name__).warning("记录会话角色失败", exc_info=True)
        self.shell_outputs.clear()
        if self.background_delegation is not None:
            self.background_delegation.cancel_owner(
                (str(self.settings.get("memory.user_id")), previous_session))

    def work_mode_spec(self, mode_id: str) -> Optional[WorkModeSpec]:
        """注册表里已启用的模式声明；不存在或已停用返回 None。"""
        return next((m for m in self.work_modes if m.id == mode_id and m.enabled), None)

    def work_mode_prompt(self, mode_id: str) -> str:
        """渲染工作模式提示词：字符串直取，callable 收 RenderInfo；失败视为空并记日志。"""
        spec = self.work_mode_spec(mode_id)
        if spec is None or mode_id == "default":
            return ""
        instructions = spec.instructions
        if callable(instructions):
            try:
                return str(instructions(RenderInfo(
                    mode=self.mode, extension="", work_mode=mode_id,
                ))).strip()
            except Exception:
                logging.getLogger(__name__).warning(
                    "工作模式 %s 的提示词渲染失败", mode_id, exc_info=True)
                return ""
        return str(instructions).strip()

    def set_work_mode(self, mode_id: str) -> None:
        """切换工作模式：重建执行体并暂停离开的任务，切回不恢复运行授权。

        幂等跳过同值；构造失败时回滚工作模式与目标状态并把错误抛给调用方。
        """
        if self.work_mode_spec(mode_id) is None:
            raise ValueError(f"未知工作模式：{mode_id}")
        if mode_id == self.work_mode:
            return
        previous = self.work_mode
        previous_goal = self.goal
        self.work_mode = mode_id
        self.revoke_unsandboxed_session()
        try:
            goal = self.goal
            if goal is not None:
                if mode_id == "plan" and goal.status == STATUS_ACTIVE:
                    self.goal = replace(goal, status=STATUS_PAUSED, pause_kind=PAUSE_PLAN)
                elif (previous == "goal" and mode_id != "goal"
                      and goal.status == STATUS_ACTIVE):
                    self.goal = replace(goal, status=STATUS_PAUSED, pause_kind=PAUSE_SWITCH)
            if self.goal is not goal:
                goal_store.save(self.session_id, self.goal, DB_FILE)
            self.rebuild_runnable()
            notify_work_mode_switch(self, previous, mode_id, self.session_id, db_file=DB_FILE)
        except Exception:
            if previous_goal is not None and self.goal is not previous_goal:
                goal_store.save(self.session_id, previous_goal, DB_FILE)
            self.goal = previous_goal
            self.work_mode = previous
            raise

    def active_goal_sections(self) -> str:
        """当前会话注入系统提示词的目标段；没有或已完成/停止时为空。"""
        return self.goal.injection() if self.goal is not None else ""

    def _apply_goal_state(self, goal: Optional[Goal]) -> None:
        """更新当前会话目标；仅当注入提示词的内容变化时重建执行体。"""
        previous = self.goal
        previous_text = self.active_goal_sections()
        self.goal = goal
        if self.active_goal_sections() != previous_text:
            try:
                self.rebuild_runnable()
            except Exception:
                self.goal = previous
                raise

    def begin_goal_clarification(
        self, condition: str, *, token_budget: Optional[int] = None,
        max_turns: Optional[int] = None,
    ) -> str:
        """进入 goal 澄清阶段：记录草案、切到 goal 只读澄清，不设定正式目标。"""
        if self.work_mode == "plan":
            raise ValueError("当前处于 plan 模式，请先切回 default 再设定目标")
        condition = str(condition or "").strip()
        if not condition:
            raise ValueError("目标条件不能为空")
        previous = (self.goal_clarifying, self.goal_draft_condition, self.goal_draft_token_budget,
                    self.goal_draft_max_turns, self.goal_contract_draft, self.work_mode)
        try:
            self.goal_draft_condition = condition
            self.goal_draft_token_budget = token_budget
            self.goal_draft_max_turns = max_turns
            self.goal_contract_draft = None
            self.goal_clarifying = True
            if self.work_mode != "goal":
                self.set_work_mode("goal")
        except Exception:
            (self.goal_clarifying, self.goal_draft_condition, self.goal_draft_token_budget,
             self.goal_draft_max_turns, self.goal_contract_draft, self.work_mode) = previous
            raise
        return condition

    def receive_goal_clarification(self, text: str) -> Optional[GoalContract]:
        """解析澄清轮输出；补齐五节契约后保存为待批准草案。"""
        if not self.goal_clarifying:
            return None
        contract = parse_goal_contract(text)
        if contract is not None:
            self.goal_contract_draft = contract
        return contract

    def approve_goal_contract(self) -> Goal:
        """显式批准当前契约草案：写入正式目标并开始无人值守首轮。"""
        contract = self.goal_contract_draft
        if contract is None:
            raise ValueError("当前没有待批准的目标契约草案")
        labels = (
            ("目标与完成条件", contract.outcome),
            ("交付物与验收证据", contract.deliverables),
            ("约束与不变项", contract.constraints),
            ("边界", contract.boundaries),
            ("何时停下问用户", contract.stop_conditions),
        )
        condition = "\n".join(f"{label}：{value}" for label, value in labels)
        previous = (self.goal_clarifying, self.goal_contract_draft, self.goal_draft_condition,
                    self.goal_draft_token_budget, self.goal_draft_max_turns)
        self.goal_clarifying = False
        try:
            goal = self.set_goal(
                condition,
                token_budget=self.goal_draft_token_budget,
                max_turns=self.goal_draft_max_turns,
                acceptance=acceptance_items(contract),
            )
        except Exception:
            (self.goal_clarifying, self.goal_contract_draft, self.goal_draft_condition,
             self.goal_draft_token_budget, self.goal_draft_max_turns) = previous
            raise
        self.goal_contract_draft = None
        self.goal_draft_condition = ""
        self.goal_draft_token_budget = None
        self.goal_draft_max_turns = None
        return goal

    def cancel_goal_clarification(self) -> None:
        """取消澄清草案：不设定目标，保持 goal 模式。"""
        self.goal_clarifying = False
        self.goal_contract_draft = None
        self.goal_draft_condition = ""
        self.goal_draft_token_budget = None
        self.goal_draft_max_turns = None
        if self.work_mode == "goal":
            try:
                self.rebuild_runnable()
            except Exception:
                logging.getLogger(__name__).warning("rebuilding after cancel clarification failed", exc_info=True)

    def set_goal(self, condition: str, *, token_budget: Optional[int] = None,
                 max_turns: Optional[int] = None,
                 acceptance: Optional[tuple] = None) -> Goal:
        """由用户设定（或替换）当前会话目标并开始持久化；注入生效失败则回滚。"""
        if self.work_mode == "plan":
            raise ValueError("当前处于 plan 模式，请先切回 default 再设定目标")
        condition = str(condition or "").strip()
        budget = int(token_budget if token_budget is not None else self.settings.get("goal.token_budget"))
        turns = int(max_turns if max_turns is not None else self.settings.get("goal.max_turns"))
        goal = Goal(
            condition=condition, token_budget=budget, max_turns=turns,
            acceptance=tuple(acceptance or ()),
        )
        previous = self.goal
        previous_mode = self.work_mode
        previous_snapshot = goal_roles.load(self.session_id, DB_FILE)
        # `/goal` 是 goal 内置工作模式的入口命令：设定目标即进入 goal 模式并重建执行体。
        self.goal_clarifying = False
        self.work_mode = "goal"
        goal_store.save(self.session_id, goal, DB_FILE)
        goal_roles.save(
            self.session_id, self.role_id, role_lib.role_fingerprint(self.role_obj), DB_FILE
        )
        try:
            self._apply_goal_state(goal)
        except Exception:
            if previous is None:
                goal_store.delete(self.session_id, DB_FILE)
                goal_roles.delete(self.session_id, DB_FILE)
            else:
                goal_store.save(self.session_id, previous, DB_FILE)
                if previous_snapshot is not None:
                    goal_roles.save(self.session_id, previous_snapshot[0], previous_snapshot[1], DB_FILE)
                else:
                    goal_roles.delete(self.session_id, DB_FILE)
            self.goal = previous
            self.work_mode = previous_mode
            raise
        return goal

    def pause_goal(self, kind: str = "user") -> Optional[Goal]:
        """暂停当前进行中的目标；没有或非进行中返回原目标。"""
        goal = self.goal
        if goal is None or goal.status != STATUS_ACTIVE:
            return goal
        paused = replace(goal, status=STATUS_PAUSED, pause_kind=kind)
        goal_store.save(self.session_id, paused, DB_FILE)
        self._apply_goal_state(paused)
        return paused

    def resume_goal(self) -> Goal:
        """用户显式继续一个已暂停的目标。"""
        goal = self.goal
        if goal is None:
            raise ValueError("当前会话没有目标")
        if goal.status == STATUS_ACTIVE:
            return goal
        if goal.status != STATUS_PAUSED:
            raise ValueError("只有已暂停的目标可以继续；请重新设定目标")
        if self.work_mode == "plan":
            raise ValueError("当前处于 plan 模式，离开后目标保持暂停；如需现在继续请先切回 default 并显式继续")
        if self.goal_clarifying:
            raise ValueError("请先批准或取消当前目标草案")
        snapshot = goal_roles.load(self.session_id, DB_FILE)
        current_fp = role_lib.role_fingerprint(self.role_obj)
        if snapshot is not None and (snapshot[0] != self.role_id or snapshot[1] != current_fp):
            raise ValueError("当前生效角色与目标契约职责不兼容，目标保持暂停；请切回兼容角色或重新设定目标。")
        if goal.pause_kind == PAUSE_LIMIT or goal.turns >= goal.max_turns:
            goal = replace(goal, turns=0, turns_total=max(goal.turns_total, goal.turns))
        self.set_work_mode("goal")
        resumed = replace(
            goal, status=STATUS_ACTIVE, pause_kind="", stop_reason="", idle_turns=0,
        )
        goal_store.save(self.session_id, resumed, DB_FILE)
        self._apply_goal_state(resumed)
        return resumed

    def stop_goal(self, reason: str = "用户停止") -> Goal:
        """正式停止当前目标：保留记录与统计，撤销继续能力。"""
        goal = self.goal
        if goal is None:
            raise ValueError("当前会话没有目标")
        stopped = replace(goal, status=STATUS_STOPPED, stop_reason=str(reason or "用户停止"))
        goal_store.save(self.session_id, stopped, DB_FILE)
        self._apply_goal_state(stopped)
        return stopped

    def clear_goal(self) -> None:
        """解除当前会话的目标并让提示词生效；失败时目标保持原样，错误抛给调用方。"""
        previous = self.goal
        if previous is None:
            return
        goal_store.delete(self.session_id, DB_FILE)
        goal_roles.delete(self.session_id, DB_FILE)
        try:
            self._apply_goal_state(None)
        except Exception:
            goal_store.save(self.session_id, previous, DB_FILE)
            self.goal = previous
            raise

    def apply_goal(self, goal: Optional[Goal]) -> None:
        """接收回合结束后已落库的目标新状态（判定/预算/状态变化）。"""
        self._apply_goal_state(goal)

    def cycle_work_mode(self) -> str:
        """沿配置顺序（`modes.order`）或 `(order, id)` 循环到下一个已启用模式。"""
        ordered = plugins.sort_modes(
            [m for m in self.work_modes if m.enabled],
            str(self.settings.get("modes.order") or ""),
        )
        ids = [m.id for m in ordered]
        if len(ids) < 2:
            return self.work_mode
        index = ids.index(self.work_mode) if self.work_mode in ids else 0
        target = ids[(index + 1) % len(ids)]
        self.set_work_mode(target)
        return target

    def set_permissions(
        self,
        *,
        mode: Optional[str] = None,
        approval: Optional[str] = None,
        persist: bool = True,
    ) -> None:
        """统一更新权限写边界与审批偏好：先重建执行体，通过后再持久化为启动默认。"""
        if mode is not None and mode not in MODES:
            raise ValueError(f"未知权限模式：{mode}")
        if mode is not None:
            cap = getattr(getattr(self, "role_obj", None), "sandbox_mode", None)
            if cap and narrow_mode(mode, cap) != mode:
                raise ValueError(
                    f"当前角色 {self.role_id} 的权限上限为 {narrow_mode(mode, cap)}，不能切换到 {mode}"
                )
        if approval is not None and approval not in APPROVAL_POLICIES:
            raise ValueError(f"未知审批偏好：{approval}")
        prev_mode, prev_approval = self.mode, self.approval
        next_mode = mode if mode is not None else prev_mode
        next_approval = approval if approval is not None else prev_approval
        changed_mode = next_mode != prev_mode
        changed_approval = next_approval != prev_approval
        settings = self.settings if persist else None
        previous_runtime = (self.runnable, self.completer, self.context_tokens) if settings is not None else None
        previous_settings = {}
        if settings is not None:
            updates = {}
            if mode is not None:
                updates["boundary.default_mode"] = next_mode
            if approval is not None:
                updates["boundary.default_approval"] = next_approval
            for path, value in updates.items():
                previous_settings[path] = settings.get(path)
                settings.set(path, value)
        try:
            if changed_mode or changed_approval:
                self.mode, self.approval = next_mode, next_approval
                self.rebuild_runnable()
            if settings is not None:
                save(settings)
        except Exception:
            self.mode, self.approval = prev_mode, prev_approval
            if previous_runtime is not None:
                self.runnable, self.completer, self.context_tokens = previous_runtime
            for path, value in previous_settings.items():
                settings.set(path, value)
            raise
        if changed_approval:
            self.approved.clear()
            self.tool_allows.clear()
        if changed_mode or changed_approval:
            self.revoke_unsandboxed_session()
        if changed_mode and self.background_delegation is not None:
            self.background_delegation.cancel_owner(self.delegation_owner)

    def can_trust_unsandboxed_session(self) -> bool:
        """当前状态是否允许无系统隔离的本会话常规前台命令放行。"""
        probe = self.sandbox_probe() if hasattr(self, "sandbox_probe") else None
        return (
            probe is not None
            and not probe.available
            and getattr(self, "work_mode", "default") == "default"
            and self.mode == MODE_WRITE
            and getattr(self, "approval", APPROVAL_ON_REQUEST) == APPROVAL_ON_REQUEST
        )

    def grant_unsandboxed_session(
        self,
        session_id: Optional[str] = None,
        cwd: Optional[Path] = None,
    ) -> bool:
        """仅在内存登记绑定 (session_id, resolved_cwd) 的无隔离放行。"""
        if not self.can_trust_unsandboxed_session():
            self.unsandboxed_session_grant = None
            return False
        sid = self.session_id if session_id is None else session_id
        resolved_cwd = str(Path(cwd or Path.cwd()).resolve())
        self.unsandboxed_session_grant = (sid, resolved_cwd)
        return True

    def revoke_unsandboxed_session(self) -> None:
        self.unsandboxed_session_grant = None

    def has_unsandboxed_session_grant(
        self,
        session_id: Optional[str] = None,
        cwd: Optional[Path] = None,
    ) -> bool:
        """校验无隔离放行是否仍有效；任一条件失效即刻撤销。"""
        grant = getattr(self, "unsandboxed_session_grant", None)
        if grant is None:
            return False
        if not self.can_trust_unsandboxed_session():
            self.unsandboxed_session_grant = None
            return False
        sid = self.session_id if session_id is None else session_id
        resolved_cwd = str(Path(cwd or Path.cwd()).resolve())
        if grant != (sid, resolved_cwd):
            self.unsandboxed_session_grant = None
            return False
        return True

    def set_approval(self, approval: str, *, persist: bool = False) -> None:
        """切换交互偏好轴（hitl / on-request / never），清审批缓存并重建执行体同步提示词。"""
        self.set_permissions(approval=approval, persist=persist)

    def sandbox_probe(self):
        """返回当前 OS 沙箱探测状态。"""
        return self.sandbox.probe()

    def degraded_notice(self) -> str:
        """无沙箱降级提示；沙箱可用时返回空字符串。"""
        probe = self.sandbox_probe()
        if probe.available:
            return ""
        parts = [f"无沙箱降级：{probe.reason or '当前环境无可用 OS 沙箱'}"]
        if probe.hint:
            parts.append(probe.hint)
        parts.append("受限模式下命令将逐条确认后直接运行；文件工具照常受进程内策略保护。")
        return "；".join(parts)

    def small_model_profile(self) -> SmallModelProfile:
        """当前主模型的小模型适配与小窗口自适应参数；兼容精简测试替身。"""
        settings = getattr(self, "settings", None)
        catalog = getattr(self, "catalog", None)
        if settings is None:
            return resolve_small_model_profile(0, Settings({"model.small_model_mode": "off"}))
        window = 0
        if catalog is not None:
            try:
                _, model = catalog.require(self.provider, self.model_id)
                window = window_of(catalog, self.provider, self.model_id, model)
            except Exception:
                window = 0
        return resolve_small_model_profile(window, settings)

    def startup_lines(self) -> List[str]:
        """交互启动首屏的状态行：MCP 每台一行，然后记忆、技能、工具、插件及小模型适配提示。"""
        lines: List[str] = []
        for name, status in self.mcp_status.items():
            if status == "已停用":
                continue
            result = "已连接" if status == "已加载" else "连接失败"
            lines.append(f"MCP：{name} {result}")
        if self.memory == "builtin":
            memory_label = "内置"
        elif isinstance(self.memory, MemoryHost):
            memory_label = f"外置 {getattr(self.memory, 'engine_id', '') or 'external'}"
        else:
            memory_label = "未启用"
        lines.append(f"记忆（memory）：{memory_label}")
        profile = AppState.small_model_profile(self)
        if profile.active:
            lines.append(f"技能（skills）：{len(self.skill_sources)}（小模型适配：仅手动 $触发）")
        else:
            lines.append(f"技能（skills）：{len(self.skill_sources)}")
        # 按模型实际可见的唯一函数名计数；Toolkit 容器不算一个工具。
        lines.append(f"工具（tools）：{model_tool_count(self.runnable, getattr(self, 'session_id', None))}")
        plugins = sum(1 for ext in self.plugin_extensions if getattr(ext, "enabled", False))
        lines.append(f"插件（plugins）：{plugins + len(self.extension_registry.loaded)}")
        if profile.active:
            limit_note = f" · 工具上限 {profile.tool_call_limit}" if profile.tool_call_limit else ""
            lines.append(f"小模型适配：已启用（{profile.reason} · 精简核心工具与紧凑上下文{limit_note}）")
        return lines

    def set_mode(self, mode: str, *, persist: bool = False) -> None:
        """权限模式与执行体一起生效；构造失败时保留原模式。"""
        self.set_permissions(mode=mode, persist=persist)

    def secret_default_ref(self) -> ModelRef:
        default = self.config.get("default")
        if isinstance(default, dict) and default.get("provider") and default.get("model"):
            return ModelRef(default["provider"], default["model"])
        return ModelRef(self.provider, self.model_id)

    def model_binding(self) -> ModelBinder:
        """当前目录、治理与默认模型组成的绑定入口。"""
        return ModelBinder(self.catalog, self.settings.governance, self.secret_default_ref())

    def resolved_main_target(self) -> ResolvedTarget:
        if self.active_main_target is not None:
            return self.active_main_target
        entry = TableEntry(self.provider, self.model_id, THINKING_DEFAULT)
        if not callable(getattr(self.catalog, "require", None)):
            return self.model_binding().unpinned(entry, role_id=ROLE_CHAT)
        return self.model_binding().direct(entry, MODEL_KIND_LLM, role_id=ROLE_CHAT)

    def resolved_memory_target(self) -> Optional[ResolvedTarget]:
        if self.memory != "builtin":
            return None
        return self.model_binding().role(ROLE_MEMORY)

    def resolved_tiny_target(self) -> ResolvedTarget:
        return self.model_binding().role(ROLE_TINY)

    def resolved_judge_target(self) -> ResolvedTarget:
        return self.model_binding().role(ROLE_JUDGE)

    def run_attribution(self) -> Dict[str, Any]:
        return build_channel_attribution(self.resolved_main_target(), self.resolved_memory_target())

    def status_model_parts(self) -> Tuple[str, str]:
        """状态条模型段拆分：返回 `(模型名含可选表前缀, 思考档位)`，供状态条独立渲染水位图标与配色。"""
        main = self.resolved_main_target()
        prefix = f"{main.requested_table}:" if main.requested_table else ""
        return f"{prefix}{main.primary.model_id}", main.primary.thinking

    def status_model_label(self) -> str:
        """文本口径模型标签：槽位态带表前缀，直绑单模型仅展模型名；非 default 思考档附简标。"""
        name, thinking = self.status_model_parts()
        suffix = f"({thinking})" if thinking != THINKING_DEFAULT else ""
        return f"{name}{suffix}"

    def effective_sandbox_mode(self) -> str:
        """模式阶段约束：只允许收窄权限；plan 与 goal 澄清阶段强制只读。"""
        if self.work_mode == "plan" or self.goal_clarifying:
            return "read-only"
        return self.mode

    def _build_runnable_for(
        self,
        catalog: Catalog,
        settings: Settings,
        main_target: ResolvedTarget,
        secret_default: ModelRef,
        scope: Tuple[ModelRef, ...],
    ) -> Agent:
        memory_target = (
            ModelBinder(catalog, settings.governance, secret_default).role(ROLE_MEMORY)
            if self.memory == "builtin"
            else None
        )
        return build_agent(
            catalog,
            main_target.primary.provider,
            main_target.primary.model_id,
            self.effective_sandbox_mode(),
            settings,
            extra_tools=self.extra_tools,
            skills=self.plugin_skills,
            memory=self.memory,
            knowledge=self.knowledge,
            delegation=self.delegation,
            delegation_models=scope,
            workflows=self.workflows,
            background_delegation=self.background_delegation,
            extensions=self.extension_registry,
            sandbox=self.sandbox,
            approval=self.approval,
            work_mode=self.work_mode,
            work_mode_prompt=self.work_mode_prompt(self.work_mode),
            active_goal=self.active_goal_sections(),
            thinking=main_target.primary.thinking,
            fallback_entries=main_target.fallbacks,
            memory_entry=memory_target.primary if memory_target is not None else None,
            governance=self.settings.governance,
            secret_default_ref=secret_default,
            role=self.role_obj,
        )

    def command_status(self) -> Dict[str, str]:
        """给 `/` 补全菜单提供状态类命令的当前实时值。"""
        if self.memory == "builtin":
            mem_label = "内置"
        elif isinstance(self.memory, MemoryHost):
            mem_label = getattr(self.memory, "engine_id", "") or "外置"
        else:
            mem_label = "关闭"
        if isinstance(self.knowledge, KnowledgeHost):
            kb_label = getattr(self.knowledge, "engine_id", "") or "外置"
        elif self.knowledge is not None:
            kb_label = "内置"
        else:
            kb_label = "关闭"
        return {
            "mode": self.mode,
            "approval": self.approval,
            "memory": mem_label,
            "knowledge": kb_label,
            "work_mode": self.work_mode,
        }

    def _refresh_completer(self) -> None:
        self.completer = SlashCompleter(
            [ref.display for ref in self.scope()], self.settings,
            extra_commands=[
                (f"/{m.id}", f"[工作模式] {m.description or m.name}")
                for m in self.work_modes if m.id not in ("default", "goal") and m.enabled
            ] + [
                (f"/{c.name}", f"[{_SOURCE_LABELS[c.source]}] 自定义命令")
                for c in self.plugin_commands.values()
            ],
            skills=self.plugin_skills,
            status_provider=self.command_status,
        )

    def rebuild_runnable(self) -> None:
        """按当前设置重建主 Agent。"""
        main_target = self.resolved_main_target()
        self.runnable = self._build_runnable_for(
            self.catalog,
            self.settings,
            main_target,
            self.secret_default_ref(),
            self.scope(),
        )
        self._refresh_completer()
        self.context_tokens = None

    def reload_project_extensions(self, *, ask=None) -> None:
        """按当前目录重扫项目级声明式扩展（命令、技能、工作模式），替换上一次的发现结果。

        进入未信任仓库时只对技能与工作模式两类合并询问一次，拒绝即不加载。MCP、Python
        扩展、记忆引擎与动画不参与：它们保持启动时的装配，重启生效。
        """
        project = plugins.project_dirs() if bool(self.settings.get("project.enabled")) else None
        trusted = trust.ensure(
            project, interactive=True, always=self.trust_repo, ask=ask, kinds=_MIGRATED_KINDS,
        )
        discovery = plugins.discover_extensions(
            project, trusted=trusted,
            skills_user_dirs=plugins.resolve_user_skill_dirs(self.settings, default_dirs=SKILLS_DIRS),
        )
        commands, modes, _ = _declarative_extensions(
            discovery, project, trusted, self.extension_registry,
            str(self.settings.get("modes.order") or ""),
        )
        self.plugin_commands = commands
        self.plugin_skills = discovery.skills
        self.skill_sources = discovery.skill_sources
        self.skill_packs = discovery.skill_packs
        self.skill_pack_info = discovery.pack_info
        self.work_modes = tuple(modes)

    def migrate_cwd(self, target: str, *, ask=None) -> None:
        """把会话工作目录迁到 `target`：项目根变化时先重扫声明式扩展，再重建执行体。

        重建取的是重扫后的技能与工具，顺序不能反。任何一步失败都回到迁移前的目录、`PWD`、
        扩展装配、执行体与工作模式，错误抛给调用方；`os.chdir` 自己失败时什么都没变。
        迁移成功后把迁移前的目录记在 `previous_cwd`。
        """
        previous_cwd, previous_pwd = os.getcwd(), os.environ.get("PWD")
        previous_root = plugins.project_root()
        before = (self.runnable, self.context_tokens, self.plugin_commands, self.plugin_skills,
                  self.skill_sources, self.skill_packs, self.skill_pack_info, self.work_modes,
                  self.work_mode)
        os.chdir(target)
        try:
            # os.chdir 不动环境里的 PWD：同步一次，之后起的子进程才看得到新目录。
            os.environ["PWD"] = os.getcwd()
            if plugins.project_root() != previous_root:
                self.reload_project_extensions(ask=ask)
            if self.work_mode_spec(self.work_mode) is None:
                # 当前模式来自旧项目的文件声明，重扫后已不存在。
                self.work_mode = "default"
            self.rebuild_runnable()
        except Exception:
            os.chdir(previous_cwd)
            if previous_pwd is None:
                os.environ.pop("PWD", None)
            else:
                os.environ["PWD"] = previous_pwd
            (self.runnable, self.context_tokens, self.plugin_commands, self.plugin_skills,
             self.skill_sources, self.skill_packs, self.skill_pack_info, self.work_modes,
             self.work_mode) = before
            raise
        self.previous_cwd = previous_cwd
        self.revoke_unsandboxed_session()

    def scope(self) -> Tuple[ModelRef, ...]:
        """可切换范围：enabled_models 模式匹配后的 LLM 模型。"""
        return scope_of(self.catalog, self.config.get("enabled_models") or [], kind=MODEL_KIND_LLM)

    def review_root(self) -> Path:
        """文件改动 diff 预览的根：统一文件工具读根为文件系统锚点。"""
        cwd = Path.cwd().resolve()
        return Path(cwd.anchor) if cwd.anchor else Path("/")

    def _ensure_deep_valid(
        self,
        catalog: Catalog,
        gov: ModelGovernance,
        secret_default: ModelRef,
    ) -> Tuple[ModelGovernance, Tuple[str, ...]]:
        """校验 `deep` 表是否可用；失效时按统一规则将指向 `deep` 的角色退回 `default`。"""
        try:
            ModelBinder(catalog, gov, secret_default).table(CHAT_TABLE_DEEP)
            return gov, ()
        except ModelTargetUnavailableError:
            return gov.revert_deep_bindings()

    def _swap_runtime_target(self, target: ResolvedTarget, runnable: Agent) -> None:
        """提交已通过试构与写盘的主运行态字段。"""
        self.provider, self.model_id = target.primary.provider, target.primary.model_id
        self.active_main_target = target
        self.runnable = runnable
        self._refresh_completer()
        self.context_tokens = None

    def _commit_runtime_change(
        self,
        *,
        config: Optional[Dict] = None,
        governance: Optional[ModelGovernance] = None,
        rebuild_catalog: bool = False,
        need_rebuild: Optional[bool] = None,
        persist_secret: bool = False,
        persist_settings: bool = False,
    ) -> _RuntimeCommitResult:
        """统一配置/治理试构事务：校验并按需回退 deep -> 试构 Catalog/目标/runnable -> 原子写盘 -> 原子交换内存。

        - `need_rebuild=True`：始终试构并重建主执行体（`apply_config`、`apply_settings(rebuild=True)`）。
        - `need_rebuild=False`：纯非重建路径（如 `ui.theme`），跳过目录与执行体重建，仅落盘。
        - `need_rebuild=None`：按主/内置记忆解析签名变化决定是否重建（`apply_governance`）。
        - 双文件写盘（`secret.yaml` + `config.toml`）若第二步失败则用旧配置自动回滚第一步；
          回滚也失败抛 `PartialConfigSaveError`。任何试构或写盘失败都不会污染当前内存状态。
        """
        target_config = self.config if config is None else config
        target_secret_default = (
            ModelRef(target_config["default"]["provider"], target_config["default"]["model"])
            if config is not None
            else self.secret_default_ref()
        )
        effective_gov = self.settings.governance() if governance is None else governance
        reverted_deep: Tuple[str, ...] = ()
        target_catalog = self.catalog
        new_main: Optional[ResolvedTarget] = None
        should_rebuild = False
        candidate_runnable: Optional[Agent] = None

        if need_rebuild is not False:
            if rebuild_catalog:
                target_catalog = from_config(
                    target_config, self.settings, capabilities.load_cache(MODEL_CATALOG_CACHE)
                )
            effective_gov, reverted_deep = self._ensure_deep_valid(
                target_catalog, effective_gov, target_secret_default
            )
            new_main = resolve_role_target(
                self.role_obj, "main", effective_gov, target_catalog, target_secret_default
            )
            if need_rebuild is None:
                old_main = self.resolved_main_target()
                old_mem = self.resolved_memory_target()
                new_mem = (
                    ModelBinder(target_catalog, effective_gov, target_secret_default).role(ROLE_MEMORY)
                    if self.memory == "builtin"
                    else None
                )
                # 只要实际解析结果变化（含间接表依赖如空 fast 回落 default），即触发试构与重建
                should_rebuild = (
                    old_main.signature != new_main.signature
                    or (old_mem.signature if old_mem else None) != (new_mem.signature if new_mem else None)
                )
            else:
                should_rebuild = True

        gov_changed = governance is not None or bool(reverted_deep)
        candidate_settings = (
            self.settings.with_governance(effective_gov) if gov_changed else self.settings
        )

        if should_rebuild and new_main is not None:
            target_scope = (
                scope_of(target_catalog, target_config.get("enabled_models") or [], kind=MODEL_KIND_LLM)
                if (config is not None or rebuild_catalog)
                else self.scope()
            )
            candidate_runnable = self._build_runnable_for(
                target_catalog, candidate_settings, new_main, target_secret_default, target_scope,
            )

        # 校验与试构通过后再写盘；双文件写入若第二步失败则回滚第一步，避免留下半写状态
        should_save_settings = persist_settings or bool(reverted_deep)
        if persist_secret or should_save_settings:
            with configuration_lock(SECRET_FILE):
                if persist_secret:
                    save_config(target_config, settings=self.settings)
                if should_save_settings:
                    try:
                        save(candidate_settings)
                    except Exception as exc:
                        if persist_secret:
                            try:
                                save_config(self.config, settings=self.settings)
                            except Exception as rollback_exc:
                                raise PartialConfigSaveError(
                                    f"{SECRET_FILE} 已写入，但写入 {CONFIG_FILE} 失败（{exc}）"
                                    f"且回滚 {SECRET_FILE} 失败（{rollback_exc}）；请检查配置文件"
                                ) from exc
                            raise RuntimeError(
                                f"写入 {CONFIG_FILE} 失败（{exc}），已自动回滚 {SECRET_FILE}；配置未保存"
                            ) from exc
                        raise

        # 落盘成功后原子交换内存字段
        if gov_changed:
            self.settings.set_governance(effective_gov)
        if config is not None:
            self.config = target_config
        if target_catalog is not self.catalog:
            self.catalog = target_catalog
        if should_rebuild and new_main is not None and candidate_runnable is not None:
            self._swap_runtime_target(new_main, candidate_runnable)

        return _RuntimeCommitResult(
            governance=effective_gov,
            catalog=target_catalog,
            main_target=new_main,
            rebuilt=should_rebuild,
            reverted_deep=reverted_deep,
        )

    def set_model_table(self, table_name: str, *, persist: bool = True) -> ResolvedTarget:
        """将主对话切换到指定 LLM 档位表：先校验与试构，通过后再写盘。"""
        gov = self.settings.governance()
        target = self.model_binding().table(table_name, role_id=ROLE_CHAT)
        candidate_gov = gov.with_role(ROLE_CHAT, RoleBinding.for_table(table_name)) if persist else gov
        candidate_settings = self.settings.with_governance(candidate_gov) if persist else self.settings
        candidate_runnable = self._build_runnable_for(
            self.catalog, candidate_settings, target, self.secret_default_ref(), self.scope(),
        )
        if persist:
            save(candidate_settings)
            self.settings.set_governance(candidate_gov)
        self._swap_runtime_target(target, candidate_runnable)
        return target

    def set_model(
        self,
        provider: str,
        model_id: str,
        *,
        persist: bool = True,
        thinking: str = THINKING_DEFAULT,
    ) -> ResolvedTarget:
        """将主对话切换到具体 LLM 模型：先校验与试构，通过后再持久化更新 chat 类型绑定。"""
        target = self.model_binding().direct(
            TableEntry(provider, model_id, thinking), MODEL_KIND_LLM, role_id=ROLE_CHAT,
        )
        gov = self.settings.governance()
        candidate_gov = gov.with_role(ROLE_CHAT, RoleBinding.for_entry(target.primary)) if persist else gov
        candidate_settings = self.settings.with_governance(candidate_gov) if persist else self.settings
        candidate_runnable = self._build_runnable_for(
            self.catalog, candidate_settings, target, self.secret_default_ref(), self.scope(),
        )
        if persist:
            save(candidate_settings)
            self.settings.set_governance(candidate_gov)
        self._swap_runtime_target(target, candidate_runnable)
        return target

    def apply_governance(self, new_gov: ModelGovernance) -> Dict[str, Any]:
        """保存第 2/3 层模型治理变更：保存前试构受影响消费端，失败绝不落盘。"""
        old_gov = self.settings.governance()
        committed = self._commit_runtime_change(
            governance=new_gov,
            rebuild_catalog=False,
            need_rebuild=None,
            persist_secret=False,
            persist_settings=True,
        )
        effective_gov = committed.governance
        assert committed.main_target is not None
        new_main = committed.main_target

        restart_roles: List[str] = []
        immediate_roles: List[str] = []
        for spec in ROLE_SPECS:
            if spec.id == ROLE_CHAT:
                continue
            if old_gov.role(spec.id) == effective_gov.role(spec.id) and old_gov.tables == effective_gov.tables:
                continue
            if spec.id == ROLE_MEMORY:
                if isinstance(self.memory, MemoryHost):
                    restart_roles.append(spec.id)
            elif spec.apply == "restart":
                restart_roles.append(spec.id)
            elif spec.apply == "immediate":
                immediate_roles.append(spec.id)

        warnings = list(new_main.warnings) + list(audit_target(new_main, self.catalog))
        return {
            "rebuilt": committed.rebuilt,
            "reverted_deep": committed.reverted_deep,
            "restart_roles": tuple(dict.fromkeys(restart_roles)),
            "immediate_roles": tuple(dict.fromkeys(immediate_roles)),
            "warnings": tuple(dict.fromkeys(warnings)),
            "main_target": new_main,
        }

    def cycle_model(self, step: int) -> Optional[ModelRef]:
        """在可切换范围里前后移动；范围不足两个时返回 None。"""
        refs = list(self.scope())
        if len(refs) < 2:
            return None
        try:
            index = refs.index(self.model_ref)
        except ValueError:
            index = 0
        return refs[(index + step) % len(refs)]

    def apply_config(self, config: Dict, *, persist_secret: bool = False) -> Tuple[str, ...]:
        """渠道编辑后先试构再写盘：失败不改现有配置；删渠道致在用 deep 全失效时自动安全退回 default。"""
        committed = self._commit_runtime_change(
            config=config,
            rebuild_catalog=True,
            need_rebuild=True,
            persist_secret=persist_secret,
            persist_settings=False,
        )
        assert committed.main_target is not None
        new_main = committed.main_target

        notes: List[str] = []
        if committed.reverted_deep:
            notes.append(
                f"模型表 deep 已无有效模型，已将 {', '.join(committed.reverted_deep)} 自动退回 default 表"
            )
        notes.extend(new_main.warnings)
        notes.extend(audit_target(new_main, committed.catalog))
        return tuple(dict.fromkeys(notes))

    def apply_settings(self, *, rebuild: bool = True) -> None:
        """配置改完：先试构（若需重建），再落盘；重建路径下在用 deep 失效时与治理变更一致安全退回 default。"""
        self._commit_runtime_change(
            rebuild_catalog=rebuild,
            need_rebuild=rebuild,
            persist_secret=False,
            persist_settings=True,
        )

    def reload_catalog(self) -> None:
        """能力字典刷新后重建目录与执行体：窗口与图片能力都可能变了。"""
        self.catalog = from_config(self.config, self.settings, capabilities.load_cache(MODEL_CATALOG_CACHE))
        self.rebuild_runnable()
