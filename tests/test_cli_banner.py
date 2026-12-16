"""启动横幅：品牌尺寸、圆外默认背景、分阶段动效与动画插件。"""

import cmath
import math
import re
import sys
import tempfile
import textwrap
import unittest
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from unittest import mock

from prompt_toolkit.utils import get_cwidth

from aaa.cli import animations, banner
from aaa.cli.animations import default as default_animation
from aaa.cli.animations import sharingan

ANSI = re.compile(r"\x1b\[[0-9;]*m")
CELL = re.compile(
    r"\x1b\[38;2;(\d+);(\d+);(\d+)m"
    r"(?:\x1b\[48;2;(\d+);(\d+);(\d+)m)?([▀▄])\x1b\[0m|."
)


def eye_pixels(frame, width=28):
    """读取图标区实际绘制的半格；未绘制的半格为 None。"""
    pixels = {}
    for row, line in enumerate(frame.splitlines()[:(width + 1) // 2]):
        for x, match in zip(range(width), CELL.finditer(line)):
            r, g, b, br, bg, bb, glyph = match.groups()
            fg = (int(r), int(g), int(b)) if r is not None else None
            back = (int(br), int(bg), int(bb)) if br is not None else None
            pixels[x, 2 * row] = back if glyph == "▄" else fg
            pixels[x, 2 * row + 1] = fg if glyph == "▄" else back
    return pixels



class BannerTest(unittest.TestCase):
    def test_version_reads_installed_distribution_and_dev_fallback(self) -> None:
        from aaa.cli import args as args_mod

        with mock.patch("aaa.version.version", return_value="1.2.3"):
            self.assertEqual(animations.version(), "1.2.3")
            self.assertEqual(args_mod._package_version(), "1.2.3")
        with mock.patch("aaa.version.version", side_effect=PackageNotFoundError):
            self.assertEqual(animations.version(), "DEV 0.0.0")
            self.assertEqual(args_mod._package_version(), "DEV 0.0.0")
            self.assertEqual(banner._plain_title("DEV 0.0.0"), "AAA  DEV 0.0.0")
            self.assertEqual(banner._plain_title("1.2.3"), "AAA  v1.2.3")

    def test_sharingan_resting_layout_is_centered_and_matches_animation(self) -> None:
        ctx = animations.FrameContext(columns=100, rows=24, duration=2, version="1.2.3")
        animation = sharingan.ANIMATION
        static = animations.paint(animation.static(ctx), ctx.columns)
        rows = ANSI.sub("", static).splitlines()
        self.assertEqual(len(rows), 14)
        self.assertEqual(min(len(line) - len(line.lstrip()) for line in rows), 21)
        self.assertEqual(max(map(get_cwidth, rows)), 78)
        self.assertEqual(rows[8][52:], "      ██       ██       ██")
        self.assertEqual([line[52:] for line in rows[9:12]], ["", "v1.2.3", "Amaterasu-Agno-Agent"])
        for duration in (0, 0.3, 2, 20):
            with self.subTest(duration=duration):
                plan = list(animation.frames(animations.FrameContext(100, 24, duration, ctx.version)))
                self.assertAlmostEqual(sum(f.delay for f in plan), duration)
                self.assertEqual(animations.paint(plan[-1].content, ctx.columns), static)

    def test_wordmark_sweep_follows_awakening_and_lights_letters_in_order(self) -> None:
        ctx = animations.FrameContext(58, 17, 2, "test")
        stroke = re.compile(r"\x1b\[38;2;(\d+);(\d+);(\d+)m█")
        elapsed = 0.0
        peaks = [[] for _ in range(3)]
        for frame in sharingan.ANIMATION.frames(ctx):
            line = animations.paint(frame.content, ctx.columns).splitlines()[5]
            colors = [min(map(int, rgb)) for rgb in stroke.findall(line)]
            self.assertEqual(len(colors), 24)
            for i, letter in enumerate(peaks):
                letter.append((sum(colors[8*i:8*i+8]), elapsed))
            elapsed += frame.delay
        first, second, third = [max(letter)[1] for letter in peaks]
        self.assertTrue(1.15 <= first < second < third < 1.85)

    def test_banner_duration_defaults_to_two_seconds_within_bounds(self) -> None:
        from aaa.config.settings import BY_PATH, Settings

        key = BY_PATH["ui.banner_duration"]
        self.assertEqual(key.default, 2.0)
        self.assertEqual((key.minimum, key.maximum), (0.3, 20.0))
        self.assertEqual(Settings().get("ui.banner_duration"), 2.0)

    def test_default_animation_is_the_omp_style_gradient_lockup(self) -> None:
        ctx = animations.FrameContext(columns=100, rows=30, duration=3.0, version="1.2.3")
        animation = animations.load(animations.DEFAULT)
        frames = list(animations.frames_of(animation, ctx))
        self.assertEqual(len(frames), 90)
        self.assertAlmostEqual(sum(frame.delay for frame in frames), 3.0, places=3)
        static = animations.paint(animations.static_of(animation, ctx), 100)
        first = animations.paint(frames[0].content, 100)
        last = animations.paint(frames[-1].content, 100)
        self.assertNotEqual(first, static)
        self.assertEqual(last, static)
        plain = ANSI.sub("", static).splitlines()
        self.assertEqual(len(plain), 6)
        self.assertEqual(plain[2].strip(), "███  ███     █  █ █  █ █  █")
        self.assertIn("\x1b[1m▄▀▀▄ ▄▀▀▄ ▄▀▀▄\x1b[0m", static)
        self.assertEqual(static.count("\x1b[1m"), 3)
        self.assertIn("v1.2.3", plain[5])
        self.assertNotIn("Amaterasu", static)
        self.assertTrue(all(get_cwidth(re.sub(r"\x1b\[[0-9;]*m", "", line)) <= 100 for line in first.splitlines()))
        self.assertEqual(animations.limits(animation), (30, 7))
        self.assertTrue(banner._fits(animation, 30, 7))

    def test_icon_gradient_spans_the_mark_grid_not_the_banner(self) -> None:
        frame = default_animation._render("0", 100, 0.0)
        rows = frame.splitlines()

        def colors(index):
            return re.findall(r"\x1b\[38;2;(\d+);(\d+);(\d+)m", rows[index])

        self.assertEqual(colors(5)[0], ("147", "98", "244"))   # 左下角落在渐变中点
        self.assertEqual(colors(5)[-1], ("0", "219", "228"))   # 右下角落在渐变终点，不跳回起点
        self.assertNotEqual(colors(0)[0], colors(0)[-1])       # 同一行有可见色差
        last, second = colors(5)[-1], colors(5)[-2]
        gap = sum((int(a) - int(b)) ** 2 for a, b in zip(last, second)) ** 0.5
        self.assertLess(gap, 40)                               # 右下两格连续，没有接缝

    def test_skyblock_frames_render_with_valid_terminal_colors(self) -> None:
        ctx = animations.FrameContext(columns=39, rows=12, duration=2.0, version="1.2.3")
        animation = animations.load("skyblock", dirs=())
        frames = list(animations.frames_of(animation, ctx))
        self.assertAlmostEqual(sum(frame.delay for frame in frames), ctx.duration)
        for frame in frames:
            text = animations.paint(frame.content, ctx.columns)
            self.assertTrue(all(get_cwidth(ANSI.sub("", line)) < ctx.columns for line in text.splitlines()))
            self.assertEqual(text.splitlines()[-2], "")
            for rgb in re.findall(r"\x1b\[[34]8;2;([\d;]+)m", text):
                self.assertLessEqual(max(map(int, rgb.split(";"))), 255)
        self.assertEqual(text, animations.paint(animations.static_of(animation, ctx), ctx.columns))
        art, gap, label = ANSI.sub("", text).rsplit("\n", 2)
        self.assertEqual(gap, "")
        self.assertEqual(label.strip(), "v1.2.3")
        self.assertNotIn("v1.2.3", art)
        rows = art.splitlines()
        self.assertEqual(len(rows), 9)
        self.assertEqual([len(bar) for bar in rows[3].split()], [10] * 3)
        self.assertEqual([len(stroke) for stroke in rows[2].split()], [2, 2, 10, 2, 2])
        self.assertEqual(rows[2][16:22], "▄" * 6)
        self.assertEqual([len(leg) for leg in rows[5].split()], [2] * 6)
        self.assertFalse(rows[6].strip())
        self.assertTrue(rows[7].strip())
        self.assertEqual(max(map(get_cwidth, rows)), 38)
        self.assertIn("▄", art)
        self.assertIn("▀", art)
        self.assertTrue(banner._fits(animation, 39, 12))
        self.assertFalse(banner._fits(animation, 38, 12))
        self.assertFalse(banner._fits(animation, 39, 11))

    def test_default_animation_tail_settles_without_wrap_snap(self) -> None:
        """右下角回绕格尾段按落定权重压回静止配色，相邻帧无跳变，末帧贴合静止渐变。"""
        ctx = animations.FrameContext(columns=100, rows=30, duration=3.0, version="1.2.3")
        animation = animations.load(animations.DEFAULT)
        frames = list(animations.frames_of(animation, ctx))
        cell = re.compile(r"\x1b\[38;2;(\d+);(\d+);(\d+)m")

        def corner(index: int) -> tuple[int, ...]:
            row = animations.paint(frames[index].content, 100).splitlines()[5]
            return tuple(int(v) for v in cell.findall(row)[-1])

        steps = [sum((a - b) ** 2 for a, b in zip(corner(i), corner(i + 1))) ** 0.5 for i in range(60, 89)]
        self.assertLess(max(steps), 40)
        self.assertLess(steps[-1], 5)

    def test_narrow_or_short_terminal_degrades_to_the_plain_title(self) -> None:
        animation = sharingan.ANIMATION
        for columns, rows in ((57, 40), (100, 16), (40, 12)):
            with self.subTest(columns=columns, rows=rows):
                self.assertFalse(banner._fits(animation, columns, rows))
                title = banner._plain_title("1.2.3", columns)
                self.assertEqual(title.strip(), "AAA  v1.2.3")
                self.assertLessEqual(get_cwidth(title), columns)
        self.assertTrue(banner._fits(animation, 58, 17))

    def test_sharingan_rotation_and_red_pupil_survive_terminal_sampling(self) -> None:
        ctx = animations.FrameContext(58, 17, 2, "test")
        elapsed = 0.0
        previous = {}
        for frame in sharingan.ANIMATION.frames(ctx):
            pixels = eye_pixels(animations.paint(frame.content, ctx.columns))
            self.assertIsNone(pixels[0, 0])
            self.assertIsNone(pixels[27, 27])
            self.assertIsNotNone(pixels[13, 0])
            self.assertIsNotNone(pixels[13, 27])
            if 0.16 <= elapsed < 1.5:
                self.assertLess(pixels[13, 13][0], 40)
            if elapsed >= 1.76:
                self.assertGreater(pixels[13, 13][0], 200)
                self.assertLess(pixels[13, 11][0], 90)
            # 从实际暗纹测角度，不依赖生成器的角度参数。三勾玉与六瓣分别按其对称阶数追踪。
            for order, start, end in ((3, 0.16, 0.96), (6, 0.80, 1.16)):
                if not start <= elapsed <= end + 1e-6:
                    continue
                moment = 0j
                for (x, y), rgb in pixels.items():
                    z = complex(x - 13.5, y - 13.5)
                    if 6.5 <= abs(z) < 10:
                        moment += (255 - rgb[0]) * (z / abs(z)) ** order
                if order in previous:
                    degrees = math.degrees(cmath.phase(moment / previous[order])) / order
                    self.assertTrue(0 < degrees < 20, (elapsed, degrees))
                previous[order] = moment
            elapsed += frame.delay
        self.assertEqual(set(previous), {3, 6})


class AnimationPluginTest(unittest.TestCase):
    def _write(self, root: Path, name: str, body: str) -> Path:
        path = root / f"{name}.py"
        path.write_text(textwrap.dedent(body), encoding="utf-8")
        return path

    def test_user_directory_overrides_the_packaged_animation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write(root, "sharingan", "ANIMATION = lambda ctx: iter(())\n")
            found = animations.discover([root])
            self.assertEqual(found["sharingan"], root / "sharingan.py")
            self.assertIn(animations.DEFAULT, animations.discover())

    def test_bare_function_animation_renders_without_extra_declarations(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write(root, "hello", """
                from aaa.cli.animations import Frame

                def frames(ctx):
                    yield Frame(0.5, "  Hello  ")
                    yield Frame(0.5, lambda columns: "x" * columns)

                ANIMATION = frames
            """)
            animation = animations.load("hello", path=root / "hello.py")
            ctx = animations.FrameContext(columns=20, rows=5, duration=1.0, version="t")
            self.assertEqual(animations.limits(animation), (0, 0))
            plan = list(animations.frames_of(animation, ctx))
            self.assertEqual([frame.delay for frame in plan], [0.5, 0.5])
            self.assertEqual(animations.paint(plan[0].content, 20), "  Hello  ")
            self.assertEqual(animations.paint(plan[1].content, 20), "x" * 20)
            self.assertEqual(
                animations.paint(animations.static_of(animation, ctx), 20), "  Hello  ")

    def test_broken_animation_raises_and_leaves_no_module_behind(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write(root, "broken", "def (:\n")
            with self.assertRaises(animations.AnimationError):
                animations.load("broken", path=root / "broken.py")
            self.assertNotIn("aaa.cli.animations.broken", sys.modules)

    def test_animation_without_frames_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write(root, "empty", "ANIMATION = object()\n")
            with self.assertRaises(animations.AnimationError):
                animations.load("empty", path=root / "empty.py")

    def test_frames_must_be_frame_objects(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._write(root, "wrong", "ANIMATION = lambda ctx: iter(['text'])\n")
            animation = animations.load("wrong", path=root / "wrong.py")
            ctx = animations.FrameContext(columns=20, rows=5, duration=1.0, version="t")
            with self.assertRaises(animations.AnimationError):
                list(animations.frames_of(animation, ctx))

    def test_default_setting_names_a_packaged_animation(self) -> None:
        from aaa.config.settings import BY_PATH

        self.assertEqual(BY_PATH["ui.banner_animation"].default, animations.DEFAULT)
        self.assertIn(animations.DEFAULT, animations.discover())

    def test_every_sharingan_frame_fits_the_declared_width(self) -> None:
        ctx = animations.FrameContext(columns=100, rows=36, duration=1.0, version="t")
        for frame in animations.frames_of(sharingan.ANIMATION, ctx):
            self.assertTrue(banner._width_ok(animations.paint(frame.content, 100), 100))
        static = animations.paint(animations.static_of(sharingan.ANIMATION, ctx), 100)
        self.assertTrue(banner._width_ok(static, 100))

    def test_sharingan_redraw_recenters_without_changing_the_eye(self) -> None:
        ctx = animations.FrameContext(58, 17, 2, "test")
        frame = next(sharingan.ANIMATION.frames(ctx))
        small = animations.paint(frame.content, 58).splitlines()
        large = animations.paint(frame.content, 100).splitlines()
        self.assertEqual(large, [" " * 21 + row for row in small])
