"""`/insight`：上下文分段估算，只读。"""

from __future__ import annotations

from shutil import get_terminal_size

from ... import insight as insight_mod
from ..state import AppState
from ..ui import display_width, emit, pad
from .shared import _fmt_tokens

_MUTED = "class:picker.description"
_RULE = "class:status.sep"
_HISTORY_LABELS = {"工具调用": "工具记录", "工具结果": "工具记录", "助手回复": "模型回复"}


def _fmt_ratio(part: int, whole: int | None) -> str:
    return f"{part / whole * 100:.1f}%" if whole else "—"


def _overview(state: AppState, data: insight_mod.Insight, total: int, width: int) -> None:
    model = "/".join(filter(None, (data.provider, data.model_id)))
    title = "上下文洞察"
    emit(state, [("bold", title), (_MUTED, pad(model, width - display_width(title), right=True))])
    emit(state)
    window = data.window
    threshold = f"{data.compact_at / window * 100:g}%" if window and data.compact_at else "—"
    labels = ("已用", "可用", "上下文窗口", "压缩阈值")
    values = (
        f"≈{_fmt_tokens(total)}",
        f"≈{_fmt_tokens(max(0, window - total))}" if window else "未知",
        _fmt_tokens(window) if window else "未知",
        threshold,
    )
    columns = 4 if width >= 48 else 2
    for start in range(0, 4, columns):
        for cells, style in ((labels, _MUTED), (values, "bold")):
            emit(state, "".join(pad(cell, width // columns) for cell in cells[start:start + columns]).rstrip(), style)

    if window:
        ratio = _fmt_ratio(total, window)
        size = width - len(ratio) - 2
        filled = min(size, max(int(total > 0), round(total / window * size)))
        boundary = size
        if data.compact_at and data.compact_at < window:
            boundary = min(size - 1, max(1, round(data.compact_at / window * size)))
        filled = min(filled, boundary)
        bar = "■" * filled + "□" * (boundary - filled) + "▧" * (size - boundary)
        emit(state, f"{bar}  {ratio}")
    if data.usage:
        input_tokens = data.usage.get("input", 0)
        cached = data.usage.get("cached", 0)
        hit = f"{cached / input_tokens * 100:.1f}%" if input_tokens else "—"
        emit(state, f"会话累计：输入 {_fmt_tokens(input_tokens)}"
             f" · 输出 {_fmt_tokens(data.usage.get('output', 0))}"
             f" · 缓存读 {_fmt_tokens(cached)} · 命中率 {hit}", _MUTED)
    if data.small_model_note:
        emit(state, data.small_model_note, _MUTED)


def _insight_command(state: AppState) -> None:
    """分组与合并仅用于展示，各行占比均以全部分段之和为分母。"""
    data = insight_mod.collect(state)
    total = sum(seg.count.tokens for seg in data.segments)
    fixed = sum(seg.count.tokens for seg in data.segments if seg.group == "fixed")
    width = max(20, get_terminal_size().columns - 4)
    _overview(state, data, total, width)

    emit(state)
    emit(state, "上下文构成", "class:picker.title")
    emit(state)
    amount_width = max(8, len(f"≈{total:,}"))
    label_width = max(14, min(34, width - amount_width - 26))
    rule = "─" * min(width, label_width + amount_width + 32)

    def row(label: str, amount: str, ratio: str, detail: str = "", style: str = "", english: str = "") -> None:
        room = label_width - display_width(label)
        suffix = f" ({english})" if english and len(english) + 3 < room else ""
        tail = pad(ratio, 11, right=True) + (f"    {detail}" if detail else "")
        emit(state, [
            (style, label), (_MUTED, pad(suffix, room)),
            (style, pad(amount, amount_width, right=True)), (_MUTED, tail),
        ])

    row("类别", "Tokens", "占已用", "说明", _MUTED)
    emit(state, rule, _RULE)
    row("固定开销", f"{fixed:,}", _fmt_ratio(fixed, total), "每轮请求携带", "bold")
    for seg in data.segments:
        if seg.group != "fixed":
            continue
        count = seg.count.tokens
        amount = f"{count:,}" + ("*" if seg.count.approximate else "") if count else "—"
        detail = seg.source.partition("（")[0]
        if seg.name == "基础提示词":
            detail = "系统指令"
        elif seg.name == "自定义工具" and not count and detail.startswith("未接入"):
            detail = "未接入"
        elif seg.name == "技能索引":
            detail = detail.replace("个已启用技能目录", "个技能")
        if seg.note:
            detail += f"（{seg.note}）"
        row(f"  {seg.name}", amount, _fmt_ratio(count, total) if count else "—", detail, english=seg.en_name)

    emit(state, rule, _RULE)
    history = total - fixed
    row("对话历史", f"{history:,}", _fmt_ratio(history, total), f"{data.runs_count} 轮", "bold")
    if data.runs_count or history:
        groups = {}
        for seg in data.segments:
            if seg.group == "history":
                label = _HISTORY_LABELS.get(seg.name, seg.name)
                groups.setdefault(label, []).append(seg)
        for label, segments in groups.items():
            count = sum(seg.count.tokens for seg in segments)
            mark = "*" if any(seg.count.approximate for seg in segments) else ""
            first = segments[0]
            english = "Tool Records" if label == "工具记录" else first.en_name
            detail = first.source if first.source != "无" else ""
            if label == "用户消息":
                detail = detail.replace("条输入", "条消息")
            elif label == "思考推理":
                detail = ""
            elif label == "注入上下文":
                detail = "压缩摘要" if count else ""
            row(f"  {label}", f"{count:,}{mark}", _fmt_ratio(count, total), detail, english=english)

    emit(state, rule, _RULE)
    row("合计", f"≈{total:,}", _fmt_ratio(total, total), style="bold")
    if any(seg.count.approximate for seg in data.segments):
        emit(state, "* 标示项按字节粗估", _MUTED)
    for warning in dict.fromkeys(data.warnings):
        emit(state, warning, _MUTED)
