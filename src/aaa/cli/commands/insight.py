"""`/insight`：上下文分段估算，只读。"""

from __future__ import annotations

from ... import insight as insight_mod
from ..state import AppState
from ..ui import GLYPH, display_width, emit, pad
from .shared import _fmt_tokens

_HEADERS = ("类目", "tokens", "占已用", "占窗口", "构成")
_ALIGNS = "lrrrl"


def _fmt_ratio(part: int, whole: int | None) -> str:
    if not whole:
        return "—"
    return f"{part / whole * 100:.1f}%"


def _usage_bar(used: int, window: int, compact_at: int | None, width: int = 24) -> str:
    """单宽文字符号进度条：已用段 `━`、空余段 `─`、压缩线 `╎`。"""
    ratio = max(0.0, min(used / window, 1.0)) if window else 0.0
    filled = int(round(ratio * width))
    if used > 0 and filled == 0:
        filled = 1
    chars = ["━" if i < filled else GLYPH["bar"] for i in range(width)]
    if compact_at and window:
        mark = min(width - 1, max(0, int(compact_at / window * width)))
        chars[mark] = GLYPH["mark"]
    return "".join(chars)


def _segment_row(seg: insight_mod.Segment, total: int, window: int | None) -> tuple[list[str], str]:
    label = f"{seg.name} ({seg.en_name})"
    note = f"（{seg.note}）" if seg.note else ""
    source = f"{seg.source}{note}"
    tokens = seg.count.tokens
    if tokens == 0:
        return [label, "—", "—", "—", source], "class:picker.description"
    tokens_text = f"{tokens:,}" + ("*" if seg.count.approximate else "")
    return [label, tokens_text, _fmt_ratio(tokens, total), _fmt_ratio(tokens, window), source], ""


def _emit_row(state: AppState, cells: list[str] | tuple[str, ...], widths: list[int], style: str = "") -> None:
    emit(
        state,
        "  " + "  ".join(
            pad(cells[i], widths[i], right=_ALIGNS[i] == "r") for i in range(len(_HEADERS))
        ),
        style,
    )


def _insight_command(state: AppState) -> None:
    """上下文分段估算；只读，不改任何状态，不弹菜单。"""
    data = insight_mod.collect(state)
    total = sum(seg.count.tokens for seg in data.segments)
    fixed_segs = [seg for seg in data.segments if seg.group == "fixed"]
    history_segs = [seg for seg in data.segments if seg.group == "history"]
    fixed_total = sum(seg.count.tokens for seg in fixed_segs)
    history_total = sum(seg.count.tokens for seg in history_segs)

    model_label = f"{data.provider}/{data.model_id}" if data.provider and data.model_id else (
        data.model_id or data.provider
    )
    window_label = _fmt_tokens(data.window) if data.window else "未知"
    title_parts = ["上下文洞察"]
    if model_label:
        title_parts.append(model_label)
    title_parts.append(f"窗口 {window_label}")
    emit(state, " · ".join(title_parts), "bold")

    if data.window:
        bar = _usage_bar(total, data.window, data.compact_at)
        overview = f"估算已用 ≈{_fmt_tokens(total)} / {window_label} ({_fmt_ratio(total, data.window)})  {bar}"
        if data.compact_at:
            overview += f"  压缩线 {_fmt_tokens(data.compact_at)} ({_fmt_ratio(data.compact_at, data.window)})"
        emit(state, overview, "class:status.context")
    else:
        emit(state, f"估算已用 ≈{_fmt_tokens(total)}（模型窗口未知）", "class:status.context")

    if data.usage:
        emit(
            state,
            f"上轮实测：输入 {_fmt_tokens(data.usage.get('input', 0))}"
            f" · 输出 {_fmt_tokens(data.usage.get('output', 0))}"
            f" · 缓存读 {_fmt_tokens(data.usage.get('cached', 0))}",
            "class:picker.hint",
        )

    fixed_rows = [_segment_row(seg, total, data.window) for seg in fixed_segs]
    has_history = data.runs_count > 0 or history_total > 0
    history_rows: list[tuple[list[str], str]] = []
    empty_history_labels: list[str] = []
    if has_history:
        for seg in history_segs:
            if seg.count.tokens > 0:
                history_rows.append(_segment_row(seg, total, data.window))
            else:
                reason = f"（{seg.source}）" if seg.source and seg.source != "无" else ""
                empty_history_labels.append(f"{seg.name}{reason}")

    total_row = [
        "合计",
        f"≈{total:,}",
        "100.0%" if total else "—",
        _fmt_ratio(total, data.window),
        "",
    ]

    all_cells = [_HEADERS, *(cells for cells, _ in fixed_rows), *(cells for cells, _ in history_rows), total_row]
    widths = [max(display_width(row[i]) for row in all_cells) for i in range(len(_HEADERS))]

    emit(state)
    emit(state, f"固定开销（每轮发送） · ≈{_fmt_tokens(fixed_total)}", "class:picker.header")
    _emit_row(state, _HEADERS, widths, "class:table.header")
    for cells, style in fixed_rows:
        _emit_row(state, cells, widths, style)

    emit(state)
    if not has_history:
        emit(state, "对话历史（0 轮）", "class:picker.header")
        emit(state, "  暂无对话历史（注入上下文、用户消息、工具记录、思考推理与回复均为空）", "class:picker.description")
    else:
        emit(state, f"对话历史（{data.runs_count} 轮） · ≈{_fmt_tokens(history_total)}", "class:picker.header")
        if history_rows:
            _emit_row(state, _HEADERS, widths, "class:table.header")
            for cells, style in history_rows:
                _emit_row(state, cells, widths, style)
        if empty_history_labels:
            emit(state, f"  空项：{'、'.join(empty_history_labels)}", "class:picker.description")

    emit(state)
    _emit_row(state, total_row, widths, "class:table.total")

    emit(state)
    footer_parts = [f"分词器 {data.tokenizer}", data.memory_status, "内联附件（图片/文件）未计入"]
    if any(seg.count.approximate for seg in data.segments):
        footer_parts.append("* 标示项按字节粗估")
    footer_parts.extend(dict.fromkeys(data.warnings))
    emit(state, f"注：{'；'.join(footer_parts)}", "class:picker.hint")
