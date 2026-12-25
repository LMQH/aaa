"""模型绑定入口：把治理快照（或实时读取函数）、渠道目录与 secret 默认模型合成一个 deep module。

调用者只问「这个模型类型 / 清单表 / 条目当前对应什么目标、实例怎么造」，
不再各自拼 `resolve_role` / `resolve_table` / `build_entry` 与测试替身兼容分支。
"""

from __future__ import annotations

from typing import Any, Callable, List, Optional, Union

from agno.models.base import Model

from .catalog import ModelRef
from .governance import (
    SERVICE_AGENT,
    ModelGovernance,
    ResolvedTarget,
    TableEntry,
    default_governance,
    resolve_direct,
    resolve_role,
    resolve_table,
)
from .provider import MODEL_KIND_LLM

GovernanceSource = Union[ModelGovernance, Callable[[], ModelGovernance]]


def build_entry_model(catalog: Any, entry: TableEntry, *, http_mode: str = "sync") -> Model:
    """造出条目对应的模型实例；兼容只实现 `build(provider, model_id)` 的替身目录。"""
    builder = getattr(catalog, "build_entry", None)
    if callable(builder):
        if http_mode != "sync":
            try:
                return builder(entry, http_mode=http_mode)
            except TypeError:
                pass
        return builder(entry)
    if http_mode != "sync":
        try:
            return catalog.build(entry.provider, entry.model_id, http_mode=http_mode)
        except TypeError:
            pass
    return catalog.build(entry.provider, entry.model_id)


class ModelBinder:
    """角色 / 清单表 / 直绑条目 → 解析目标与已构造模型实例的唯一入口。

    `governance` 可传快照或取值函数：值班对象在运行中被替换后，下一次解析读到新值。
    """

    def __init__(
        self,
        catalog: Any,
        governance: Optional[GovernanceSource] = None,
        secret_default_ref: Optional[ModelRef] = None,
    ) -> None:
        self.catalog = catalog
        self._governance = governance
        self.secret_default_ref = secret_default_ref

    def current_governance(self) -> Optional[ModelGovernance]:
        if callable(self._governance):
            return self._governance()
        return self._governance

    def effective_governance(self) -> ModelGovernance:
        return self.current_governance() or default_governance()

    def role(self, role_id: str) -> ResolvedTarget:
        """按第 3 层模型类型解析最终执行目标（含表回落与直绑失效回落）。"""
        return resolve_role(role_id, self.effective_governance(), self.catalog, self.secret_default_ref)

    def table(
        self,
        table_name: str,
        *,
        service_type: str = SERVICE_AGENT,
        role_id: Optional[str] = None,
    ) -> ResolvedTarget:
        return resolve_table(
            table_name,
            self.effective_governance(),
            self.catalog,
            self.secret_default_ref,
            service_type=service_type,
            role_id=role_id,
        )

    def direct(
        self,
        entry: TableEntry,
        kind: str = MODEL_KIND_LLM,
        *,
        service_type: str = SERVICE_AGENT,
        role_id: Optional[str] = None,
    ) -> ResolvedTarget:
        """校验并解析直绑具体模型条目（无表内 fallback）。"""
        return resolve_direct(entry, kind, service_type, self.catalog, role_id=role_id)

    def unpinned(
        self,
        entry: TableEntry,
        *,
        role_id: Optional[str] = None,
        kind: str = MODEL_KIND_LLM,
        service_type: str = SERVICE_AGENT,
    ) -> ResolvedTarget:
        """已由调用方选定的条目，不经过表与目录二次校验的目标。"""
        return ResolvedTarget(
            role_id=role_id,
            kind=kind,
            service_type=service_type,
            requested_table=None,
            effective_table=None,
            primary=entry,
            fallbacks=(),
        )

    def build_entry(self, entry: TableEntry, *, http_mode: str = "sync") -> Model:
        return build_entry_model(self.catalog, entry, http_mode=http_mode)

    def build(self, target: ResolvedTarget, *, http_mode: str = "sync") -> Model:
        """构造目标的主模型实例（同 `build_entry(target.primary)`）。"""
        return build_entry_model(self.catalog, target.primary, http_mode=http_mode)

    def build_fallbacks(self, target: ResolvedTarget, *, http_mode: str = "sync") -> List[Model]:
        return [build_entry_model(self.catalog, entry, http_mode=http_mode) for entry in target.fallbacks]
