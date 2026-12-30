"""TODO 树、Git 与编辑器状态行的显示行为。"""

import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from aaa.cli.git_status import GitStatus, GitStatusPoller, _parse
from aaa.cli.ui import (
    THINKING_GLYPHS,
    TODO_MARKS,
    display_width,
    editor_status,
    format_permission_glyph,
    thinking_badge,
    todo_lines,
)

ACTIVE = TODO_MARKS["in_progress"]
PENDING = TODO_MARKS["pending"]


class GitPollingTest(unittest.IsolatedAsyncioTestCase):
    async def test_polling_begins_after_git_discovery_and_stops_on_leaving(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            plain = root / "plain"
            plain.mkdir()
            work = root / "work"
            work.mkdir()
            status = GitStatus("topic", 0, 0)
            calls = []
            published = asyncio.Event()

            def publish(value):
                calls.append(value)
                if value is not None:
                    published.set()

            poller = GitStatusPoller(publish, interval=0.02, timeout=0.1)
            probe = AsyncMock(return_value=status)
            with patch("aaa.cli.git_status.read_status", probe):
                try:
                    poller.refresh(plain)
                    await asyncio.sleep(0.08)
                    probe.assert_not_called()
                    self.assertEqual(calls, [])

                    poller.refresh(work)
                    (work / ".git").mkdir()
                    poller.refresh(work)
                    await asyncio.wait_for(published.wait(), timeout=1)
                    probe.assert_awaited_with(work, 0.1)
                    self.assertEqual(calls[-1], status)

                    poller.refresh(plain)
                    count = probe.await_count
                    await asyncio.sleep(0.08)
                    self.assertEqual(probe.await_count, count)
                    self.assertIsNone(calls[-1])
                finally:
                    await poller.close()


class TodoTreeTest(unittest.TestCase):
    def test_phases_counts_and_current_focus(self) -> None:
        items = [
            {"text": "完成一", "phase": "A", "status": "completed"},
            {"text": "进行中", "phase": "A", "status": "in_progress"},
            {"text": "待办二", "phase": "B", "status": "pending"},
        ]
        lines = todo_lines(items, 80)
        texts = [text for _, text in lines]
        self.assertEqual(texts[0], "TODO 1/3")
        self.assertEqual(texts[1], "├─ A 1/2")
        self.assertIn(f"{ACTIVE} 2. 进行中", "\n".join(texts))
        # 非当前阶段折叠：只有标题
        self.assertIn("└─ B 0/1", texts[-1])
        self.assertFalse(any("待办二" in text for text in texts))

    def test_no_in_progress_does_not_fake_one(self) -> None:
        items = [{"text": "待办", "phase": "A", "status": "pending"}]
        texts = [text for _, text in todo_lines(items, 80)]
        self.assertIn(f"{PENDING} 1. 待办", texts[-1])
        self.assertNotIn(ACTIVE, "".join(texts))

    def test_height_budget_keeps_current_task(self) -> None:
        items = [
            {"text": f"A{i}", "status": "completed", "phase": "阶段A"} for i in range(1, 4)
        ] + [
            {"text": f"B{i}", "status": "pending", "phase": "阶段B"} for i in range(1, 16)
        ]
        items[17]["status"] = "in_progress"  # 当前任务 B15，位于预算之外
        texts = [text for _, text in todo_lines(items, 60)]
        self.assertLessEqual(len(texts), 13)
        self.assertTrue(any(ACTIVE in text and "B15" in text for text in texts))
        self.assertTrue(texts[-1].startswith("… 还有"))

    def test_width_truncation_never_overflows(self) -> None:
        items = [{"text": "很长的任务" * 20, "phase": "阶段" * 10, "status": "pending"}]
        for width in (12, 30, 80):
            for _, text in todo_lines(items, width):
                self.assertLessEqual(display_width(text), width)


class GitParseTest(unittest.TestCase):
    def test_branch_and_file_counts(self) -> None:
        raw = b"## main...origin/main\x00 M a.py\x00?? b.py\x00?? c.txt\x00"
        status = _parse(raw)
        self.assertEqual((status.branch, status.changed, status.untracked), ("main", 1, 2))
        self.assertEqual(status.display(), "⎇ main *1 ?2")

    def test_rename_counts_once_and_skips_original_path(self) -> None:
        raw = b"## main\x00R  new.py\x00old.py\x00"
        status = _parse(raw)
        self.assertEqual((status.changed, status.untracked), (1, 0))

    def test_non_repo_and_headless(self) -> None:
        self.assertIsNone(_parse(b""))
        detached = _parse(b"## HEAD (no branch)\x00 M a\x00")
        self.assertEqual(detached.branch, "detached")


class EditorStatusTest(unittest.TestCase):
    def test_simple_status_and_warning(self):
        def row(width, tokens, available=True):
            return "".join(s for _, s in editor_status(
                width, logo="α", work_mode="default", mode="workspace-write", model="default:m",
                cwd="notes", git=None, tokens=tokens, window=100, compact_at=80, bar_min=8, bar_max=24,
                usage=(1, 2, 3, 4), sandbox_available=available))
        self.assertEqual(row(100, None), "m · notes")
        self.assertIn("即将压缩", row(100, 80))
        self.assertEqual(row(10, 81, False), "无系统隔离")

    def test_status_keeps_primary_fields_and_only_shows_real_measurements(self) -> None:
        common = dict(
            logo="α", model="Flash (Offline)", cwd="~/工作区/很长的目录/项目",
            git=GitStatus("release", 4, 9), window=128000, compact_at=96000,
            bar_min=24, bar_max=60,
        )

        def row(width, tokens):
            return "".join(text for _, text in editor_status(width, detail=True, tokens=tokens, **common))

        wide = row(130, 32000)
        self.assertEqual(display_width(wide), 130)
        self.assertLess(wide.index("工作区"), wide.index("release *4 ?9"))
        self.assertIn("25%", wide)
        self.assertTrue(wide.endswith("128k"))
        unknown = row(130, None)
        self.assertTrue(unknown.endswith("128k"))
        self.assertNotIn("%", unknown)
        narrow = row(38, 32000)
        self.assertLessEqual(display_width(narrow), 38)
        self.assertIn("Flash (Offline)", narrow)
        self.assertNotIn("*4 ?9", narrow)

    def test_usage_counters_sit_after_mode_and_drop_as_one_group(self) -> None:
        common = dict(
            logo="α", work_mode="default", model="Flash (Offline)", cwd="~/code_space/aaa",
            git=GitStatus("main", 0, 0), window=128000, compact_at=96000, bar_min=24, bar_max=60,
            mode="workspace-write",
        )

        def row(width, usage):
            return "".join(text for _, text in editor_status(
                width, detail=True, tokens=32000, usage=usage, **common))

        wide = row(150, (94085, 1628, 93120, 0))
        # 段序：标识 → 工作模式 → 权限图标 → 模型 → … → 用量 → 上下文。
        self.assertLess(wide.index("α · default · ▣ · Flash (Offline)"), wide.index("↓ 965"))
        self.assertNotIn("workspace-write", wide)
        self.assertIn("↓ 965 · ≡ 93.1k · ↑ 1.6k · Σ 95.7k", wide)
        self.assertNotIn("↓", row(150, None))
        self.assertNotIn("↓", row(150, (0, 0, 0, 0)))  # 会话还没有用量时整组不出

        # 窄屏：用量四段整组让出，上下文条留到最后，权限图标最后让位。
        usage = (94085, 1628, 93120, 0)
        without_usage = next(w for w in range(150, 40, -1) if "↓" not in row(w, usage))
        gone = row(without_usage, usage)
        for glyph in ("↓", "≡", "↑", "Σ"):
            self.assertNotIn(glyph, gone)
        self.assertTrue(gone.endswith("128k"))
        self.assertIn("▣", gone)

    def test_work_mode_text_and_permission_approval_glyphs(self) -> None:
        # 仅沙箱写边界与降级态用图标；审批偏好不做图标（非默认保持文本）。
        self.assertEqual(format_permission_glyph("read-only"), ("▢", "read"))
        self.assertEqual(format_permission_glyph("workspace-write"), ("▣", "write"))
        self.assertEqual(format_permission_glyph("danger-full-access"), ("▲", "danger"))
        self.assertEqual(format_permission_glyph("workspace-write", approval="hitl"), ("▣ · hitl", "write"))
        self.assertEqual(format_permission_glyph("read-only", approval="never"), ("▢ · never", "read"))
        self.assertEqual(
            format_permission_glyph("workspace-write", approval="hitl", sandbox_available=False),
            ("▣! · hitl", "danger"),
        )
        self.assertEqual(
            format_permission_glyph("danger-full-access", approval="hitl"),
            ("▲ · hitl", "danger"),
        )
        # 兼容旧拼接字符串
        self.assertEqual(format_permission_glyph("workspace-write · 无沙箱降级 · hitl"), ("▣! · hitl", "danger"))
        # 沙箱图标为稳定单宽字符（不使用问号与宽 emoji）
        for glyph in ("▢", "▣", "▲", "!"):
            self.assertEqual(display_width(glyph), 1)
            self.assertNotEqual(glyph, "?")

        # 工作模式在状态条显示文本：default 走 muted，plan/goal/自定义走 active 强调色。
        common = dict(
            logo="α", model="m1", cwd="~/repo", git=None,
            tokens=None, window=0, compact_at=0, bar_min=16, bar_max=40,
        )
        frags_default = editor_status(80, detail=True, work_mode="default", mode="workspace-write", **common)
        self.assertIn(("class:status.work_mode", "default"), frags_default)
        self.assertIn(("class:status.mode.write", "▣"), frags_default)

        frags_plan = editor_status(
            80, detail=True, work_mode="plan", mode="read-only", approval="hitl", **common,
        )
        self.assertIn(("class:status.work_mode.active", "plan"), frags_plan)
        self.assertIn(("class:status.mode.read", "▢ · hitl"), frags_plan)

        frags_danger = editor_status(
            80, detail=True, work_mode="goal", mode="danger-full-access", approval="never", **common,
        )
        self.assertIn(("class:status.work_mode.active", "goal"), frags_danger)
        self.assertIn(("class:status.mode.danger", "▲ · never"), frags_danger)

        # 窄屏让位：工作模式让位早于权限图标，安全信息最后退场。
        # `▲ · hitl · model-x` 占 18 列，`plan · ▲ · hitl · model-x` 占 25 列；宽度 20 时隐去 plan 但保留权限段。
        tight = "".join(
            text for _, text in editor_status(
                20, detail=True, work_mode="plan", mode="danger-full-access", approval="hitl",
                logo="α", model="model-x", cwd="~/repo", git=None,
                tokens=None, window=0, compact_at=0, bar_min=16, bar_max=40,
            )
        )
        self.assertNotIn("plan", tight)
        self.assertIn("▲ · hitl", tight)

    def test_thinking_water_level_glyphs_and_pulse_animation(self) -> None:
        from aaa.model.governance import THINKING_LEVELS

        self.assertEqual(set(THINKING_GLYPHS), set(THINKING_LEVELS))
        expected = {
            "default": "",
            "off": "○",
            "on": "◉",
            "minimal": "◔",
            "low": "◔",
            "medium": "◑",
            "high": "◕",
            "xhigh": "●",
            "ultra": "★",
            "max": "★",
        }
        self.assertEqual(THINKING_GLYPHS, expected)
        for glyph in expected.values():
            if glyph:
                self.assertEqual(display_width(glyph), 1)

        # 空闲静态：default 返回空，off 用暗色，其余开启档统一用常规前景色 idle（不抢告警色）。
        self.assertEqual(thinking_badge("default"), ("", ""))
        self.assertEqual(thinking_badge("off"), ("○", "class:status.thinking.off"))
        self.assertEqual(thinking_badge("on"), ("◉", "class:status.thinking.idle"))
        self.assertEqual(thinking_badge("minimal"), ("◔", "class:status.thinking.idle"))
        self.assertEqual(thinking_badge("low"), ("◔", "class:status.thinking.idle"))
        self.assertEqual(thinking_badge("medium"), ("◑", "class:status.thinking.idle"))
        self.assertEqual(thinking_badge("high"), ("◕", "class:status.thinking.idle"))
        self.assertEqual(thinking_badge("xhigh"), ("●", "class:status.thinking.idle"))
        self.assertEqual(thinking_badge("ultra"), ("★", "class:status.thinking.idle"))
        self.assertEqual(thinking_badge("max"), ("★", "class:status.thinking.idle"))

        # 方案 A：运行中在真彩深/浅主题下按相位平滑呼吸/变色；off/低色深/ansi 保持静态类名。
        g_off, s_off = thinking_badge("off", pulse_phase=0.5, theme="default", truecolor=True)
        self.assertEqual((g_off, s_off), ("○", "class:status.thinking.off"))
        g_ansi, s_ansi = thinking_badge("ultra", pulse_phase=0.5, theme="ansi", truecolor=True)
        self.assertEqual((g_ansi, s_ansi), ("★", "class:status.thinking.max"))
        g_low, s_low = thinking_badge("ultra", pulse_phase=0.5, theme="default", truecolor=False)
        self.assertEqual((g_low, s_low), ("★", "class:status.thinking.max"))

        _, s_hi_0 = thinking_badge("high", pulse_phase=0.0, theme="default", truecolor=True)
        _, s_hi_1 = thinking_badge("high", pulse_phase=1.0, theme="default", truecolor=True)
        self.assertTrue(s_hi_0.startswith("fg:#"))
        self.assertNotEqual(s_hi_0, s_hi_1)

        _, s_max_0 = thinking_badge("ultra", pulse_phase=0.0, theme="default", truecolor=True)
        _, s_max_1 = thinking_badge("ultra", pulse_phase=1.0, theme="default", truecolor=True)
        _, s_max_2 = thinking_badge("ultra", pulse_phase=2.0, theme="default", truecolor=True)
        self.assertTrue(s_max_0.endswith(" bold"))
        self.assertEqual(len({s_max_0, s_max_1, s_max_2}), 3)

        # 状态条模型段：紧跟模型名输出独立样式的水位图标，宽度不溢出。
        frags = editor_status(
            80, detail=True, logo="α", work_mode="default", mode="workspace-write",
            model="gpt-5.4", thinking="ultra", thinking_phase=1.0,
            cwd="~/repo", git=None, tokens=None, window=0, compact_at=0, bar_min=16, bar_max=40,
        )
        self.assertIn(("class:status.model", "gpt-5.4"), frags)
        self.assertTrue(any(text == "★" and style.startswith("fg:#") for style, text in frags))
        rendered = "".join(text for _, text in frags)
        self.assertIn("gpt-5.4 ★", rendered)
        self.assertLessEqual(display_width(rendered), 80)


if __name__ == "__main__":
    unittest.main()


class TodoViewTest(unittest.TestCase):
    def test_theme_styles_parse_and_todo_classes_defined(self) -> None:
        from prompt_toolkit.styles import Style

        from aaa.cli.ui import PT_STYLES, TODO_STYLES

        for name, theme in PT_STYLES.items():
            Style.from_dict(theme)  # 非法样式关键字会在这里抛错
            for style in TODO_STYLES.values():
                key = style.split("class:", 1)[1]
                self.assertIn(key, theme, (name, key))

    def test_todos_command_groups_non_contiguous_phase_once(self) -> None:
        import contextlib
        import io
        from types import SimpleNamespace

        from aaa.cli.commands import _todos_command

        state = SimpleNamespace(
            session_id="s",
            runnable=SimpleNamespace(get_session_state=lambda session_id=None: {
                "todos": [
                    {"text": "A1", "phase": "A", "status": "completed"},
                    {"text": "B1", "phase": "B", "status": "pending"},
                    {"text": "A2", "phase": "A", "status": "in_progress"},
                ]
            }),
        )
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            _todos_command(state)
        text = out.getvalue()
        self.assertEqual(text.count("  A "), 1)
        self.assertEqual(text.count("  B "), 1)
        self.assertIn("[x] 1. A1", text)
        self.assertIn("[>] 3. A2", text)

    def test_todos_command_says_empty_when_session_not_found(self) -> None:
        import contextlib
        import io
        from types import SimpleNamespace

        from aaa.cli.commands import _todos_command

        def boom(session_id=None):
            raise Exception("Session not found")

        state = SimpleNamespace(session_id="s", runnable=SimpleNamespace(get_session_state=boom))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            _todos_command(state)
        text = out.getvalue()
        self.assertIn("暂无任务清单", text)
        self.assertNotIn("命令失败", text)
