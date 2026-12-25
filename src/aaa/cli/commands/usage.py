"""/usage：打开时同步一次账本，切页时按需聚合，终端缩放只重排。"""

import os
import shutil
import sqlite3
import sys
from datetime import datetime
from functools import lru_cache, partial

from ...config.paths import DELEGATION_RUNS_FILE, WORKFLOW_RUNS_FILE
from ...usage import ledger, report
from ..state import AppState
from ..ui import GLYPH, display_width, ellipsize, emit, pad
from .shared import _fmt_money
from .usage_chart import chart, format_tokens

PERIOD_LABELS = {"day": "今天", "3d": "近3天", "week": "近一周", "month": "近30天", "all": "累计"}
PAGE_ORDER = tuple(PERIOD_LABELS)
MUTED = "class:picker.description"
TYPE_TAB_STYLE = "class:usage.tab"
PERIOD_SELECTED = "class:usage.period.selected"
KEY_HINT = "class:usage.keyhint"
FOOTNOTE = "class:usage.footnote"
OTHER = MUTED
TYPE_LABELS = {
    "all": ("全部", "总"),
    "chat": ("对话", "聊"),
    "memory": ("记忆", "忆"),
    "tiny": ("基础功能", "基"),
    "judge": ("目标判定", "判"),
    "knowledge_embed": ("知识向量", "知"),
    "memory_embed": ("记忆向量", "记"),
}
TYPE_ORDER = ("all", *report.MODEL_TYPES)
EMBED_TYPES = ("knowledge_embed", "memory_embed")


def _usage_command(state: AppState, argument: str) -> None:
    period = argument or "day"
    if period not in PERIOD_LABELS:
        print(f"未知统计周期：{period}（可用：{' / '.join(PAGE_ORDER)}）")
        return
    warning = ""
    try:
        ledger.sync(
            price=state.catalog.cost, delegation_db=DELEGATION_RUNS_FILE,
            workflow_db=WORKFLOW_RUNS_FILE,
        )
    except Exception as exc:
        warning = f"{GLYPH['fail']} 用量同步失败，仅显示已有记录：{exc}"

    now = datetime.now()
    groups = [_page_group(period, now, warning, model_type) for model_type in TYPE_ORDER]
    pages = groups[0]
    if getattr(state, "report_lines", None) is not None:
        state.report_pages = pages
        state.report_groups = groups
    size = shutil.get_terminal_size()
    for row in pages[0](max(20, size.columns - 4), size.lines - 2):
        emit(state, row)


def _page_group(period: str, now: datetime, warning: str, model_type: str):
    colors = {}
    data = {}
    encoding = getattr(sys.stdout, "encoding", None) or sys.getdefaultencoding()
    fractional = os.environ.get("TERM") != "dumb" and (os.name != "nt" or "WT_SESSION" in os.environ)
    if fractional:
        try:
            "▁▂▃▄▅▆▇".encode(encoding)
        except UnicodeEncodeError:
            fractional = False

    @lru_cache(maxsize=len(PAGE_ORDER))
    def render(name, width, height):
        if name not in data:
            try:
                if model_type == "all":
                    data[name] = report.summary_all(now=now) if name == "all" else report.series(name, now=now)
                else:
                    data[name] = (
                        report.summary_all(now=now, model_type=model_type)
                        if name == "all"
                        else report.series(name, now=now, model_type=model_type)
                    )
            except sqlite3.Error as exc:
                return [_type_tabs(model_type, width), _tabs(name, width),
                        [("class:transcript.error", f"读取用量失败：{exc}")]]
        lines = _page(name, data[name], colors, width, height, now, fractional, model_type=model_type)
        if warning:
            lines.insert(3, [("class:transcript.error", warning)])
        return lines

    first = PAGE_ORDER.index(period)
    return [partial(render, name) for name in PAGE_ORDER[first:] + PAGE_ORDER[:first]]


def _pages(period: str, now: datetime, warning: str = "", *, model_type: str = "all"):
    return _page_group(period, now, warning, model_type)


def _type_tabs(selected: str, width: int):
    """模型类型页签（一级）：选中亮青加粗，未选中浅灰，右侧以更淡斜体右对齐展示 Shift+Tab / Tab。"""
    selected_index = TYPE_ORDER.index(selected) if selected in TYPE_ORDER else 0

    for index in (0, 1):
        cells = []
        for key in TYPE_ORDER:
            chosen = key == selected
            style = "class:picker.selected" if chosen else TYPE_TAB_STYLE
            cells.append((style, ("◆ " if chosen else "  ") + TYPE_LABELS[key][index]))
        total = sum(display_width(text) for _, text in cells) + len(cells) - 1
        if total <= width:
            row = []
            for pos, (style, text) in enumerate(cells):
                if pos:
                    row.append((TYPE_TAB_STYLE, " "))
                row.append((style, text))
            remaining = width - total
            for hint in ("Shift+Tab / Tab", "S-Tab / Tab", "Tab"):
                if remaining >= display_width(hint) + 2:
                    row.append((KEY_HINT, " " * (remaining - display_width(hint)) + hint))
                    break
            return row
    fallback = f"◆ {TYPE_LABELS[selected][0]} {selected_index + 1}/{len(TYPE_ORDER)}"
    return [("class:picker.selected", ellipsize(fallback, width))]


def _heading(title, english):
    return [("bold", title), (MUTED, "  " + english)]


def _tabs(period, width):
    """时间周期页签（二级）：选中亮白加粗，未选中暗灰，右侧与上一行垂直右对齐展示 ← →。"""
    # 为每个页签保留指针位置，切换时文字不跳动。
    labels = list(PERIOD_LABELS.values())
    if width < 39:
        labels = ["今", "3天", "周", "30天", "总"]
    gap = min(5, max(0, (width - sum(map(display_width, labels)) - 14) // 4))
    tabs = []
    for name, label in zip(PAGE_ORDER, labels):
        selected = name == period
        marker = "▸" if selected else " "
        if width >= 39:
            marker += " "
        tabs.append((PERIOD_SELECTED if selected else MUTED, marker + label + " " * gap))
    tabs[-1] = (tabs[-1][0], tabs[-1][1].rstrip())
    room = width - sum(display_width(text) for _, text in tabs)
    if room >= 5:
        tabs.append((KEY_HINT, "← →".rjust(room)))
    return tabs


def _hit_rate(data):
    read = data.cache_read_tokens
    # 旧账本没有区分未上报和零命中；不同协议的原始输入不一定含缓存读。
    uncached = data.uncached_input
    if not read or uncached is None:
        return "—"
    return f"{read / (read + uncached):.1%}"


def _money(value):
    return f"${value:.2f}" if value is not None and round(value, 2) == value else _fmt_money(value)


def _metrics(data, width):
    labels = ["Σ 总用量", "↓ 输入", "↑ 输出", "≡ 缓存命中率", "$ 费用"]
    if width < 55:
        labels[3] = "≡ 命中率"
    cost = _money(data.cost).removeprefix("$") if data.rows else "0.00"
    values = [format_tokens(data.tokens), format_tokens(data.input_tokens), format_tokens(data.output_tokens),
              _hit_rate(data), cost + ("*" if data.unpriced else "")]
    widths = [max(display_width(k), display_width(v)) for k, v in zip(labels, values)]
    spare = width - sum(widths)
    if spare < 4:
        return [[(MUTED, label), ("bold", pad(value, width - display_width(label), right=True))]
                for label, value in zip(labels, values)]
    sizes = [n + (spare // 4 if i < 4 else 0) for i, n in enumerate(widths)]
    return [[(style, pad(text, n)) for text, n in zip(row, sizes)]
            for row, style in ((labels, MUTED), (values, "bold"))]


def _models(data, colors, width):
    headers = ["渠道", "模型", "输入", "输出", "缓存命中", "合计", "占比", "费用"]
    total = data.tokens
    cells = []
    for row in data.rows:
        cells.append([row.channel or "未知渠道", row.model, format_tokens(row.input_tokens),
                      format_tokens(row.output_tokens), _hit_rate(row), format_tokens(row.tokens),
                      f"{row.tokens / total:.1%}" if total else "—", _money(row.cost)])
    sizes = [max(display_width(h), max(display_width(row[i]) for row in cells)) for i, h in enumerate(headers)]
    columns = list(range(len(headers)))
    available = width - 2  # 色块与空格
    gap = 2 if sum(sizes) + 2 * (len(headers) - 1) <= available else 1
    for drop in ((), (6,), (4,), (2, 3)):
        for index in drop:
            columns.remove(index)
        room = available - sum(sizes[i] for i in columns[1:]) - gap * (len(columns) - 1)
        if room >= 5:
            sizes[0] = min(sizes[0], room)
            break
    else:
        lines = []
        for row, cell in zip(data.rows, cells):
            style = colors[row.channel, row.model]
            channel_width = min(display_width(cell[0]), max(4, width // 3))
            lines.append([(style, "█ "), (MUTED, ellipsize(cell[0], channel_width) + " "),
                          ("", ellipsize(cell[1], width - channel_width - 3))])
            lines.append([("bold", "  " + cell[5]), ("", pad(cell[7], available - len(cell[5]), right=True))])
        return lines

    spare = available - sum(sizes[i] for i in columns)
    spaces = [0] + [spare * i // (len(columns) - 1) - spare * (i - 1) // (len(columns) - 1)
                    for i in range(1, len(columns))]
    lines = []
    for index, cell in enumerate([headers, *cells]):
        if index == 0:
            line = [("", "  ")]
        else:
            row = data.rows[index - 1]
            line = [(colors[row.channel, row.model], "█ ")]
        for space, i in zip(spaces, columns):
            style = MUTED if not index or i == 0 else "bold" if i == 5 else ""
            text = pad(ellipsize(cell[i], sizes[i]), sizes[i], right=i >= 2)
            line.append((style, " " * space + text))
        lines.append(line)
    return lines


def _pairs(entries, width):
    columns = 2 if width >= 66 else 1
    size = (width - 6) // 2 if columns == 2 else width
    lines = []
    for i, (label, value) in enumerate(entries):
        if i % columns == 0:
            lines.append([])
        else:
            lines[-1].append(("", " " * (width - 2 * size)))
        room = size - display_width(label)
        lines[-1].extend([(MUTED, label), ("", pad(ellipsize(value, room - 1), room, right=True))])
    return lines


def _all_lines(data, width):
    top = max(data.rows, key=lambda row: row.requests)
    most_used = top.model
    if any(row.model == top.model and row.channel != top.channel for row in data.rows):
        most_used = f"{top.channel or '未知渠道'}/{top.model}"
    overview = [("累计会话", f"{data.sessions:,}"), ("用量记录", f"{data.requests:,}"),
                ("使用渠道", str(data.channels)), ("使用模型", str(data.models)),
                ("缓存命中词元", format_tokens(data.cache_read_tokens) if data.cache_read_tokens else "—"),
                ("未命中输入词元", format_tokens(data.uncached_input) if data.uncached_input is not None else "—"),
                ("最常使用模型", most_used), ("未定价记录", f"{data.unpriced:,}")]
    lines = [_heading("使用概况", "Overview"), *_pairs(overview, width)]
    averages = []
    for label, count in (("活跃日均", data.active_days), ("单次会话", data.sessions), ("每条记录", data.requests)):
        if count:
            averages.append((label + "用量", format_tokens(round(data.tokens / count))))
            averages.append((label + "费用", _money(data.cost / count) if not data.unpriced else "—"))
    lines.extend([[], _heading("使用均值", "Averages"), *_pairs(averages, width)])
    peaks = []
    dates = []
    for label, peak, formatter in (("单日最高用量", data.peak_tokens, format_tokens),
                                   ("单日最高费用", data.peak_cost, _money)):
        if peak:
            peaks.append((label, formatter(peak[1])))
            dates.append((str(peak[0]), ""))
    if peaks:
        lines.extend([[], _heading("使用峰值", "Peaks")])
        if width >= 66:
            lines.extend(_pairs(peaks, width) + _pairs(dates, width))
        else:
            for peak, date in zip(peaks, dates):
                lines.extend(_pairs([peak, date], width))
    return lines


def _page(period, data, colors, width, height, now, fractional=True, model_type="all"):
    for row in data.rows:
        key = row.channel, row.model
        if key not in colors:
            colors[key] = f"class:usage_chart_{len(colors) + 1}" if len(colors) < 8 else OTHER
    lines = [_heading("用量统计", "Usage"), _type_tabs(model_type, width), _tabs(period, width)]
    if period == "all" and data.first_used:
        span = f"{data.first_used:%Y-%m-%d} — {now:%Y-%m-%d}"
        days = (now.date() - data.first_used.date()).days + 1
        detail = f"跨度 {days} 天 · 活跃 {data.active_days} 天"
        if display_width(detail) > width:
            detail = f"跨度{days}天 活跃{data.active_days}天"
        if display_width(span + detail) < width:
            lines.append([(MUTED, pad(span, width - display_width(detail)) + detail)])
        else:
            if display_width(span) > width:
                span = f"{data.first_used:%y/%m/%d} — {now:%y/%m/%d}"
            lines.extend([[(MUTED, span)], [(MUTED, detail)]])
    lines.extend([[], *_metrics(data, width), []])
    if not data.rows:
        note = "该类型尚未采集用量记录" if model_type in EMBED_TYPES else "该时段暂无用量记录"
        lines.append([(MUTED, " " * max(0, (width - display_width(note)) // 2) + note)])
        return lines
    if period == "all":
        lines.extend(_all_lines(data, width))
    elif isinstance(data, report.TimeSeries):
        lines.extend(chart(data, width, colors, fractional=fractional))
    lines.extend([[], _heading("模型明细", "Models"), *_models(data, colors, width)])
    footnotes = []
    if any(colors[r.channel, r.model] == OTHER for r in data.rows):
        footnotes.append([(OTHER, "█ "), (FOOTNOTE, "其他 · 同色模型合并绘制")])
    if data.unpriced:
        note = f"* {data.unpriced:,} 条记录未定价，未计入费用。"
        if display_width(note) > width:
            footnotes.extend([[(FOOTNOTE, f"* 未定价 {data.unpriced:,} 条")], [(FOOTNOTE, "  未计入费用。")]])
        else:
            footnotes.append([(FOOTNOTE, note)])
    if footnotes:
        lines.append([])
        lines.extend(footnotes)
    if len(lines) > height:
        lines.remove([])
    if len(lines) > height and period != "all":
        lines.remove([])
    if len(lines) > height and [] in lines:
        lines.remove([])
    return lines
