"""错误标识与界面文案。

标识不另造码表：运行错误沿用 Agno 事件的 `error_type` / `error_id`，其余错误用
Python 异常类名。这里只做取值、转发与中文呈现；标识本身保持诊断用途，不承诺
跨 Agno 版本稳定。
"""

from typing import Optional, Tuple

# 已知标识的中文结论；未登记的标识走调用方给的回退文案。
# Agno 3.1.12 的流式事件只带 error_type，限流与上下文超限会退化为
# model_provider_error（细分只写在异常的 error_id，不进事件），因此这里不给
# 它们单独的结论，避免按不可达的标识呈现。
_LABELS = {
    "model_authentication_error": "渠道鉴权失败（检查 API Key 与权限）",
    "model_provider_error": "上游渠道错误",
    "ConfigError": "配置错误",
    "MemoryEngineError": "记忆引擎错误",
    "KnowledgeEngineError": "知识库引擎错误",
    "AnimationError": "启动动画错误",
}

# 结论已说明下一步，界面省略上游原话（原话仍进日志）。
_QUIET = {"model_authentication_error"}


def identify_event(event) -> Tuple[Optional[str], Optional[str]]:
    """Agno 运行错误事件的两个标识；缺失为 None。"""
    error_type = getattr(event, "error_type", None)
    error_id = getattr(event, "error_id", None)
    return error_type if error_type else None, error_id if error_id else None


def identify_exc(exc: BaseException) -> Tuple[Optional[str], Optional[str]]:
    """异常的两个标识：Agno 异常用 `.type` / `.error_id`，其余用类名。"""
    slug = getattr(exc, "type", None)
    error_type = slug if isinstance(slug, str) and slug else type(exc).__name__
    error_id = getattr(exc, "error_id", None)
    return error_type, error_id if isinstance(error_id, str) and error_id else None


def display_message(
    message: Optional[str],
    error_type: Optional[str],
    error_id: Optional[str] = None,
    fallback: str = "运行失败",
) -> str:
    """界面上的一行：中文结论 +（需要时）上游原话。"""
    key = error_id or error_type
    label = _LABELS.get(key) or _LABELS.get(error_type) or fallback
    text = (message or "").strip()
    if not text or key in _QUIET:
        return label
    return f"{label}：{text}"
