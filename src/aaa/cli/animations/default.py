"""默认启动横幅：6 行块状 `A` 标识 + 半块 `AAA` 字标，斜向三站渐变随时间 ease-out 旋转，白色高光扫过后落回静止帧。"""

from typing import Callable, Iterator

from ...version import version_label
from . import Frame, FrameContext

_GAP = "   "

# 6 行 × 12 列的块状 `A`：整块笔画在矮终端上也不糊。
_MARK = (
    "    ████    ",
    "   ██████   ",
    "  ███  ███  ",
    " ████  ████ ",
    "████████████",
    "███      ███",
)

# 半块字标，宽 14、高 3。
_WORDMARK = (
    "▄▀▀▄ ▄▀▀▄ ▄▀▀▄",
    "█▀▀█ █▀▀█ █▀▀█",
    "█  █ █  █ █  █",
)

# 三站渐变：品红 → 紫 → 青。
_GRADIENT_STOPS = (
    (248, 79, 204),
    (147, 98, 244),
    (0, 219, 228),
)
_SHINE_HALF_WIDTH = 0.18
_RESET = "\x1b[0m"
_DIM = "\x1b[90m"
_BOLD = "\x1b[1m"

_ICON_WIDTH = len(_MARK[0])
_WORDMARK_WIDTH = len(_WORDMARK[0])
_TEXT_OFFSET = _ICON_WIDTH + len(_GAP)
_WIDTH = _TEXT_OFFSET + max(_WORDMARK_WIDTH, 8)
_ROWS = len(_MARK)
_HEIGHT = _ROWS
_VERSION_ROW = _HEIGHT - 1
_WORDMARK_TOP = 0


def _rgb(t: float, shine: float = 0.0, shine_pos: float = 0.0) -> tuple[int, int, int]:
    """斜向渐变取色：相邻色站间对 RGB 线性插值；`t` 取 0–1，`shine` 强度 > 0 时按与 `shine_pos` 的距离向白色混合出高光带。"""
    seg = t * (len(_GRADIENT_STOPS) - 1)
    index = min(len(_GRADIENT_STOPS) - 2, int(seg))
    fraction = seg - index
    start, end = _GRADIENT_STOPS[index], _GRADIENT_STOPS[index + 1]
    red = start[0] + (end[0] - start[0]) * fraction
    green = start[1] + (end[1] - start[1]) * fraction
    blue = start[2] + (end[2] - start[2]) * fraction
    if shine > 0:
        distance = abs(t - shine_pos)
        intensity = max(0.0, 1.0 - distance / _SHINE_HALF_WIDTH) * shine
        if intensity > 0:
            red += (255 - red) * intensity
            green += (255 - green) * intensity
            blue += (255 - blue) * intensity
    return round(red), round(green), round(blue)


_SETTLE_PHASE = 0.5


def _settle_weight(unwrapped: float) -> float:
    """落定权重：剩余相位进入尾段（< 0.5）后三次方升到 1，把整幅配色平滑压回静止渐变。

    回绕取色会让右下角高 `base` 格停在渐变起点（品红）直到终帧才跳回终点（青）；
    尾段按权重向静止配色过渡后，相位到 0 时处处连续，终帧无跳变。
    """
    if unwrapped >= _SETTLE_PHASE:
        return 0.0
    return (1.0 - unwrapped / _SETTLE_PHASE) ** 3


def _ansi(rgb: tuple[int, int, int]) -> str:
    return f"\x1b[38;2;{rgb[0]};{rgb[1]};{rgb[2]}m"


def _paint_art(chars: str, y: int, phase: float, shine: float, shine_pos: float, settle: float = 0.0) -> str:
    """给一行图标上渐变；`t` 由格子坐标归一：列除以「图标宽−1」、行除以「总高−1」后对角平均。"""
    out = []
    x_span = max(1, _ICON_WIDTH - 1)
    y_span = max(1, _HEIGHT - 1)
    for x, char in enumerate(chars):
        if char == " ":
            out.append(char)
            continue
        base = (x / x_span + y / y_span) / 2
        if phase == 0:
            # 静止帧不取模：右下落点保持渐变终点（青）而不是跳回起点。
            rgb = _rgb(base, shine, shine_pos)
        else:
            rgb = _rgb((base + phase) % 1.0, shine, shine_pos)
            if settle:
                # 尾段落定：整幅配色按权重压回静止渐变，回绕格终帧不再跳变。
                target = _rgb(base)
                rgb = tuple(round(c + (s - c) * settle) for c, s in zip(rgb, target))
        out.append(_ansi(rgb) + char + _RESET)
    return "".join(out)


def _render(version: str, columns: int, phase: float, shine: float = 0.0, shine_pos: float = 0.0, settle: float = 0.0) -> str:
    margin = " " * max(0, (columns - _WIDTH) // 2)
    lines = []
    for row, icon in enumerate(_MARK):
        left = _paint_art(icon, row, phase, shine, shine_pos, settle)
        right = ""
        if _WORDMARK_TOP <= row < _WORDMARK_TOP + len(_WORDMARK):
            # 只有图标走渐变，字标用加粗的终端前景色。
            right = f"{_BOLD}{_WORDMARK[row - _WORDMARK_TOP]}{_RESET}"
        elif row == _VERSION_ROW:
            right = f"{_DIM}{version_label(version)}{_RESET}"
        lines.append(margin + left + (_GAP + right if right else ""))
    return "\n".join(lines)


def _eased(progress: float) -> float:
    """ease-out cubic（`1 - (1 - p) ** 3`）：冲进静止帧时减速。"""
    return 1 - (1 - progress) ** 3


def _pose(progress: float) -> tuple[float, float, float, float]:
    """(渐变相位, 高光强度, 高光位置, 落定权重)；进度 1 恰好落回静止帧。落定权重按未取模的剩余相位计算。"""
    eased = _eased(max(0.0, min(1.0, progress)))
    unwrapped = (1 - eased) * 2.5
    shine_pos = ((progress * 3) % 1 + 1) % 1
    shine = (1 - eased) ** 1.5
    return unwrapped % 1, shine, shine_pos, _settle_weight(unwrapped)


class _DefaultAnimation:
    min_columns = _WIDTH + 1
    min_rows = _HEIGHT + 1

    def frames(self, ctx: FrameContext) -> Iterator[Frame]:
        count = max(1, round(ctx.duration * 30))
        delay = ctx.duration / count
        for index in range(count):
            progress = (index + 1) / count
            phase, shine, shine_pos, settle = _pose(progress)
            yield Frame(
                delay,
                lambda columns, phase=phase, shine=shine, pos=shine_pos, settle=settle: _render(
                    ctx.version, columns, phase, shine, pos, settle
                ),
            )

    def static(self, ctx: FrameContext) -> Callable[[int], str]:
        return lambda columns: _render(ctx.version, columns, 0.0)


ANIMATION = _DefaultAnimation()
