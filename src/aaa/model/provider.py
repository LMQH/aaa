"""Provider 层：渠道数据与 Agno 模型构造。

一个渠道（Channel）= 一个端点：协议、地址、密钥与模型清单。模型类由协议名查表
得到，不在渠道上硬编码——DeepSeek 会给除 deepseek-chat 外的模型注入
extra_body.thinking，自定义 OpenAI 兼容端点必须走 OpenAILike 才不发私有参数。

超时与重试来自配置（`model.timeout` / `retries` / `retry_delay`），由调用方
传入 `settings`；本模块不 import `aaa.config`，保持 config → model 的单向依赖。
"""

from dataclasses import dataclass
from functools import lru_cache
from importlib import import_module
from inspect import Parameter, signature
from typing import Any, Callable, Dict, Optional, Protocol, Tuple, Type

from agno.models.base import Model
from agno.models.openai.like import OpenAILike

from .transport import build_abortable_http_client

DEFAULT_API = "deepseek"


class GLM(OpenAILike):
    """智谱 GLM（OpenAI 兼容端点）的最小适配：不覆盖采样与 thinking 参数。"""

MODEL_KIND_LLM = "llm"
MODEL_KIND_EMBEDDING = "embedding"
MODEL_KINDS = (MODEL_KIND_LLM, MODEL_KIND_EMBEDDING)


def _api_class(module_path: str, class_name: str, extra: str) -> Callable[[], Type[Model]]:
    """协议类的惰性加载器：Vendor SDK 不进基础依赖，缺了给出可操作的安装提示。"""

    def load() -> Type[Model]:
        try:
            module = import_module(module_path)
        except ImportError as exc:
            raise RuntimeError(
                f"协议 {class_name} 需要额外依赖 `{extra}`，先安装：uv add {extra}"
            ) from exc
        return getattr(module, class_name)

    return load


# 协议名 -> Agno 模型类加载器（惰性）；新增协议只改这张表。
API_CLASSES: Dict[str, Callable[[], Type[Model]]] = {
    "deepseek": _api_class("agno.models.deepseek", "DeepSeek", "agno"),
    "openai-completions": _api_class("agno.models.openai.like", "OpenAILike", "agno"),
    "moonshot": _api_class("agno.models.moonshot", "MoonShot", "agno"),
    "dashscope": _api_class("agno.models.dashscope", "DashScope", "agno"),
    "minimax": _api_class("agno.models.minimax", "MiniMax", "agno"),
    "openrouter": _api_class("agno.models.openrouter", "OpenRouter", "agno"),
    "siliconflow": _api_class("agno.models.siliconflow", "Siliconflow", "agno"),
    "glm": _api_class("aaa.model.provider", "GLM", "agno"),
    "openai": _api_class("agno.models.openai", "OpenAIChat", "openai"),
    "anthropic": _api_class("agno.models.anthropic", "Claude", "anthropic"),
    "gemini": _api_class("agno.models.google", "Gemini", "google-genai"),
}


# 菜单分组：按「谁运营」划分——自卖自家模型/订阅为直连，代卖别家为聚合，跑在本机为本地。
GROUP_DIRECT = "厂商直连"
GROUP_AGGREGATOR = "聚合平台"
GROUP_LOCAL = "本地服务"


@dataclass(frozen=True)
class ProviderPreset:
    """`/provide` 向导的一键渠道预置：只填配置，构造仍走 `build_model`。"""

    id: str
    label: str  # 展示名；新建渠道时写入 name
    api: str  # 协议名，必须在 API_CLASSES 里
    base_url: str  # https（本地服务为 http://localhost），无尾斜杠
    local: bool = False  # 本地服务：Base URL 预填可改，Key 默认占位
    group: str = GROUP_DIRECT  # 菜单分组（纯展示，不影响选择与落盘）


# 国外三家 + 国内七家 + 全球聚合商 OpenRouter + 本地三家。展示名不加地区后缀；
# 确需区分国内/国际时用 id 后缀区分（国内品牌 zhipu，国际 z.ai）。
# 本地服务（local=True）端点为本机默认端口，向导中预填可改。
PRESETS: Tuple[ProviderPreset, ...] = (
    ProviderPreset(
        id="openai", label="OpenAI", api="openai",
        base_url="https://api.openai.com/v1",
    ),
    ProviderPreset(
        id="anthropic", label="Anthropic", api="anthropic",
        base_url="https://api.anthropic.com",
    ),
    ProviderPreset(
        id="gemini", label="Gemini", api="gemini",
        base_url="https://generativelanguage.googleapis.com",
    ),
    ProviderPreset(
        id="kimi", label="Kimi", api="moonshot",
        base_url="https://api.moonshot.cn/v1",
    ),
    ProviderPreset(
        id="glm", label="Zhipu", api="glm",
        base_url="https://open.bigmodel.cn/api/paas/v4",
    ),
    ProviderPreset(
        id="zhipu-coding-plan", label="Zhipu Coding Plan", api="glm",
        base_url="https://open.bigmodel.cn/api/coding/paas/v4",
    ),
    ProviderPreset(
        id="dashscope", label="Qwen", api="dashscope",
        base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
    ),
    ProviderPreset(
        id="minimax", label="MiniMax", api="minimax",
        base_url="https://api.minimax.chat/v1",
    ),
    ProviderPreset(
        id="deepseek", label="DeepSeek", api="deepseek",
        base_url="https://api.deepseek.com",
    ),
    ProviderPreset(
        id="openrouter", label="OpenRouter", api="openrouter",
        base_url="https://openrouter.ai/api/v1", group=GROUP_AGGREGATOR,
    ),
    ProviderPreset(
        id="siliconflow", label="SiliconFlow", api="siliconflow",
        base_url="https://api.siliconflow.cn/v1", group=GROUP_AGGREGATOR,
    ),
    ProviderPreset(
        id="ollama", label="Ollama", api="openai-completions",
        base_url="http://localhost:11434/v1", local=True, group=GROUP_LOCAL,
    ),
    ProviderPreset(
        id="lmstudio", label="LM Studio", api="openai-completions",
        base_url="http://localhost:1234/v1", local=True, group=GROUP_LOCAL,
    ),
    ProviderPreset(
        id="unsloth", label="Unsloth", api="openai-completions",
        base_url="http://localhost:8888/v1", local=True, group=GROUP_LOCAL,
    ),
)


def preset_for(preset_id: str) -> Optional[ProviderPreset]:
    """按 id 查渠道预置；未知返回 None。"""
    return next((preset for preset in PRESETS if preset.id == preset_id), None)


class SettingsLike(Protocol):
    """只读配置的最小接口；具体实现是 `config.settings.Settings`。"""

    def get(self, path: str) -> Any: ...


@dataclass(frozen=True)
class OffPeak:
    """低谷价窗口：`windows` 内的时间按 `multiplier` 打折，窗口用本地时间的分钟数。

    `(start, end)` 允许 start > end，表示跨午夜（如 22:00 → 02:00）。
    """

    multiplier: float
    windows: Tuple[Tuple[int, int], ...] = ()


@dataclass(frozen=True)
class Cost:
    """一个 (渠道, 模型) 的单价，单位为「美元 / 百万 token」。"""

    input: float
    output: float
    cache_read: float = 0.0
    cache_write: float = 0.0
    off_peak: Optional[OffPeak] = None


def parse_cost(raw: Any) -> Optional[Cost]:
    """把 secret.yaml 的 `cost` 映射转成 `Cost`；形状不合法时抛 ValueError。

    调用方（`config.loader`）负责把异常降级为「丢弃该价目并告警」——价格是
    可选元数据，一个笔误不该让程序起不来。
    """
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("cost 必须是映射")
    values = {}
    for key in ("input", "output", "cache_read", "cache_write"):
        default = 0.0 if key in ("cache_read", "cache_write") else None
        value = raw.get(key, default)
        if value is None:
            raise ValueError(f"cost.{key} 缺失")
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"cost.{key} 必须是数字")
        if value < 0:
            raise ValueError(f"cost.{key} 不能为负")
        values[key] = float(value)

    off_peak = None
    raw_off = raw.get("off_peak")
    if raw_off is not None:
        if not isinstance(raw_off, dict):
            raise ValueError("cost.off_peak 必须是映射")
        multiplier = raw_off.get("multiplier")
        if isinstance(multiplier, bool) or not isinstance(multiplier, (int, float)):
            raise ValueError("cost.off_peak.multiplier 必须是数字")
        if not 0 <= multiplier <= 1:
            raise ValueError("cost.off_peak.multiplier 必须在 0 与 1 之间")
        windows = []
        for item in raw_off.get("windows") or []:
            if not isinstance(item, (list, tuple)) or len(item) != 2:
                raise ValueError("cost.off_peak.windows 每项必须是 [开始, 结束]")
            windows.append((_minute_of_day(item[0]), _minute_of_day(item[1])))
        if windows and multiplier == 1:
            raise ValueError("cost.off_peak.multiplier 为 1 时窗口无意义")
        off_peak = OffPeak(multiplier=float(multiplier), windows=tuple(windows))
    return Cost(off_peak=off_peak, **values)


def _minute_of_day(text: Any) -> int:
    """`"HH:MM"` → 当天第几分钟。"""
    if not isinstance(text, str) or ":" not in text:
        raise ValueError("时间窗口必须写成 HH:MM")
    hour, _, minute = text.partition(":")
    try:
        h, m = int(hour), int(minute)
    except ValueError:
        raise ValueError("时间窗口必须写成 HH:MM")
    if not (0 <= h < 24 and 0 <= m < 60):
        raise ValueError("时间窗口超出 00:00–23:59")
    return h * 60 + m


@dataclass(frozen=True)
class ChannelModel:
    """渠道下的一个模型：id 与它自己的元数据。"""

    id: str
    context_window: int
    api: Optional[str] = None
    max_tokens: Optional[int] = None
    cost: Optional[Cost] = None
    # 用户声明优先于能力字典；None 表示没声明，交给字典（再没有就是未知）。
    vision: Optional[bool] = None
    max_images: Optional[int] = None
    kind: str = MODEL_KIND_LLM
    dimensions: Optional[int] = None


@dataclass(frozen=True)
class Channel:
    """一个渠道端点：协议 + 地址 + 密钥 + 模型清单。"""

    id: str
    api: str
    base_url: str
    api_key: str
    models: Tuple[ChannelModel, ...]
    name: Optional[str] = None

    def api_for(self, model: ChannelModel) -> str:
        return model.api or self.api

    def find(self, model_id: str) -> Optional[ChannelModel]:
        for model in self.models:
            if model.id == model_id:
                return model
        return None


@lru_cache(maxsize=None)
def _accepted_params(cls: Type[Model]) -> Optional[frozenset]:
    """构造器显式声明的参数名；带 **kwargs 的类返回 None（全收）。"""
    params = signature(cls.__init__).parameters
    if any(item.kind is Parameter.VAR_KEYWORD for item in params.values()):
        return None
    return frozenset(params)


def _resolve_kwargs(cls: Type[Model], kwargs: Dict[str, Any]) -> Dict[str, Any]:
    """按构造器签名裁掉类不接受的参数——Claude/Gemini 不收 `base_url`，Gemini 不收 `max_tokens`。"""
    accepted = _accepted_params(cls)
    if accepted is not None:
        for key in [key for key in kwargs if key not in accepted]:
            kwargs.pop(key)
    return kwargs


_THINKING_BUDGETS: Dict[str, int] = {
    "minimal": 1024,
    "low": 2048,
    "medium": 4096,
    "high": 16384,
    "xhigh": 32768,
    "ultra": 65536,
    "max": 65536,
}

_ANTHROPIC_NON_THINKING_MODELS = frozenset({
    "claude-3-haiku-20240307",
    "claude-3-5-haiku-20241022",
    "claude-3-5-haiku-latest",
})

_COMPAT_THINKING_APIS = frozenset({
    "openai-completions",
    "openrouter",
    "siliconflow",
    "minimax",
    "glm",
})


@dataclass(frozen=True)
class ThinkingSupport:
    """单条模型的思考强度协议映射结果：只把已验证的协议/档位标为 supported=True。"""

    supported: bool
    params: Dict[str, Any]
    note: Optional[str] = None
    uncertain: bool = False


def describe_thinking_support(
    api: str,
    model_id: str,
    thinking: str,
    *,
    max_tokens: Optional[int] = None,
) -> ThinkingSupport:
    """将统一 10 档思考强度映射为 Agno 3.1.12 官方类构造参数。

    `thinking == "default"` 严格零注入；`on` 表示开启思考、不指定强度：
    开关型协议直接传开启，需枚举强度的协议映射各自默认档，兼容端点透传 `on`。
    仅对有上游协议依据与载荷验证的协议标 `supported=True`。
    """
    level = (thinking or "default").strip()
    if level == "default":
        return ThinkingSupport(supported=True, params={})

    if api == "openai":
        if level == "on":
            return ThinkingSupport(
                supported=True, params={"reasoning_effort": "medium"},
                note="openai 无 on 档，映射为 medium",
            )
        effort = "none" if level == "off" else level
        return ThinkingSupport(supported=True, params={"reasoning_effort": effort})

    if api == "deepseek":
        if level == "off":
            return ThinkingSupport(supported=True, params={"use_thinking": False})
        if level == "on":
            return ThinkingSupport(
                supported=True, params={"use_thinking": True},
                note="deepseek 的 on 映射为开启思考（模型默认强度）",
            )
        return ThinkingSupport(
            supported=True,
            params={"use_thinking": True, "reasoning_effort": level},
        )

    if api == "anthropic":
        if model_id in _ANTHROPIC_NON_THINKING_MODELS:
            return ThinkingSupport(
                supported=False,
                params={},
                note=f"模型 {model_id} 不支持思考控制，已保持默认零注入",
            )
        if level == "off":
            return ThinkingSupport(supported=True, params={"thinking": {"type": "disabled"}})
        note: Optional[str] = None
        if level == "on":
            budget = _THINKING_BUDGETS["medium"]
            note = "anthropic 开启思考需指定预算，on 映射为 medium"
        else:
            budget = _THINKING_BUDGETS.get(level)
        if budget is None:
            return ThinkingSupport(supported=False, params={}, note=f"未知思考档位：{level}")
        params: Dict[str, Any] = {"thinking": {"type": "enabled", "budget_tokens": budget}}
        if max_tokens is None or max_tokens <= budget:
            params["max_tokens"] = budget + 4096
        return ThinkingSupport(supported=True, params=params, note=note)

    if api == "dashscope":
        if level == "off":
            return ThinkingSupport(supported=True, params={"enable_thinking": False})
        if level == "on":
            return ThinkingSupport(
                supported=True, params={"enable_thinking": True},
                note="dashscope 的 on 映射为开启思考（模型默认预算）",
            )
        budget = _THINKING_BUDGETS.get(level)
        if budget is None:
            return ThinkingSupport(supported=False, params={}, note=f"未知思考档位：{level}")
        return ThinkingSupport(
            supported=True,
            params={"enable_thinking": True, "thinking_budget": budget},
        )

    if api == "moonshot":
        if level == "off":
            return ThinkingSupport(supported=True, params={"use_thinking": False})
        return ThinkingSupport(
            supported=True,
            params={"use_thinking": True},
            note="moonshot 仅支持思考开关，已映射为开启",
        )

    if api == "gemini":
        lowered = (model_id or "").lower()
        if "gemini-2.5" in lowered:
            if level == "off":
                return ThinkingSupport(supported=True, params={"thinking_budget": 0})
            if level == "on":
                return ThinkingSupport(
                    supported=True, params={"thinking_budget": -1},
                    note="gemini-2.5 的 on 映射为动态思考预算（-1）",
                )
            budget = _THINKING_BUDGETS.get(level)
            if budget is None:
                return ThinkingSupport(supported=False, params={}, note=f"未知思考档位：{level}")
            return ThinkingSupport(supported=True, params={"thinking_budget": budget})
        if "gemini-3" in lowered or "gemini-4" in lowered:
            if level == "off":
                return ThinkingSupport(
                    supported=False,
                    params={},
                    note=f"{model_id} 使用 thinking_level 协议，不支持 off 档，已保持默认",
                )
            mapped = {
                "on": "medium",
                "minimal": "low",
                "low": "low",
                "medium": "medium",
                "high": "high",
                "xhigh": "high",
                "ultra": "high",
                "max": "high",
            }.get(level)
            if mapped is None:
                return ThinkingSupport(supported=False, params={}, note=f"未知思考档位：{level}")
            note = f"gemini 原生支持 low/medium/high，已将 {level} 映射为 {mapped}" if mapped != level else None
            return ThinkingSupport(supported=True, params={"thinking_level": mapped}, note=note)
        return ThinkingSupport(
            supported=False,
            params={},
            note=f"无法确认 {model_id} 的 Gemini 思考协议代际，已保持默认零注入",
        )

    if api in _COMPAT_THINKING_APIS:
        params = {}
        if level == "off":
            params["reasoning_effort"] = "none"
            if api == "glm":
                params["extra_body"] = {"thinking": {"type": "disabled"}}
        else:
            params["reasoning_effort"] = level
        return ThinkingSupport(
            supported=False,
            params=params,
            note=f"兼容端点 {api} 思考载荷未逐档验证，若端点返回 400 请调回 default",
            uncertain=True,
        )

    return ThinkingSupport(
        supported=False,
        params={},
        note=f"协议 {api} 思考档位暂未验证，当前零注入",
        uncertain=True,
    )


def _apply_transport_options(
    api_cls: Type[Model],
    api_name: str,
    kwargs: Dict[str, Any],
    *,
    timeout: Optional[float],
    http_mode: str = "sync",
) -> None:
    """消除 SDK/Agno 双重重试，并在同步路径注入可中止 HTTP 客户端。"""
    accepted = _accepted_params(api_cls)
    if accepted is None or "max_retries" in accepted:
        kwargs["max_retries"] = 0
    elif api_name == "anthropic" and "client_params" in accepted:
        client_params = dict(kwargs.get("client_params") or {})
        client_params.setdefault("max_retries", 0)
        kwargs["client_params"] = client_params
    if http_mode == "sync" and (accepted is None or "http_client" in accepted):
        kwargs["http_client"] = build_abortable_http_client(timeout=timeout)


def build_model(
    channel: Channel,
    model: ChannelModel,
    settings: SettingsLike,
    *,
    max_tokens: Optional[int] = None,
    thinking: str = "default",
    timeout: Optional[float] = None,
    http_mode: str = "sync",
) -> Model:
    """渠道 + 模型的唯一构造点：协议查表，超时与重试来自配置。

    `max_tokens` 显式给出时覆盖模型条目里的声明（容量字典解析出的值）。
    `thinking == "default"` 时严格零注入任何思考参数。
    `timeout` 显式给出时覆盖 `model.timeout`（目标判定器等短任务用）。
    `http_mode` 为 `"sync"`（默认）时向支持 `http_client` 的协议注入可中止同步客户端；
    异步 `arun` 路径传 `"async"`，避免把同步客户端交给异步 SDK。
    """
    effective_timeout = settings.get("model.timeout") if timeout is None else timeout
    kwargs: Dict[str, Any] = dict(
        id=model.id,
        base_url=channel.base_url,
        api_key=channel.api_key,
        timeout=effective_timeout,
        retries=settings.get("model.retries"),
        delay_between_retries=settings.get("model.retry_delay"),
        exponential_backoff=True,
    )
    limit = max_tokens if max_tokens is not None else model.max_tokens
    if limit:
        kwargs["max_tokens"] = limit
    api_name = channel.api_for(model)
    support = describe_thinking_support(api_name, model.id, thinking, max_tokens=limit)
    if support.params:
        kwargs.update(support.params)
    api_cls = API_CLASSES[api_name]()
    _apply_transport_options(
        api_cls,
        api_name,
        kwargs,
        timeout=effective_timeout,
        http_mode=http_mode,
    )
    return api_cls(**_resolve_kwargs(api_cls, kwargs))


def build_title_model(
    channel: Channel,
    model: ChannelModel,
    *,
    timeout: Optional[float] = None,
    http_mode: str = "sync",
) -> Model:
    """宿主层裸调用的模型：不参与会话，不套重试策略；可显式指定单次超时。"""
    api_name = channel.api_for(model)
    api_cls = API_CLASSES[api_name]()
    kwargs: Dict[str, Any] = dict(id=model.id, base_url=channel.base_url, api_key=channel.api_key)
    if timeout is not None:
        kwargs["timeout"] = timeout
    _apply_transport_options(
        api_cls,
        api_name,
        kwargs,
        timeout=timeout,
        http_mode=http_mode,
    )
    return api_cls(**_resolve_kwargs(api_cls, kwargs))
