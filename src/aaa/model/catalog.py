"""Catalog：渠道目录、可切换范围与模型引用解析。

引用形式统一为 `provider/model_id`；解析顺序是整串精确、已知渠道 id 最长前缀、
裸 id 唯一匹配。多渠道出现同名模型时必须返回候选而不是取第一个。

配置在构造时绑定（窗口默认值、fallback 上限、模型超时），因此换配置要重建
Catalog——与「换模型即重建 Agent」同一条纪律。
"""

from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Dict, Iterable, List, Optional, Tuple, Union

from agno.models.base import Model

from . import capabilities
from .governance import THINKING_DEFAULT, THINKING_LEVELS, TableEntry
from .provider import (
    DEFAULT_API,
    MODEL_KIND_LLM,
    Channel,
    ChannelModel,
    Cost,
    SettingsLike,
    build_model,
    build_title_model,
    parse_cost,
)


@dataclass(frozen=True)
class ModelRef:
    """模型身份：渠道 + 模型 id。切换、显示、落盘都用这一对。"""

    provider: str
    model_id: str

    @property
    def display(self) -> str:
        return f"{self.provider}/{self.model_id}"


@dataclass(frozen=True)
class Resolved:
    ref: ModelRef


@dataclass(frozen=True)
class Ambiguous:
    text: str
    candidates: Tuple[ModelRef, ...]


@dataclass(frozen=True)
class NotFound:
    text: str


Resolution = Union[Resolved, Ambiguous, NotFound]


def from_config(config: Dict, settings: SettingsLike, directory: Optional[dict] = None) -> "Catalog":
    """把归一后的配置转成渠道对象；字段缺失由 config 层负责拦截。

    `directory` 是刷新后的能力字典；省略时只用随包快照。
    """
    channels: Dict[str, Channel] = {}
    for provider_id, raw in (config.get("providers") or {}).items():
        channels[provider_id] = Channel(
            id=provider_id,
            name=raw.get("name"),
            api=raw.get("api") or DEFAULT_API,
            base_url=raw["base_url"],
            api_key=raw["api_key"],
            models=tuple(
                ChannelModel(
                    id=item["id"],
                    api=item.get("api"),
                    context_window=int(item.get("context_window") or 0),
                    max_tokens=item.get("max_tokens"),
                    cost=parse_cost(item.get("cost")),
                    vision=item.get("vision"),
                    max_images=item.get("max_images"),
                    kind=item.get("kind") or MODEL_KIND_LLM,
                    dimensions=item.get("dimensions"),
                )
                for item in raw.get("models") or []
            ),
        )
    return Catalog(channels, settings, directory)


class Catalog:
    """渠道目录：查询、构造模型、解析引用。渠道只在这里被枚举。"""

    def __init__(self, channels: Dict[str, Channel], settings: SettingsLike, directory: Optional[dict] = None) -> None:
        self._channels = dict(channels)
        self._settings = settings
        self._directory = directory
        self._fallback_cache: Optional[Dict[str, dict]] = None

    def channels(self) -> Tuple[Channel, ...]:
        return tuple(self._channels.values())

    def channel(self, provider: str) -> Optional[Channel]:
        return self._channels.get(provider)

    def cost(self, provider: Optional[str], model_id: str):
        """按 (渠道, 模型) 取价目：声明优先，其次能力字典，都没有返回 None。"""
        if not provider:
            return None
        channel = self._channels.get(provider)
        if channel is None:
            return None
        model = channel.find(model_id)
        if model is None:
            return None
        if model.cost is not None:
            return model.cost
        entry = self.entry(provider, model_id)
        if entry is None or entry.price is None:
            return None
        input_price, output_price, cache_read, cache_write = entry.price
        return Cost(input=input_price, output=output_price, cache_read=cache_read, cache_write=cache_write)

    def entry(self, provider: str, model_id: str):
        """能力字典里的条目：刷新缓存优先，其次随包快照；没有返回 None。"""
        return capabilities.lookup(provider, model_id, cache=self._directory)

    def vision(self, provider: str, model_id: str) -> Optional[bool]:
        """能否看图：用户声明优先，其次字典；都没有返回 None（未知）。"""
        model = self.require(provider, model_id)[1]
        if model.vision is not None:
            return model.vision
        entry = self.entry(provider, model_id)
        return entry.vision if entry is not None else None

    def max_images(self, provider: str, model_id: str) -> int:
        """单次请求的图片张数预算：声明优先，其次全局配置。"""
        model = self.require(provider, model_id)[1]
        if model.max_images is not None:
            return int(model.max_images)
        return int(self._settings.get("images.max_per_request"))

    def window(self, provider: str, model_id: str) -> int:
        model = self.require(provider, model_id)[1]
        if model.context_window > 0:
            return model.context_window
        entry = self.entry(provider, model_id)
        if entry is not None and entry.context:
            return entry.context
        return int(self._settings.get("model.default_context_window"))

    def max_tokens(self, provider: str, model_id: str) -> Optional[int]:
        model = self.require(provider, model_id)[1]
        if model.max_tokens:
            return int(model.max_tokens)
        entry = self.entry(provider, model_id)
        if entry is not None and entry.output:
            return entry.output
        return None

    def intelligence(self, provider: str, model_id: str) -> Optional[float]:
        """智能指数：当前渠道优先，其次按裸模型 id 跨渠道取唯一值。

        聚合渠道（如 tokenhub）不在 models.dev 目录里时，同一模型仍要显示同一个分数；
        裸 id 在全目录出现多个不同值时不猜。
        """
        entry = self.entry(provider, model_id)
        if entry is not None and entry.intelligence is not None:
            return entry.intelligence
        fallback = self._fallback(provider, model_id)
        return fallback.get("i") if fallback else None

    def throughput(self, provider: str, model_id: str) -> Optional[float]:
        """输出吞吐（tokens/s），口径与跨渠道兜底同智能指数。"""
        entry = self.entry(provider, model_id)
        if entry is not None and entry.throughput is not None:
            return entry.throughput
        fallback = self._fallback(provider, model_id)
        return fallback.get("t") if fallback else None

    def first_answer(self, provider: str, model_id: str) -> Optional[float]:
        """首答延迟（秒，含思考），口径与跨渠道兜底同智能指数。"""
        entry = self.entry(provider, model_id)
        if entry is not None and entry.first_answer is not None:
            return entry.first_answer
        fallback = self._fallback(provider, model_id)
        return fallback.get("l") if fallback else None

    def _fallback(self, provider: str, model_id: str) -> Optional[dict]:
        if self._fallback_cache is None:
            self._fallback_cache = capabilities.unique_models(self._directory)
        return self._fallback_cache.get(str(model_id).lower().split("/")[-1])

    def intel_meta(self) -> dict:
        """智能指数的版本与抓取日期，用于显示来源；没有返回空字典。"""
        return capabilities.meta(self._directory)

    def require(self, provider: str, model_id: str) -> Tuple[Channel, ChannelModel]:
        """取渠道与模型；不存在时抛 ValueError，由调用方转成提示。"""
        channel = self._channels.get(provider)
        if channel is None:
            raise ValueError(f"未知渠道：{provider}")
        model = channel.find(model_id)
        if model is None:
            raise ValueError(f"渠道 {provider} 没有模型：{model_id}")
        return channel, model

    def kind(self, provider: str, model_id: str) -> str:
        model = self.require(provider, model_id)[1]
        return model.kind or MODEL_KIND_LLM

    def dimensions(self, provider: str, model_id: str) -> Optional[int]:
        model = self.require(provider, model_id)[1]
        return model.dimensions

    def refs(self, kind: Optional[str] = None) -> Tuple[ModelRef, ...]:
        return tuple(
            ModelRef(channel.id, model.id)
            for channel in self._channels.values()
            for model in channel.models
            if kind is None or (model.kind or MODEL_KIND_LLM) == kind
        )

    def scope(self, patterns: Iterable[str], kind: Optional[str] = None) -> Tuple[ModelRef, ...]:
        """可切换范围：`enabled_models` 模式匹配；为空表示全部（按可选 kind 过滤）。

        模式同时匹配 `provider/model_id` 与裸 `model_id`。
        """
        refs = self.refs(kind=kind)
        patterns = [pattern for pattern in (patterns or []) if pattern]
        if not patterns:
            return refs
        selected: List[ModelRef] = []
        for ref in refs:
            if ref in selected:
                continue
            for pattern in patterns:
                lowered = pattern.lower()
                if fnmatchcase(ref.display.lower(), lowered) or fnmatchcase(ref.model_id.lower(), lowered):
                    selected.append(ref)
                    break
        return tuple(selected)

    def resolve(
        self,
        text: str,
        pool: Optional[Iterable[ModelRef]] = None,
        *,
        kind: Optional[str] = None,
    ) -> Resolution:
        """解析用户输入的引用；池子默认是全量渠道（按可选 kind 过滤）。"""
        text = (text or "").strip()
        if not text:
            return NotFound(text)
        if pool is not None:
            refs = tuple(
                ref for ref in pool
                if kind is None or self.kind(ref.provider, ref.model_id) == kind
            )
        else:
            refs = self.refs(kind=kind)
        lowered = text.lower()

        for ref in refs:
            if ref.display.lower() == lowered:
                return Resolved(ref)

        # 渠道 id 可能含 "/"，模型 id 也可能含 "/"，所以按已知渠道名做最长前缀匹配，
        # 而不是按第一个 "/" 切分。
        for provider in sorted({ref.provider for ref in refs}, key=len, reverse=True):
            prefix = provider.lower() + "/"
            if not lowered.startswith(prefix):
                continue
            model_id = text[len(prefix):]
            for ref in refs:
                if ref.provider == provider and ref.model_id == model_id:
                    return Resolved(ref)
            return NotFound(text)

        candidates = tuple(ref for ref in refs if ref.model_id == text)
        if len(candidates) == 1:
            return Resolved(candidates[0])
        if candidates:
            return Ambiguous(text, candidates)
        return NotFound(text)

    def build(
        self,
        provider: str,
        model_id: str,
        *,
        thinking: str = THINKING_DEFAULT,
        http_mode: str = "sync",
    ) -> Model:
        channel, model = self.require(provider, model_id)
        return build_model(
            channel,
            model,
            self._settings,
            max_tokens=self.max_tokens(provider, model_id),
            thinking=thinking,
            http_mode=http_mode,
        )

    def build_entry(self, entry: TableEntry, *, http_mode: str = "sync") -> Model:
        return self.build(entry.provider, entry.model_id, thinking=entry.thinking, http_mode=http_mode)

    def title_model(self, provider: str, model_id: str) -> Model:
        channel, model = self.require(provider, model_id)
        return build_title_model(channel, model)


def resolve_of(
    catalog,
    text: str,
    pool: Optional[Iterable[ModelRef]] = None,
    *,
    kind: Optional[str] = None,
) -> Resolution:
    """兼容不含 kind 参数的替身目录的 resolve 入口。"""
    try:
        return catalog.resolve(text, pool, kind=kind)
    except TypeError:
        return catalog.resolve(text, pool)


def resolve_model_spec(
    catalog,
    text: str,
    pool: Optional[Iterable[ModelRef]] = None,
    *,
    kind: Optional[str] = None,
    thinking_levels: Iterable[str] = THINKING_LEVELS,
) -> Tuple[Resolution, str]:
    """冒号安全解析 `ref` 或 `ref:thinking`：先整体匹配，未命中且后缀为合法思考档时再切分。"""
    cleaned = (text or "").strip()
    resolved = resolve_of(catalog, cleaned, pool, kind=kind)
    if isinstance(resolved, (Resolved, Ambiguous)):
        return resolved, THINKING_DEFAULT
    if ":" in cleaned:
        head, raw_suffix = cleaned.rsplit(":", 1)
        suffix = raw_suffix.strip().lower()
        allowed = (
            thinking_levels
            if thinking_levels is THINKING_LEVELS
            else tuple(str(level).strip().lower() for level in thinking_levels)
        )
        if suffix in allowed:
            candidate = resolve_of(catalog, head, pool, kind=kind)
            if isinstance(candidate, (Resolved, Ambiguous)):
                return candidate, suffix
    return resolved, THINKING_DEFAULT


def scope_of(catalog, patterns: Iterable[str], *, kind: Optional[str] = None) -> Tuple[ModelRef, ...]:
    """兼容不含 kind 参数的替身目录的 scope 入口。"""
    try:
        return catalog.scope(patterns, kind=kind)
    except TypeError:
        return catalog.scope(patterns)


def vision_of(catalog, provider: str, model_id: str) -> Optional[bool]:
    """模型能否看图。目录实现不提供该能力时按未知处理（替身目录）。"""
    resolver = getattr(catalog, "vision", None)
    return resolver(provider, model_id) if callable(resolver) else None


def max_images_of(catalog, provider: str, model_id: str, settings: SettingsLike) -> int:
    """单次请求的图片张数上限；目录不提供时退回全局配置。"""
    resolver = getattr(catalog, "max_images", None)
    if callable(resolver):
        return resolver(provider, model_id)
    return int(settings.get("images.max_per_request"))


def window_of(catalog, provider: str, model_id: str, model) -> int:
    """上下文窗口；目录不提供时用模型条目上的声明（替身目录）。"""
    resolver = getattr(catalog, "window", None)
    if callable(resolver):
        return resolver(provider, model_id)
    return model.context_window
