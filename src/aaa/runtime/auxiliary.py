"""宿主层辅助模型调用：最近上下文提取、裸请求与真实用量记录。

这些调用挂在回合边界或空闲期，不创建 Agent、不写 Agno 会话，也不进入执行循环。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, List, Optional, Sequence

from agno.models.message import Message

from ..model.provider import Channel, ChannelModel, build_title_model
from ..sessions import aux_usage

logger = logging.getLogger(__name__)


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts: List[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text") or ""))
            elif getattr(item, "type", None) == "text":
                parts.append(str(getattr(item, "text", "") or ""))
        return "\n".join(part for part in parts if part).strip()
    return ""


def recent_messages(runnable: Any, session_id: str, settings: Any) -> List[Message]:
    """从 Agno 会话读取最近一段用户/助手消息，按消息数与字符上限裁剪。"""
    try:
        max_messages = max(1, int(settings.get("aux.context_messages")))
        max_chars = max(200, int(settings.get("aux.context_chars")))
    except Exception:
        max_messages, max_chars = 20, 6_000
    try:
        session = runnable.db.get_session(session_id, runs_limit=max_messages)
        raw = session.get_messages(limit=max_messages, skip_roles=["system", "tool"]) if session else []
    except Exception:
        logger.debug("读取辅助请求上下文失败", exc_info=True)
        return []
    pairs = []
    for message in raw or []:
        role = getattr(message, "role", None)
        if role not in ("user", "assistant"):
            continue
        content = _text(getattr(message, "content", None))
        if content:
            pairs.append((role, content))
    kept_rev = []
    used = 0
    for role, content in reversed(pairs):
        if len(kept_rev) >= max_messages:
            break
        remaining = max_chars - used
        if remaining <= 0:
            break
        if len(content) > remaining:
            if role == "user" and not any(r == "user" for r, _ in kept_rev):
                # 必须保留最新提问，即使要截断它，也不能只留下孤立的 assistant 开场。
                content = content[-remaining:]
            elif not kept_rev:
                # 最新回复过长时预留一半预算给对应的用户提问。
                content = content[-max(1, remaining // 2):]
            else:
                break
        kept_rev.append((role, content))
        used += len(content)
    while kept_rev and kept_rev[-1][0] != "user":
        kept_rev.pop()
    if not any(r == "user" for r, _ in kept_rev):
        return []
    kept_rev.reverse()
    return [Message(role=role, content=content) for role, content in kept_rev]


def record_response_usage(
    response: Any,
    *,
    channel: Channel,
    model: ChannelModel,
    model_type: str,
    purpose: str,
    session_id: Optional[str],
    cwd: Optional[str],
    db_file: Optional[Path] = None,
) -> bool:
    """从裸响应里提取 provider 上报的用量并写入原始记录；缺失时不猜测。"""
    usage = getattr(response, "response_usage", None)
    if usage is None:
        return False
    tokens = (
        int(getattr(usage, "input_tokens", 0) or 0),
        int(getattr(usage, "output_tokens", 0) or 0),
        int(getattr(usage, "cache_read_tokens", 0) or 0),
        int(getattr(usage, "cache_write_tokens", 0) or 0),
    )
    try:
        kwargs = dict(
            session_id=session_id,
            cwd=cwd,
            model_type=model_type,
            purpose=purpose,
            channel=channel.id,
            model_id=model.id,
            provider=channel.api_for(model),
            usage=tokens,
            reasoning_tokens=int(getattr(usage, "reasoning_tokens", 0) or 0),
        )
        if db_file is not None:
            kwargs["db_file"] = db_file
        return aux_usage.record(**kwargs)
    except Exception:
        logger.exception("记录辅助调用用量失败")
        return False


def bare_response(
    channel: Channel,
    model: ChannelModel,
    messages: Sequence[Message],
    *,
    session_id: Optional[str],
    cwd: Optional[str],
    model_type: str,
    purpose: str,
    timeout: Optional[float] = None,
    db_file: Optional[Path] = None,
) -> Any:
    """一次宿主层裸模型请求，并记录响应自带的真实用量。"""
    client = build_title_model(channel, model, timeout=timeout)
    response = client.response(list(messages))
    record_response_usage(
        response,
        channel=channel,
        model=model,
        model_type=model_type,
        purpose=purpose,
        session_id=session_id,
        cwd=cwd,
        db_file=db_file,
    )
    return response


def current_cwd() -> str:
    return str(Path.cwd())
