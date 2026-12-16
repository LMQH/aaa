"""空岛：用上下半格表现小尺寸晶石的切面和岛屿高度差。"""

# 名字致敬 Minecraft 的经典空岛生存地图 SkyBlock。

from functools import partial

from ...version import version_label
from . import Frame, FrameContext

_WIDTH = 38
_RESET = "\x1b[0m"
# 顶面、正面、底棱、暗侧。2×2 像素保留每个切面的独立颜色。
_CRYSTALS = (
    (0xFF92C5, 0xFF4599, 0xFF3384, 0xDF206F),
    (0xD594FF, 0xB75AFF, 0xA449FF, 0x8230EC),
    (0x75FFFF, 0x19F3FF, 0x00DBFA, 0x00B6E8),
)
_TURF = (0x74F84B, 0x3DDC42, 0x57EC32, 0x25C747)
_SOIL = (0xD68A45, 0xB4652C, 0xC57937, 0x985027)
_LETTER = ("+###+", "#   #", "#   #", "#---#", "#   #", "#   #")
_GRASS_Y = (len(_LETTER) + 1) * 2  # 字母与草地间留一整行。
_HEIGHT = _GRASS_Y + 4
_CUBE = ((1, 0), (2, 3))


def _tiles():
    """按终态定义每块的位置和材质，飞行与静态共用。"""
    for island, palette in enumerate(_CRYSTALS):
        origin = island * 14
        lift = 0 if island == 1 else 1
        for row, pattern in enumerate(_LETTER):
            for col, cell in enumerate(pattern):
                if cell == " ":
                    continue
                # 圆角下沉半行，横杠上提半行，竖笔不动。
                y = lift + row * 2 + (cell == "+") - (cell == "-")
                # 底脚收至半行，给四层岛基留出空间。
                short = cell == "+" or row == len(_LETTER) - 1
                yield origin + col * 2, y, palette, _CUBE[:1] if short else _CUBE
        for row, count in enumerate((5, 5, 3, 1)):
            for col in range(count):
                x = origin + (5 - count) + col * 2
                pair = (0, 1) if (row + col) % 2 == 0 else (2, 3)
                yield x, _GRASS_Y + row, _TURF if row == 0 else _SOIL, (pair,)


# 沿四边分三批起飞，起点与终点的配对固定，重绘时不会换轨迹。
_RIM = (
    *((x, 0) for x in range(0, 37, 4)),
    *((36, y) for y in range(2, _HEIGHT - 2, 2)),
    *((x, _HEIGHT - 2) for x in range(36, -1, -4)),
    *((0, y) for y in range(_HEIGHT - 4, 0, -2)),
)
_TILES = tuple(_tiles())


def _scene(progress: float):
    canvas = [[None] * _WIDTH for _ in range(_HEIGHT)]
    for index, (x, y, shades, shape) in enumerate(_TILES):
        if progress < 0.65:
            wave, slot = divmod(index * 17 % len(_TILES), len(_RIM))
            sx, sy = _RIM[slot]
            delay = (slot % 5) * 0.025
            if progress < delay:
                continue
            start = 0.15 + delay * 0.5 + wave * 0.075
            # 后两批从画面外接续飞入，离终点越近速度越低。
            remaining = min(1.0, max(0.0, (start + 0.30 - progress) / 0.30)) ** 2
            sx += wave * (sx - _WIDTH // 2) // 2
            sy += wave * (sy - _HEIGHT // 2) // 2
            x += round((sx - x) * remaining)
            y += round((sy - y) * remaining)
            if not (0 <= x < _WIDTH - 1 and 0 <= y <= _HEIGHT - len(shape)):
                continue
        if shades is _TURF or shades is _SOIL:
            light, glint = 1.0, 0.0
        else:
            activation = min(1, max(0, (progress - 0.65 - x * 0.004) * 20))
            light = 0.85 + 0.15 * activation
            flash = 4 * activation * (1 - activation)
            sweep = max(0, 1 - abs(x - (progress - 0.85) * 320 + 6) / 6)
            glint = max(flash, sweep)
        for dy, row in enumerate(shape):
            for dx, face in enumerate(row):
                gleam = glint * (0.48, 0.24, 0.08, 0.0)[face]
                canvas[y + dy][x + dx] = ";".join(
                    str(round(light * ((shades[face] >> shift & 255) * (1 - gleam) + 255 * gleam)))
                    for shift in (16, 8, 0)
                )
    return canvas


def _half(top, bottom) -> str:
    if top is None:
        return " " if bottom is None else f"\x1b[38;2;{bottom}m▄{_RESET}"
    if bottom is None:
        return f"\x1b[38;2;{top}m▀{_RESET}"
    return f"\x1b[38;2;{top}m\x1b[48;2;{bottom}m▀{_RESET}"


def _render(version: str, progress: float, columns: int) -> str:
    tiles = _scene(progress)
    margin = " " * max(0, (columns - _WIDTH) // 2)
    lines = []
    for y in range(0, _HEIGHT, 2):
        row = "".join(_half(a, b) for a, b in zip(tiles[y], tiles[y + 1]))
        lines.append(margin + row.rstrip())
    lines.append("")
    label = version_label(version)
    if progress > 0.85 and len(label) <= _WIDTH:
        gray = round(144 * (progress - 0.85) / 0.15)
        indent = " " * ((_WIDTH - len(label)) // 2)
        lines.append(f"{margin}{indent}\x1b[38;2;{gray};{gray};{gray}m{label}{_RESET}")
    else:
        lines.append(" ")
    return "\n".join(lines)


class _SkyIsles:
    min_columns = _WIDTH + 1
    min_rows = _HEIGHT // 2 + 3

    def frames(self, ctx: FrameContext):
        count = max(1, round(ctx.duration * 24))
        for step in range(1, count + 1):
            yield Frame(ctx.duration / count, partial(_render, ctx.version, step / count))

    def static(self, ctx: FrameContext):
        return partial(_render, ctx.version, 1.0)


ANIMATION = _SkyIsles()
