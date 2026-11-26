"""`/insight`：上下文分段估算，只读。"""

from ... import insight as insight_mod
from ..state import AppState
from ..ui import emit
from .shared import _fmt_tokens, _table


def _insight_command(state: AppState) -> None:
    """上下文分段估算；只读，不改任何状态，不弹菜单。"""
    data = insight_mod.collect(state)
    label = _fmt_tokens(data.window) if data.window else "未知"
    emit(state, f"上下文洞察 · 窗口 {label}", "bold")
    if data.usage:
        emit(
            state,
            f"最近一轮 usage：输入 {_fmt_tokens(data.usage.get('input', 0))}"
            f" · 输出 {_fmt_tokens(data.usage.get('output', 0))}"
            f" · 缓存读 {_fmt_tokens(data.usage.get('cached', 0))}",
            "class:picker.hint",
        )
    emit(state)
    rows = []
    total = 0
    for seg in data.segments:
        if seg.count is None:
            tokens_text, ratio = "见 1", ""
        else:
            total += seg.count.tokens
            tokens_text = f"{seg.count.tokens:,}" + ("≈" if seg.count.approximate else "")
            ratio = f"{seg.count.tokens / data.window * 100:.1f}%" if data.window else "—"
        note = f"（{seg.note}）" if seg.note else ""
        rows.append([seg.number, seg.name, tokens_text, ratio, f"{seg.source}{note}"])
    ratio_total = f"{total / data.window * 100:.1f}%" if data.window else "—"
    _table(
        state, ["#", "类目", "≈tokens", "占比", "来源"], rows, aligns="llrrl",
        total=["", "合计", f"{total:,}", ratio_total, ""],
    )
    emit(state)
    warnings = "；".join(dict.fromkeys(data.warnings))
    suffix = f"；{warnings}" if warnings else ""
    emit(state, f"脚注：估算 ≈，分词器 {data.tokenizer}{suffix}", "class:picker.hint")
