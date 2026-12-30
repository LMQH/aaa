"""共享模型客户端：默认继承 aaa 的默认渠道，也可由引擎配置覆盖。

只使用 OpenAI 兼容的 chat completions；aaa 的两种协议（deepseek /
openai-completions）都走同一端点形态。
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from typing import Any, Optional, Protocol

from .config import LLMSettings

logger = logging.getLogger("aaa.memory.miniviking")


class ChatClient(Protocol):
    def complete(self, system: str, user: str) -> str: ...


@dataclass(frozen=True)
class ChatConfig:
    base_url: str
    api_key: str
    model: str
    provider: str = ""
    temperature: float = 0.2
    max_tokens: int = 2000
    timeout: float = 90.0


@dataclass(frozen=True)
class ResolveResult:
    """蒸馏模型解析结果；status 为 enabled 或 mechanical，reason 不含密钥。"""

    config: Optional[ChatConfig]
    status: str
    reason: str = ""


def openai_client(config: ChatConfig):
    from openai import OpenAI

    kwargs = dict(base_url=config.base_url, api_key=config.api_key, timeout=config.timeout)
    try:
        return OpenAI(**kwargs)
    except ImportError:
        # 只有 SOCKS 代理、但环境里没有 socksio 时，httpx 会在构造期失败；
        # 显式关掉环境代理，只保留可用的 HTTP(S) 代理。
        import httpx2

        http_client = httpx2.Client(proxy=_http_proxy(), trust_env=False)
        logger.warning("检测到 SOCKS 代理但缺少 socksio，已改用 HTTP(S) 代理或直连")
        return OpenAI(**kwargs, http_client=http_client)


class OpenAIChat:
    def __init__(self, config: ChatConfig) -> None:
        self._config = config
        self._client = openai_client(config)

    def complete(self, system: str, user: str) -> str:
        response = self._client.chat.completions.create(
            model=self._config.model,
            messages=[
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            temperature=self._config.temperature,
            max_tokens=self._config.max_tokens,
        )
        if not response.choices:
            return ""
        return response.choices[0].message.content or ""


def _http_proxy() -> Optional[str]:
    for key in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        value = os.environ.get(key, "").strip()
        if value.lower().startswith(("http://", "https://")):
            return value
    return None


OPENAI_COMPAT_APIS = frozenset({
    "openai",
    "openai-completions",
    "deepseek",
    "moonshot",
    "dashscope",
    "minimax",
    "openrouter",
    "siliconflow",
    "glm",
})


_CONTROL_RE = re.compile(
    r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))|[\x00-\x08\x0b-\x1f\x7f-\x9f]"
)
_BIDI_RE = re.compile(r"[\u202a-\u202e\u2066-\u2069]")


def _clean_reason(text: str) -> str:
    """清理控制字符与常见凭据形态，确保原因可安全展示。"""
    cleaned = re.sub(r"[\r\n\t]+", " ", str(text or ""))
    cleaned = _BIDI_RE.sub("", _CONTROL_RE.sub("", cleaned)).strip()
    cleaned = re.sub(r"(?i)(https?://)[^/\s@]+@", r"\1[REDACTED]@", cleaned)
    cleaned = re.sub(r"(?i)([?&](?:api[_-]?)?key=)[^&\s\"'#;]+", r"\1[REDACTED]", cleaned)
    cleaned = re.sub(
        r"(?i)\b(?:sk-[\w-]{6,}|AIza[\w-]{12,}|gh[pousr]_[\w-]+|xox[baprs]-[\w-]+)",
        "[REDACTED]",
        cleaned,
    )
    cleaned = re.sub(
        r"""(?ix)((?:bearer|basic)\s+|(?:[\w-]*(?:api[_-]?key|password|token|secret)|authorization)["']?\s*
            (?:[:=]\s*|\s+)(?:(?:bearer|basic)\s+)?["']?)[^\s"',;&}]+""",
        r"\1[REDACTED]",
        cleaned,
    )
    return cleaned


def build_client_with_status(
    settings: LLMSettings, host_chat: Any = None,
) -> tuple[Optional[ChatClient], ResolveResult]:
    result = resolve_with_status(settings, host_chat=host_chat)
    if result.config is None:
        return None, result
    try:
        return OpenAIChat(result.config), result
    except Exception as exc:
        reason = _clean_reason(f"蒸馏模型客户端初始化失败（{type(exc).__name__}）")
        logger.warning("miniviking %s", reason)
        return None, ResolveResult(None, "mechanical", reason)


def build_client(settings: LLMSettings, host_chat: Any = None) -> Optional[ChatClient]:
    client, _result = build_client_with_status(settings, host_chat=host_chat)
    return client


def resolve_with_status(settings: LLMSettings, host_chat: Any = None) -> ResolveResult:
    """显式配置优先；否则 inherit=true 时优先消费宿主 `memory` 角色，最后回落默认渠道。"""
    explicit_key = settings.api_key or os.environ.get(settings.api_key_env, "")
    if settings.base_url and settings.model and explicit_key:
        return ResolveResult(
            ChatConfig(
                base_url=settings.base_url,
                api_key=explicit_key,
                model=settings.model,
                provider=settings.provider,
                temperature=settings.temperature,
                max_tokens=settings.max_tokens,
                timeout=settings.timeout,
            ),
            "enabled",
            "",
        )
    if not settings.inherit:
        if settings.base_url or settings.model or explicit_key:
            return ResolveResult(
                None,
                "mechanical",
                "独立蒸馏模型配置不完整（需同时设置 base_url、model 与密钥）",
            )
        return ResolveResult(
            None,
            "mechanical",
            "已关闭默认渠道继承且未配置独立蒸馏模型",
        )
    if host_chat is not None:
        api = str(getattr(host_chat, "api", "") or "")
        provider = str(getattr(host_chat, "provider", "") or "")
        model = str(getattr(host_chat, "model_id", "") or "")
        base_url = str(getattr(host_chat, "base_url", "") or "")
        api_key = str(getattr(host_chat, "api_key", "") or "")
        if api and api not in OPENAI_COMPAT_APIS:
            reason = _clean_reason(
                f"暂不支持 {api} 原生协议（{provider}/{model}）；"
                "请将 memory 角色改绑 OpenAI 兼容渠道或在 /memory config 配置独立模型"
            )
            logger.warning("miniviking 蒸馏%s，已退化为机械摘要", reason)
            return ResolveResult(None, "mechanical", reason)
        if not (base_url and api_key and model):
            return ResolveResult(
                None,
                "mechanical",
                "宿主 memory 模型配置不完整（缺少端点、模型或密钥）",
            )
        return ResolveResult(
            ChatConfig(
                base_url=base_url,
                api_key=api_key,
                model=model,
                provider=provider,
                temperature=settings.temperature,
                max_tokens=settings.max_tokens,
                timeout=settings.timeout,
            ),
            "enabled",
            "",
        )
    try:
        from aaa.config.loader import load_config
        from aaa.config.settings import Settings

        config = load_config(Settings())
    except Exception as exc:
        reason = _clean_reason(f"无法读取 aaa 默认模型（{type(exc).__name__}）")
        logger.warning("miniviking %s", reason)
        return ResolveResult(None, "mechanical", reason)
    if not config:
        return ResolveResult(None, "mechanical", "未找到 aaa 默认模型配置")
    try:
        provider = str(config["default"]["provider"])
        model = str(config["default"]["model"])
        channel = config["providers"][provider]
        base_url = str(channel["base_url"])
        api_key = str(channel["api_key"])
        api = str(channel.get("api") or "")
    except (KeyError, TypeError):
        return ResolveResult(None, "mechanical", "aaa 默认模型配置不完整")
    if api and api not in OPENAI_COMPAT_APIS:
        reason = _clean_reason(
            f"默认渠道暂不支持 {api} 原生协议（{provider}/{model}）；"
            "请在 /memory config 配置独立 OpenAI 兼容模型"
        )
        logger.warning("miniviking 蒸馏%s，已退化为机械摘要", reason)
        return ResolveResult(None, "mechanical", reason)
    if not (base_url and api_key and model):
        return ResolveResult(
            None,
            "mechanical",
            "默认模型配置不完整（缺少端点、模型或密钥）",
        )
    return ResolveResult(
        ChatConfig(
            base_url=base_url,
            api_key=api_key,
            model=model,
            provider=provider,
            temperature=settings.temperature,
            max_tokens=settings.max_tokens,
            timeout=settings.timeout,
        ),
        "enabled",
        "",
    )


def resolve(settings: LLMSettings, host_chat: Any = None) -> Optional[ChatConfig]:
    """显式配置优先；否则 inherit=true 时优先消费宿主 `memory` 角色，最后回落默认渠道。"""
    return resolve_with_status(settings, host_chat=host_chat).config


_FENCE = re.compile(r"^```(?:json)?\s*|\s*```$", re.MULTILINE)


def parse_json(text: str) -> dict:
    """从模型输出里取出第一个 JSON 对象；解析失败抛 ValueError。"""
    cleaned = _FENCE.sub("", str(text or "").strip()).strip()
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("模型输出没有 JSON 对象")
    value = json.loads(cleaned[start:end + 1])
    if not isinstance(value, dict):
        raise ValueError("模型输出的 JSON 不是对象")
    return value
