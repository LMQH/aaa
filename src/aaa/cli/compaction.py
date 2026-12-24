"""上下文压缩的宿主协助：提示文案、结果映射、自动触发判断与用量补记。

压缩本身始终由 Agno `Compaction` / `Agent.compact()` 完成；本模块只提供 CLI 层
共用的纯函数与宿主侧记账，不持有会话、不写压缩记录、不改执行路径。
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..context.params import compact_threshold
from ..sessions import aux_usage

logger = logging.getLogger(__name__)

COMPACTION_LABEL = "正在压缩上下文…"

# 活动行阶段文案（cli/app.py）：见 docs/compaction-design.md 3.2。
STAGE_LABELS: Dict[str, str] = {
    "starting": "正在准备…",
    "prefill": "模型预填充…",
    "thinking": "思考中…",
    "streaming": "正在输出…",
    "wrapping": "正在收尾…",
}
TOOL_FALLBACK_LABEL = "正在执行工具…"

# Agno 事件活动标签（cli/run.py）：上下文压缩、记忆更新、工具结果压缩与会话摘要。
ACTIVITY_LABELS: Dict[str, str] = {
    "compaction": COMPACTION_LABEL,
    "memory": "正在整理记忆…",
    "compression": "正在压缩工具结果…",
    "session_summary": "正在生成会话摘要…",
}

_STATUS_MESSAGES: Dict[str, str] = {
    "not_enabled": "当前未启用压缩",
    "no_history": "当前会话没有可压缩的历史",
    "nothing_to_fold": "没有需要压缩的历史（全部位于保留尾轮内）",
    "already_compacted": "当前历史已压缩，无需重复压缩",
    "not_worth_it": "无需压缩：摘要成本高于可回收的上下文",
    "summary_failed": "压缩未完成：摘要模型未返回内容（原因见日志）",
}


def _fmt_tokens(value: Optional[int]) -> str:
    """与既有活动完成行一致的紧凑 token 文案（880 / 98.0k / 35.9M）。"""
    if value is None:
        return ""
    count = int(value)
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}M"
    if count >= 10_000:
        return f"{count / 1_000:.0f}k"
    if count >= 1_000:
        return f"{count / 1_000:.1f}k"
    return str(count)


def format_compacted_detail(
    messages_compacted: Optional[int] = None,
    tokens_before: Optional[int] = None,
    tokens_after: Optional[int] = None,
) -> str:
    """压缩成功后的统一单行结果；轮首事件与宿主触发共用。"""
    parts = ["已压缩上下文"]
    if messages_compacted:
        parts.append(f"{int(messages_compacted)} 条消息")
    if tokens_before is not None and tokens_after is not None:
        parts.append(f"{_fmt_tokens(tokens_before)} → {_fmt_tokens(tokens_after)} tokens")
    return " · ".join(parts)


def format_compaction_result(result: Any) -> str:
    """把 Agno `CompactionResult` 转成界面中文结论，原始英文只进日志。"""
    status = getattr(result, "status", None)
    key = getattr(status, "value", status)
    if key == "compacted" or bool(getattr(result, "compacted", False)):
        record = getattr(result, "record", None)
        if record is not None:
            return format_compacted_detail(
                getattr(record, "messages_compacted", None),
                getattr(record, "tokens_before", None),
                getattr(record, "tokens_after", None),
            )
        return "已压缩上下文"
    return _STATUS_MESSAGES.get(str(key), "压缩未完成（详见日志）")


def auto_compact_enabled(settings: Any) -> bool:
    return bool(settings.get("context.auto_compact"))


def should_auto_compact(tokens: Optional[int], window: int, settings: Any) -> bool:
    """宿主自动压缩（切换 handoff / 轮前预检）的开关与阈值判断。"""
    if not auto_compact_enabled(settings) or tokens is None:
        return False
    return int(tokens) >= compact_threshold(int(window), settings)


def compaction_usage_entries(result: Any) -> List[Dict[str, Any]]:
    """从 Agno `CompactionResult.metrics` 提取摘要模型的 token 用量。"""
    metrics = getattr(result, "metrics", None)
    details = getattr(metrics, "details", None)
    if not isinstance(details, dict):
        return []
    entries: List[Dict[str, Any]] = []
    for entry in details.get("compaction_model") or ():
        usage = (
            int(getattr(entry, "input_tokens", 0) or 0),
            int(getattr(entry, "output_tokens", 0) or 0),
            int(getattr(entry, "cache_read_tokens", 0) or 0),
            int(getattr(entry, "cache_write_tokens", 0) or 0),
        )
        if not any(usage):
            continue
        model_id = str(getattr(entry, "id", "") or "")
        if not model_id:
            continue
        entries.append({
            "model_id": model_id,
            "usage": usage,
            "reasoning_tokens": int(getattr(entry, "reasoning_tokens", 0) or 0),
        })
    return entries


def record_compaction_usage(
    result: Any,
    *,
    session_id: str,
    cwd: Optional[str],
    channel_id: Optional[str],
    provider_api: Optional[str],
    fallback_model_id: str,
    db_file: Optional[Path] = None,
) -> None:
    """把手动/宿主触发的压缩摘要用量写入辅助账本（/compact 无 run metrics 可同步）。

    与运行内压缩用量保持同一归组：现有 `/usage` 把 `compaction_model` 归入 `chat`。
    """
    for entry in compaction_usage_entries(result):
        kwargs = dict(
            session_id=session_id,
            cwd=cwd,
            model_type="chat",
            purpose="compaction",
            channel=channel_id,
            model_id=entry["model_id"] or fallback_model_id,
            provider=provider_api,
            usage=entry["usage"],
            reasoning_tokens=entry["reasoning_tokens"],
        )
        if db_file is not None:
            kwargs["db_file"] = db_file
        aux_usage.record(**kwargs)


def record_result_usage(state: Any, result: Any) -> None:
    """从 AppState 取当前渠道/模型与会话库，补记宿主触发压缩的摘要用量；失败只记日志。"""
    try:
        channel, model = state.selection()
    except Exception:
        channel = model = None
    db = getattr(getattr(state, "runnable", None), "db", None)
    db_file = getattr(db, "db_file", None)
    try:
        record_compaction_usage(
            result,
            session_id=state.session_id,
            cwd=str(Path.cwd()),
            channel_id=getattr(channel, "id", None),
            provider_api=channel.api_for(model) if channel is not None and model is not None else None,
            fallback_model_id=getattr(model, "id", "") if model is not None else "",
            db_file=Path(db_file) if db_file else None,
        )
    except Exception:
        logger.exception("recording compaction usage failed")
