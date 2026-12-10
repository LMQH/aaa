"""`/usage`：同步账本并按周期展示用量与花费。"""

from ...config.paths import DELEGATION_RUNS_FILE
from ...usage import ledger as usage_ledger
from ...usage import report as usage_report
from ..state import AppState
from ..ui import GLYPH, emit
from .shared import _fmt_money, _fmt_tokens, _table

PERIOD_LABELS = {"day": "今天", "week": "本周", "month": "本月"}


def _usage_command(state: AppState, argument: str) -> None:
    """同步账本后按周期展示；同步失败只提示，不挡住已有数据。"""
    period = argument or "day"
    if period not in usage_report.PERIODS:
        print(f"未知统计周期：{period}（可用：day / week / month）")
        return
    try:
        usage_ledger.sync(price=state.catalog.cost, delegation_db=DELEGATION_RUNS_FILE)
    except Exception as exc:
        print(f"{GLYPH['fail']} 用量同步失败，仅显示已有记录：{exc}")
    _print_usage(state, usage_report.report(period))


def _print_usage(state: AppState, data) -> None:
    label = PERIOD_LABELS[data.period]
    span = f"{data.start:%m-%d} ~ {data.end:%m-%d}" if data.period != "day" else f"{data.start:%Y-%m-%d}"
    if not data.rows:
        emit(state, f"{label} {span} · 暂无记录")
        return

    show_cache = any(row.cache_read_tokens for row in data.rows)
    headers = ["渠道", "模型", "输入", "输出"] + (["缓存读"] if show_cache else []) + ["合计", "金额"]
    cells = [
        [row.channel or "未知渠道", row.model, _fmt_tokens(row.input_tokens),
         _fmt_tokens(row.output_tokens)]
        + ([_fmt_tokens(row.cache_read_tokens)] if show_cache else [])
        + [_fmt_tokens(row.tokens), _fmt_money(row.cost)]
        for row in data.rows
    ]
    total = ["合计", "", _fmt_tokens(data.input_tokens), _fmt_tokens(data.output_tokens)] \
        + ([_fmt_tokens(data.cache_read_tokens)] if show_cache else []) \
        + [_fmt_tokens(data.tokens), _fmt_money(data.cost)]

    emit(state, f"{label} {span} · 用量与花费", "bold")
    emit(state)
    _table(state, headers, cells, aligns="ll" + "r" * (len(headers) - 2), total=total)
    if data.unpriced:
        emit(state, f"{data.unpriced} 条未定价（渠道未知或缺价），金额不含这些记录。", "class:picker.hint")
