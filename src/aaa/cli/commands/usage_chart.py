"""用量面板的分时堆叠柱；所有坐标均为终端显示列。"""

from datetime import datetime, timedelta

from ...usage.report import BUCKET_SPEC, TimeSeries
from ..ui import display_width

_HEIGHT = 8
_BLOCKS = " ▁▂▃▄▅▆▇█"
_MUTED = "class:picker.description"
_Line = list[tuple[str, str]]


def format_tokens(value: int) -> str:
    """千以下保留原数，其余显示三位有效数字，进位时同步升级单位。"""
    if value < 1000:
        return str(value)
    if value < 999_500:
        unit, suffix = 1000, "K"
    elif value < 999_500_000:
        unit, suffix = 1_000_000, "M"
    else:
        unit, suffix = 1_000_000_000, "B"
    places = 2 if value * 1000 < 9995 * unit else 1 if value * 100 < 9995 * unit else 0
    scale = 10 ** places
    rounded = (value * scale + unit // 2) // unit
    return f"{rounded / scale:.{places}f}{suffix}"


def _stack(parts: dict[str, int], order: dict[str, None], peak: int, fractional: bool) -> _Line:
    """整格按累计边界分色；一个字符只能有一种前景色，余量留给柱顶。"""
    cells: _Line = []
    if not peak:
        return cells
    scale = 8 if fractional else 1
    cumulative = remainder = 0
    top = ""
    for color in order:
        if not parts.get(color):
            continue
        cumulative += parts[color]
        units = max(1, (cumulative * _HEIGHT * scale + peak // 2) // peak)
        whole, remainder = divmod(units, scale)
        cells.extend([(color, "█")] * (whole - len(cells)))
        top = color
    if remainder:
        cells.append((top, _BLOCKS[remainder]))
    return cells


def _place(line: _Line, cursor: int, center: int, width: int, style: str, text: str) -> int:
    """按两倍中心坐标居中，边缘标签向内收；放不下时不截断数字。"""
    size = display_width(text)
    left = max(0, min((center - size) // 2, width - size))
    if left < cursor or size > width:
        return cursor
    if left > cursor:
        line.append(("", " " * (left - cursor)))
    line.append((style, text))
    return left + size


def _labels(starts: list[datetime], end: datetime, hours: int, indent: int, width: int) -> _Line:
    count = len(starts)
    slot = width // count
    line = [("", " " * indent)]
    cursor = 0
    for i, start in enumerate(starts):
        if hours:
            label = f"{start:%H}–{start.hour + hours:02d}" if slot >= 6 else f"{start:%H}"
        else:
            full = slot >= 6 or (count == 30 and width >= 12)
            label = f"{start:%m/%d}" if full else f"{start:%d}"
        center = i * width // count + (i + 1) * width // count
        style = "class:status.sep" if start > end else _MUTED
        right = _place(line, cursor, center, width, style, label)
        if right > cursor:
            cursor = right + 1
    return line


def chart(
    data: TimeSeries,
    width: int,
    colors: dict[tuple[str | None, str], str],
    *,
    fractional: bool = True,
) -> list[list[tuple[str, str]]]:
    """渲染一个周期，不依赖账本的预格式化标签。"""
    if width <= 0:
        return []
    seconds, count = BUCKET_SPEC[data.period]
    starts = [data.start + timedelta(seconds=i * seconds) for i in range(count)]
    order = dict.fromkeys(colors[row.channel, row.model] for row in data.rows)
    columns: list[dict[str, int]] = [{} for _ in starts]
    for parts, bucket in zip(columns, data.buckets):
        for entry in bucket:
            color = colors[entry.channel, entry.model]
            parts[color] = parts.get(color, 0) + entry.tokens
    totals = [sum(parts.values()) for parts in columns]
    peak = max(totals)
    if width >= count:
        return _plot(columns, starts, totals, order, peak, data.end, seconds, width, fractional)
    # 宽度甚至不足一日一列时仅折行，沿用同一纵轴，不合并数据。
    lines = []
    for offset in range(0, count, width):
        part = slice(offset, offset + width)
        lines.extend(_plot(columns[part], starts[part], totals[part], order, peak, data.end,
                           seconds, width, fractional))
    return lines


def _plot(columns, starts, totals, order, peak, end, seconds, width, fractional):
    count = len(columns)
    ticks = {i * 2: format_tokens(peak * i // 4) for i in range(5) if i == 0 or peak * i // 4 > peak * (i - 1) // 4}
    digits = max(map(display_width, ticks.values()))
    indent = digits + 2 if width >= count + digits + 2 else int(width > count)
    plot = width - indent
    n = count
    lines: list[_Line] = [[("", " " * indent)]]
    for level in range(_HEIGHT, -1, -1):
        mark = "└" if level == 0 else "┤" if level in ticks else "│"
        axis = ticks.get(level, "").rjust(digits) + " " if indent > 1 else ""
        lines.append([(_MUTED, axis + mark)] if indent else [])
    lines[-1].append((_MUTED, "─" * plot))

    numbers = [format_tokens(total) for total in totals]
    all_fit = plot // n >= max(map(display_width, numbers)) + 1
    peak_index = totals.index(peak) if peak in totals else None
    cursors = [0] * (_HEIGHT + 1)
    bar_width = max(1, min(8, round(plot / n * 0.6)))
    for i in range(count):
        center = i * plot // n + (i + 1) * plot // n
        cells = _stack(columns[i], order, peak, fractional)
        for level, (style, block) in enumerate(cells):
            row = _HEIGHT - level
            cursors[row] = _place(lines[row], cursors[row], center, plot, style, block * bar_width)
        if starts[i] <= end and (all_fit or i == peak_index):
            row = _HEIGHT - len(cells)
            cursors[row] = _place(lines[row], cursors[row], center, plot, "", numbers[i])

    hours = seconds // 3600 if seconds < 86400 else 0
    lines.append(_labels(starts, end, hours, indent, plot))
    if hours == 12:
        lines.append(_labels(starts[::2], end, 0, indent, plot))
    return lines
