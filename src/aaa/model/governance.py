"""四层模型治理内核：清单表、模型类型、种类强约束与单向解析。

层级严格单向：任务消费（代码写死） → 模型类型 → 模型清单表或具体模型 → 模型条目 → Provider。
本模块不 import `config`、`runtime` 或 `cli`，保持 `model` 层零包内上行依赖。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .provider import MODEL_KIND_EMBEDDING, MODEL_KIND_LLM, MODEL_KINDS

# 第 2 层：固定清单表名与所属种类
CHAT_TABLE_FAST = "fast"
CHAT_TABLE_DEFAULT = "default"
CHAT_TABLE_DEEP = "deep"
CHAT_TABLES: Tuple[str, ...] = (CHAT_TABLE_FAST, CHAT_TABLE_DEFAULT, CHAT_TABLE_DEEP)

EMBED_TABLE_DEFAULT = "embedding"
EMBED_TABLES: Tuple[str, ...] = (EMBED_TABLE_DEFAULT,)

TABLE_KINDS: Dict[str, str] = {
    CHAT_TABLE_FAST: MODEL_KIND_LLM,
    CHAT_TABLE_DEFAULT: MODEL_KIND_LLM,
    CHAT_TABLE_DEEP: MODEL_KIND_LLM,
    EMBED_TABLE_DEFAULT: MODEL_KIND_EMBEDDING,
}
TABLE_NAMES: Tuple[str, ...] = (*CHAT_TABLES, *EMBED_TABLES)

# 第 3 层：服务类型与思考强度统一档位
SERVICE_AGENT = "agent"
SERVICE_AI = "ai_service"
SERVICE_TYPES: Tuple[str, ...] = (SERVICE_AGENT, SERVICE_AI)

THINKING_DEFAULT = "default"
THINKING_LEVELS: Tuple[str, ...] = (
    "default",
    "off",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
)


@dataclass(frozen=True)
class RoleSpec:
    """一个模块角色的静态规格：服务类型、所需模型种类、默认表与生效时机。"""

    id: str
    label: str
    service_type: str
    kind: str
    default_table: str
    apply: str


ROLE_CHAT = "chat"
ROLE_MAIN = ROLE_CHAT  # 兼容旧常量名；对外模型类型标识已由 main 更名为 chat
ROLE_MEMORY = "memory"
ROLE_TINY = "tiny"
ROLE_JUDGE = "judge"
ROLE_KNOWLEDGE_EMBED = "knowledge_embed"
ROLE_MEMORY_EMBED = "memory_embed"

ROLE_SPECS: Tuple[RoleSpec, ...] = (
    RoleSpec(ROLE_CHAT, "对话模型", SERVICE_AGENT, MODEL_KIND_LLM, CHAT_TABLE_DEFAULT, "runtime"),
    RoleSpec(ROLE_MEMORY, "记忆抽取/蒸馏", SERVICE_AI, MODEL_KIND_LLM, CHAT_TABLE_FAST, "runtime"),
    RoleSpec(ROLE_TINY, "标题等轻任务", SERVICE_AI, MODEL_KIND_LLM, CHAT_TABLE_FAST, "immediate"),
    RoleSpec(ROLE_JUDGE, "目标判定", SERVICE_AI, MODEL_KIND_LLM, CHAT_TABLE_FAST, "immediate"),
    RoleSpec(
        ROLE_KNOWLEDGE_EMBED,
        "知识库向量化",
        SERVICE_AI,
        MODEL_KIND_EMBEDDING,
        EMBED_TABLE_DEFAULT,
        "restart",
    ),
    RoleSpec(
        ROLE_MEMORY_EMBED,
        "记忆向量化",
        SERVICE_AI,
        MODEL_KIND_EMBEDDING,
        EMBED_TABLE_DEFAULT,
        "restart",
    ),
)
ROLE_BY_ID: Dict[str, RoleSpec] = {spec.id: spec for spec in ROLE_SPECS}
ROLE_IDS: Tuple[str, ...] = tuple(spec.id for spec in ROLE_SPECS)


class ModelTargetUnavailableError(ValueError):
    """目标表或角色当前没有可用模型；消息直接面向用户。"""


@dataclass(frozen=True)
class TableEntry:
    """清单表或直绑引用中的单条模型配置。"""

    provider: str
    model_id: str
    thinking: str = THINKING_DEFAULT

    def __post_init__(self) -> None:
        if self.thinking not in THINKING_LEVELS:
            raise ValueError(f"非法思考档位：{self.thinking}")

    @property
    def display(self) -> str:
        return f"{self.provider}/{self.model_id}"


@dataclass(frozen=True)
class ModelTable:
    """第 2 层：按种类隔离的有序模型清单表。"""

    name: str
    kind: str
    entries: Tuple[TableEntry, ...] = ()


@dataclass(frozen=True)
class RoleBinding:
    """第 3 层：角色绑定值，严格二选一（绑表或直绑具体模型条目）。"""

    table: Optional[str] = None
    direct: Optional[TableEntry] = None

    def __post_init__(self) -> None:
        if (self.table is None) == (self.direct is None):
            raise ValueError("RoleBinding 必须且只能设置 table 或 direct 之一")

    @classmethod
    def for_table(cls, table_name: str) -> "RoleBinding":
        return cls(table=table_name)

    @classmethod
    def for_entry(cls, entry: TableEntry) -> "RoleBinding":
        return cls(direct=entry)


@dataclass(frozen=True)
class ModelGovernance:
    """完整的第 2 + 3 层治理快照（不可变值对象）。"""

    tables: Mapping[str, ModelTable]
    roles: Mapping[str, RoleBinding]

    def table(self, name: str) -> ModelTable:
        if name not in TABLE_KINDS:
            raise ValueError(f"未知模型表：{name}")
        return self.tables.get(name) or ModelTable(name=name, kind=TABLE_KINDS[name], entries=())

    def role(self, role_id: str) -> RoleBinding:
        spec = ROLE_BY_ID.get(role_id)
        if spec is None:
            raise ValueError(f"未知模型类型：{role_id}")
        return self.roles.get(role_id) or RoleBinding.for_table(spec.default_table)

    def with_table(self, name: str, entries: Sequence[TableEntry]) -> "ModelGovernance":
        if name not in TABLE_KINDS:
            raise ValueError(f"未知模型表：{name}")
        kind = TABLE_KINDS[name]
        normalized: List[TableEntry] = []
        for entry in entries:
            thinking = THINKING_DEFAULT if kind == MODEL_KIND_EMBEDDING else entry.thinking
            normalized.append(TableEntry(entry.provider, entry.model_id, thinking))
        new_tables = dict(self.tables)
        new_tables[name] = ModelTable(name=name, kind=kind, entries=tuple(normalized))
        return ModelGovernance(tables=new_tables, roles=dict(self.roles))

    def with_role(self, role_id: str, binding: RoleBinding) -> "ModelGovernance":
        spec = ROLE_BY_ID.get(role_id)
        if spec is None:
            raise ValueError(f"未知模型类型：{role_id}")
        if binding.table is not None:
            table_kind = TABLE_KINDS.get(binding.table)
            if table_kind is None:
                raise ValueError(f"未知模型表：{binding.table}")
            if table_kind != spec.kind:
                raise ValueError(
                    f"模型类型 {role_id} 需要 {spec.kind} 模型，不能绑定 {table_kind} 表 {binding.table}"
                )
        elif binding.direct is not None and spec.kind == MODEL_KIND_EMBEDDING:
            binding = RoleBinding.for_entry(
                TableEntry(binding.direct.provider, binding.direct.model_id, THINKING_DEFAULT)
            )
        new_roles = dict(self.roles)
        new_roles[role_id] = binding
        return ModelGovernance(tables=dict(self.tables), roles=new_roles)

    def revert_deep_bindings(self) -> Tuple["ModelGovernance", Tuple[str, ...]]:
        """把所有指向 deep 表的角色安全退回 default 表（清空或删渠道失效时保证正常运行）。"""
        changed: List[str] = []
        new_roles = dict(self.roles)
        for spec in ROLE_SPECS:
            if spec.kind != MODEL_KIND_LLM:
                continue
            binding = self.role(spec.id)
            if binding.table == CHAT_TABLE_DEEP:
                new_roles[spec.id] = RoleBinding.for_table(CHAT_TABLE_DEFAULT)
                changed.append(spec.id)
        if not changed:
            return self, ()
        return ModelGovernance(tables=dict(self.tables), roles=new_roles), tuple(changed)

    def is_default(self) -> bool:
        for name in TABLE_NAMES:
            if self.table(name).entries:
                return False
        for spec in ROLE_SPECS:
            binding = self.role(spec.id)
            if binding.table != spec.default_table or binding.direct is not None:
                return False
        return True


def default_governance() -> ModelGovernance:
    """默认治理状态：四张空表 + 六个模型类型指向各自默认表。"""
    tables = {name: ModelTable(name=name, kind=TABLE_KINDS[name], entries=()) for name in TABLE_NAMES}
    roles = {spec.id: RoleBinding.for_table(spec.default_table) for spec in ROLE_SPECS}
    return ModelGovernance(tables=tables, roles=roles)


def parse_governance(
    raw_tables: Any,
    raw_roles: Any,
) -> Tuple[ModelGovernance, List[str]]:
    """从 TOML 原始映射解析治理配置；非法项忽略或回落默认并记录告警，绝不阻断启动。"""
    warnings: List[str] = []
    gov = default_governance()

    if raw_tables is not None:
        if not isinstance(raw_tables, dict):
            warnings.append("model_tables 必须是表映射，已忽略")
        else:
            for name, items in raw_tables.items():
                if name not in TABLE_KINDS:
                    warnings.append(f"未知模型表已忽略：model_tables.{name}")
                    continue
                if not isinstance(items, list):
                    warnings.append(f"model_tables.{name} 必须是模型条目列表，已忽略")
                    continue
                kind = TABLE_KINDS[name]
                parsed: List[TableEntry] = []
                for idx, raw_item in enumerate(items, start=1):
                    entry = _parse_entry(raw_item, kind, f"model_tables.{name}[{idx}]", warnings)
                    if entry is not None:
                        parsed.append(entry)
                gov = gov.with_table(name, parsed)

    if raw_roles is not None:
        if not isinstance(raw_roles, dict):
            warnings.append("model_types 必须是模型类型映射，已忽略")
        else:
            for role_id, raw_val in raw_roles.items():
                # 旧配置键 main 迁移为 chat；旧节名 model_roles 也按模型类型读取。
                if role_id == "main":
                    role_id = ROLE_CHAT
                if role_id == "subagent":
                    warnings.append(
                        "model_types.subagent 已移除：委派默认使用 chat 模型类型，"
                        "请改用 Agent 角色或委派定义的 model 指定模型"
                    )
                    continue
                spec = ROLE_BY_ID.get(role_id)
                if spec is None:
                    warnings.append(f"未知模型类型已忽略：model_types.{role_id}")
                    continue
                if isinstance(raw_val, str):
                    table_name = raw_val.strip()
                    table_kind = TABLE_KINDS.get(table_name)
                    if table_kind is None:
                        warnings.append(
                            f"model_types.{role_id} 引用了未知表 {table_name!r}，已回落 {spec.default_table}"
                        )
                        continue
                    if table_kind != spec.kind:
                        warnings.append(
                            f"model_types.{role_id} 需要 {spec.kind} 模型，不能绑定 {table_kind} 表 {table_name}，已回落 {spec.default_table}"
                        )
                        continue
                    gov = gov.with_role(role_id, RoleBinding.for_table(table_name))
                elif isinstance(raw_val, dict):
                    entry = _parse_entry(raw_val, spec.kind, f"model_types.{role_id}", warnings)
                    if entry is not None:
                        gov = gov.with_role(role_id, RoleBinding.for_entry(entry))
                    else:
                        warnings.append(f"model_types.{role_id} 配置无效，已回落 {spec.default_table}")
                else:
                    warnings.append(
                        f"model_types.{role_id} 必须是表名或模型条目，已回落 {spec.default_table}"
                    )

    return gov, warnings


def _parse_entry(
    raw: Any,
    kind: str,
    location: str,
    warnings: List[str],
) -> Optional[TableEntry]:
    if not isinstance(raw, dict):
        warnings.append(f"{location} 必须是模型条目映射，已跳过")
        return None
    provider = raw.get("provider")
    model_id = raw.get("model")
    if not isinstance(provider, str) or not provider.strip() or not isinstance(model_id, str) or not model_id.strip():
        warnings.append(f"{location} 缺少有效的 provider 或 model，已跳过")
        return None
    raw_thinking = raw.get("thinking", THINKING_DEFAULT)
    if kind == MODEL_KIND_EMBEDDING:
        thinking = THINKING_DEFAULT
        if raw_thinking not in (None, "", THINKING_DEFAULT):
            warnings.append(f"{location} 为嵌入模型，已忽略 thinking={raw_thinking!r}")
    else:
        if raw_thinking in (None, ""):
            thinking = THINKING_DEFAULT
        elif isinstance(raw_thinking, str) and raw_thinking.strip() in THINKING_LEVELS:
            thinking = raw_thinking.strip()
        else:
            warnings.append(
                f"{location} 的 thinking={raw_thinking!r} 非法，已回落 {THINKING_DEFAULT}"
            )
            thinking = THINKING_DEFAULT
    return TableEntry(provider=provider.strip(), model_id=model_id.strip(), thinking=thinking)


def serialize_governance(
    gov: ModelGovernance,
) -> Tuple[Dict[str, List[Dict[str, str]]], Dict[str, Any]]:
    """序列化为 TOML 落盘字典：仅输出非空表；thinking 为 default 时省略。"""
    tables_out: Dict[str, List[Dict[str, str]]] = {}
    for name in TABLE_NAMES:
        entries = gov.table(name).entries
        if not entries:
            continue
        rows: List[Dict[str, str]] = []
        for entry in entries:
            row = {"provider": entry.provider, "model": entry.model_id}
            if TABLE_KINDS[name] == MODEL_KIND_LLM and entry.thinking != THINKING_DEFAULT:
                row["thinking"] = entry.thinking
            rows.append(row)
        tables_out[name] = rows

    roles_out: Dict[str, Any] = {}
    for spec in ROLE_SPECS:
        binding = gov.role(spec.id)
        if binding.table is not None:
            roles_out[spec.id] = binding.table
        elif binding.direct is not None:
            row = {"provider": binding.direct.provider, "model": binding.direct.model_id}
            if spec.kind == MODEL_KIND_LLM and binding.direct.thinking != THINKING_DEFAULT:
                row["thinking"] = binding.direct.thinking
            roles_out[spec.id] = row
    return tables_out, roles_out


@dataclass(frozen=True)
class ResolvedTarget:
    """解析后的最终执行目标（单向解析终点）。"""

    role_id: Optional[str]
    kind: str
    service_type: str
    requested_table: Optional[str]
    effective_table: Optional[str]
    primary: TableEntry
    fallbacks: Tuple[TableEntry, ...] = ()
    warnings: Tuple[str, ...] = ()

    @property
    def signature(self) -> Tuple[Any, ...]:
        """用于比对消费端实际生效目标是否变化（覆盖间接表依赖）。"""
        return (self.effective_table, self.primary, self.fallbacks)


def _validate_entries(
    entries: Sequence[TableEntry],
    expected_kind: str,
    label: str,
    catalog: Any,
) -> Tuple[Tuple[TableEntry, ...], List[str]]:
    valid: List[TableEntry] = []
    warnings: List[str] = []
    seen = set()
    for entry in entries:
        key = (entry.provider, entry.model_id)
        if key in seen:
            warnings.append(f"{label} 中重复配置了 {entry.display}，已去重")
            continue
        try:
            _, model = catalog.require(entry.provider, entry.model_id)
        except ValueError:
            warnings.append(f"{label} 中的 {entry.display} 已失效（渠道或模型不存在），已跳过")
            continue
        actual_kind = getattr(model, "kind", MODEL_KIND_LLM) or MODEL_KIND_LLM
        if actual_kind != expected_kind:
            warnings.append(
                f"{label} 中的 {entry.display} 种类为 {actual_kind}（需要 {expected_kind}），已跳过"
            )
            continue
        seen.add(key)
        valid.append(entry)
    return tuple(valid), warnings


def resolve_direct(
    entry: TableEntry,
    kind: str,
    service_type: str,
    catalog: Any,
    *,
    role_id: Optional[str] = None,
) -> ResolvedTarget:
    """校验并解析直绑具体模型条目（无表内 fallback）。"""
    if kind not in MODEL_KINDS:
        raise ValueError(f"未知模型种类：{kind}")
    _, model = catalog.require(entry.provider, entry.model_id)
    actual_kind = getattr(model, "kind", MODEL_KIND_LLM) or MODEL_KIND_LLM
    if actual_kind != kind:
        raise ModelTargetUnavailableError(
            f"{entry.display} 是 {actual_kind} 模型，不能用于需要 {kind} 模型的场景。"
        )
    normalized = (
        TableEntry(entry.provider, entry.model_id, THINKING_DEFAULT)
        if kind == MODEL_KIND_EMBEDDING
        else entry
    )
    return ResolvedTarget(
        role_id=role_id,
        kind=kind,
        service_type=service_type,
        requested_table=None,
        effective_table=None,
        primary=normalized,
        fallbacks=(),
        warnings=(),
    )


def resolve_table(
    table_name: str,
    gov: ModelGovernance,
    catalog: Any,
    secret_default_ref: Optional[Any] = None,
    *,
    service_type: str = SERVICE_AGENT,
    role_id: Optional[str] = None,
) -> ResolvedTarget:
    """按第 2 层表解析最终执行目标：种类强校验 + 空表分表回落 + 服务类型决定 fallback。"""
    if table_name not in TABLE_KINDS:
        raise ValueError(f"未知模型表：{table_name}")
    kind = TABLE_KINDS[table_name]
    table = gov.table(table_name)
    valid, warnings = _validate_entries(table.entries, kind, f"模型表 {table_name}", catalog)

    if valid:
        allow_fallbacks = kind == MODEL_KIND_LLM and service_type == SERVICE_AGENT
        fallbacks = valid[1:] if allow_fallbacks else ()
        return ResolvedTarget(
            role_id=role_id,
            kind=kind,
            service_type=service_type,
            requested_table=table_name,
            effective_table=table_name,
            primary=valid[0],
            fallbacks=fallbacks,
            warnings=tuple(warnings),
        )

    # 整表为空或全部失效时的分表回落语义
    if table_name == CHAT_TABLE_DEFAULT:
        fallback_entry = _secret_default_entry(catalog, secret_default_ref)
        if fallback_entry is None:
            raise ModelTargetUnavailableError(
                "默认模型表 default 没有可用的 LLM 模型，请检查 secret.yaml 或运行 /provide。"
            )
        if table.entries:
            warnings.append(
                f"模型表 default 已无有效模型，已兜底回落至 {fallback_entry.display}"
            )
        return ResolvedTarget(
            role_id=role_id,
            kind=MODEL_KIND_LLM,
            service_type=service_type,
            requested_table=table_name,
            effective_table=CHAT_TABLE_DEFAULT,
            primary=fallback_entry,
            fallbacks=(),
            warnings=tuple(warnings),
        )

    if table_name == CHAT_TABLE_FAST:
        default_resolved = resolve_table(
            CHAT_TABLE_DEFAULT,
            gov,
            catalog,
            secret_default_ref,
            service_type=service_type,
            role_id=role_id,
        )
        merged_warnings = list(warnings)
        if table.entries:
            merged_warnings.append("模型表 fast 已无有效模型，已自动回落至 default 表")
        merged_warnings.extend(default_resolved.warnings)
        return ResolvedTarget(
            role_id=role_id,
            kind=MODEL_KIND_LLM,
            service_type=service_type,
            requested_table=CHAT_TABLE_FAST,
            effective_table=default_resolved.effective_table,
            primary=default_resolved.primary,
            fallbacks=default_resolved.fallbacks,
            warnings=tuple(merged_warnings),
        )

    if table_name == CHAT_TABLE_DEEP:
        raise ModelTargetUnavailableError(
            "模型表 deep 未配置有效模型，请运行 /model list 配置 deep 表。"
        )

    raise ModelTargetUnavailableError(
        "模型表 embedding 未配置有效嵌入模型，请先经 /provide 接入嵌入模型并在 /model list 中配置 embedding 表。"
    )


def _secret_default_entry(catalog: Any, secret_default_ref: Optional[Any]) -> Optional[TableEntry]:
    if secret_default_ref is not None:
        provider = getattr(secret_default_ref, "provider", None)
        model_id = getattr(secret_default_ref, "model_id", None)
        if provider and model_id:
            if not callable(getattr(catalog, "require", None)):
                return TableEntry(provider, model_id, THINKING_DEFAULT)
            try:
                _, model = catalog.require(provider, model_id)
                if (getattr(model, "kind", MODEL_KIND_LLM) or MODEL_KIND_LLM) == MODEL_KIND_LLM:
                    return TableEntry(provider, model_id, THINKING_DEFAULT)
            except ValueError:
                pass
    llm_refs = catalog.refs(kind=MODEL_KIND_LLM) if hasattr(catalog, "refs") else ()
    if llm_refs:
        first = llm_refs[0]
        return TableEntry(first.provider, first.model_id, THINKING_DEFAULT)
    return None


def resolve_role(
    role_id: str,
    gov: ModelGovernance,
    catalog: Any,
    secret_default_ref: Optional[Any] = None,
) -> ResolvedTarget:
    """按第 3 层角色解析最终执行目标：绑表走表解析，直绑失效回落默认表并告警。"""
    spec = ROLE_BY_ID.get(role_id)
    if spec is None:
        raise ValueError(f"未知模型类型：{role_id}")
    binding = gov.role(role_id)
    if binding.table is not None:
        return resolve_table(
            binding.table,
            gov,
            catalog,
            secret_default_ref,
            service_type=spec.service_type,
            role_id=role_id,
        )
    assert binding.direct is not None
    try:
        return resolve_direct(
            binding.direct,
            spec.kind,
            spec.service_type,
            catalog,
            role_id=role_id,
        )
    except (ValueError, ModelTargetUnavailableError) as exc:
        fallback = resolve_table(
            spec.default_table,
            gov,
            catalog,
            secret_default_ref,
            service_type=spec.service_type,
            role_id=role_id,
        )
        warn = (
            f"模型类型 {role_id} 直绑模型 {binding.direct.display} 不可用（{exc}），"
            f"已回落至 {spec.default_table} 表"
        )
        return ResolvedTarget(
            role_id=role_id,
            kind=fallback.kind,
            service_type=fallback.service_type,
            requested_table=fallback.requested_table,
            effective_table=fallback.effective_table,
            primary=fallback.primary,
            fallbacks=fallback.fallbacks,
            warnings=(warn, *fallback.warnings),
        )


def audit_target(resolved: ResolvedTarget, catalog: Any) -> Tuple[str, ...]:
    """主备能力差与跨渠道同名模型审计：只产可见告警，绝不阉割主模型能力。"""
    if not resolved.fallbacks:
        return ()
    warnings: List[str] = []
    primary = resolved.primary
    label = f"表 {resolved.effective_table}" if resolved.effective_table else f"模型类型 {resolved.role_id or ROLE_CHAT}"

    primary_vision = catalog.vision(primary.provider, primary.model_id) if hasattr(catalog, "vision") else None
    primary_window = catalog.window(primary.provider, primary.model_id) if hasattr(catalog, "window") else 0

    seen_model_ids: Dict[str, str] = {primary.model_id: primary.provider}
    reported_ambiguous = set()
    for fb in resolved.fallbacks:
        if primary_vision is True:
            fb_vision = catalog.vision(fb.provider, fb.model_id) if hasattr(catalog, "vision") else None
            if fb_vision is not True:
                warnings.append(
                    f"{label} 的候选 {fb.display} 不支持看图，触发降级时带图请求可能失败"
                )
        if primary_window > 0 and hasattr(catalog, "window"):
            fb_window = catalog.window(fb.provider, fb.model_id)
            if fb_window > 0 and fb_window < primary_window:
                warnings.append(
                    f"{label} 的候选 {fb.display} 上下文窗口（{fb_window}）小于主模型（{primary_window}），触发降级时可能超窗"
                )
        prev_provider = seen_model_ids.get(fb.model_id)
        if prev_provider is not None and prev_provider != fb.provider and fb.model_id not in reported_ambiguous:
            reported_ambiguous.add(fb.model_id)
            warnings.append(
                f"{label} 跨渠道存在同名模型 {fb.model_id}（{prev_provider} / {fb.provider}），降级触发时账本将按未知渠道记为未定价"
            )
        else:
            seen_model_ids[fb.model_id] = fb.provider
    return tuple(warnings)


def merge_model_channels(model_channels: Dict[str, Optional[str]], target: ResolvedTarget) -> None:
    """把一个模型表 `[primary, *fallbacks]` 并入 `model_id -> 渠道`；跨渠道同名记 `None`（歧义）。"""
    for entry in (target.primary, *target.fallbacks):
        if entry.model_id not in model_channels:
            model_channels[entry.model_id] = entry.provider
        elif model_channels[entry.model_id] != entry.provider:
            model_channels[entry.model_id] = None


def build_channel_attribution(
    main_target: ResolvedTarget,
    memory_target: Optional[ResolvedTarget] = None,
) -> Dict[str, Any]:
    """构造写入 Agno run metadata 的精确渠道归因字典（守住「未知不猜」）。

    - `channel`：主对话主模型渠道（向后兼容键）；
    - `role_channels`：按 Agno metrics `model_type` 分角色记录独立渠道（如 `memory_model`）；
    - `model_channels`：主表 `[primary, *fallbacks]` 的 `model_id -> provider | None`；
      若两个不同渠道存在同名 `model_id`，显式写入 `None` 标记歧义，账本据此记为未定价。
    """
    role_channels: Dict[str, str] = {"model": main_target.primary.provider}
    if memory_target is not None:
        role_channels["memory_model"] = memory_target.primary.provider

    model_channels: Dict[str, Optional[str]] = {}
    merge_model_channels(model_channels, main_target)

    return {
        "channel": main_target.primary.provider,
        "role_channels": role_channels,
        "model_channels": model_channels,
    }


def table_names_for_kind(kind: str) -> Tuple[str, ...]:
    return tuple(name for name in TABLE_NAMES if TABLE_KINDS[name] == kind)


def roles_by_group() -> Tuple[Tuple[str, Tuple[RoleSpec, ...]], ...]:
    """供 `/model types` 按服务类型与种类分组展示的稳定顺序。"""
    return (
        ("Agent · LLM", tuple(s for s in ROLE_SPECS if s.service_type == SERVICE_AGENT and s.kind == MODEL_KIND_LLM)),
        ("AI 服务 · LLM", tuple(s for s in ROLE_SPECS if s.service_type == SERVICE_AI and s.kind == MODEL_KIND_LLM)),
        (
            "AI 服务 · embedding",
            tuple(s for s in ROLE_SPECS if s.service_type == SERVICE_AI and s.kind == MODEL_KIND_EMBEDDING),
        ),
    )


def effective_table_is_available(
    table_name: str,
    gov: ModelGovernance,
    catalog: Any,
    secret_default_ref: Optional[Any] = None,
) -> bool:
    try:
        resolve_table(table_name, gov, catalog, secret_default_ref)
        return True
    except (ModelTargetUnavailableError, ValueError):
        return False


def iter_table_entries(gov: ModelGovernance, table_name: str) -> Iterable[TableEntry]:
    return gov.table(table_name).entries
