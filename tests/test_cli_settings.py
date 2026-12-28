"""设置面板：6 页签全覆盖门禁、常用/高级折叠、子菜单与实时预览、独立行编辑、搜索落地与渲染。"""

import unittest
from types import SimpleNamespace

from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from aaa.cli import settings_view as sv
from aaa.cli.commands import settings as settings_cmd
from aaa.cli.ui import display_width
from aaa.config.settings import BY_PATH, KEYS, Settings


def _state(settings):
    channel = SimpleNamespace(name="local", id="local")
    model = SimpleNamespace(id="m")
    return SimpleNamespace(
        settings=settings,
        selection=lambda: (channel, model),
        window=lambda: 128_000,
        mode="read-only",
    )


def _plain(rows):
    return ["".join(text for _style, text in row) for row in rows]


class CoverageAndRowsTest(unittest.TestCase):
    def setUp(self):
        self.settings = Settings()

    def test_six_tabs_cover_every_setting_key_without_omission_or_duplicate(self):
        """门禁：除 `/permissions` 独占键外，config.settings.KEYS 100% 映射到 6 个页签，无遗漏、无重复。"""
        seen = []
        for tab_id, _label, _icon in sv.TABS:
            common, advanced = sv._tab_keys(self.settings, tab_id)
            seen.extend(k.path for k in (*common, *advanced))
        all_paths = [k.path for k in KEYS if k.path not in sv.EXCLUDED_KEYS]
        self.assertEqual(len(seen), len(set(seen)), "存在重复归属的配置键")
        self.assertEqual(set(seen), set(all_paths), "存在未归属页签的配置键")
        # 权限与审批键由 /permissions 独占，绝不在 /config 重复出现。
        for excluded in ("boundary.default_mode", "boundary.default_approval"):
            self.assertNotIn(excluded, seen)
        # 明确检查此前遗漏的键已全部纳管。
        for path in ("knowledge.source", "knowledge.vector_db", "images.max_per_request", "cli.confirm_detail"):
            self.assertIn(path, seen)

    def test_advanced_section_collapsed_by_default_and_penetrated_by_search(self):
        view = sv.View(tab="ui")
        rows = sv.build_rows(self.settings, view)
        paths = [r.path for r in rows if r.kind == "item"]
        toggles = [r for r in rows if r.kind == "toggle"]
        self.assertEqual(len(toggles), 1)
        self.assertIn("▸ 高级调优", toggles[0].label)
        self.assertIn("ui.theme", paths)
        self.assertNotIn("ui.toolbar_width", paths)

        # 展开后高级项出现。
        view.expanded_tabs.add("ui")
        expanded_paths = [r.path for r in sv.build_rows(self.settings, view) if r.kind == "item"]
        self.assertIn("ui.toolbar_width", expanded_paths)

        # 未展开时全局搜索仍可穿透命中高级项。
        search_view = sv.View(query="toolbar_width")
        search_paths = [r.path for r in sv.build_rows(self.settings, search_view) if r.kind == "item"]
        self.assertEqual(search_paths, ["ui.toolbar_width"])

    def test_move_skips_headers_and_wraps(self):
        view = sv.View(tab="ui")
        rows = sv.build_rows(self.settings, view)
        sv.ensure_selection(rows, view)
        first = view.selected
        sv.move(rows, view, 1)
        self.assertNotEqual(view.selected, first)
        sv.move(rows, view, -1)
        self.assertEqual(view.selected, first)
        sv.move(rows, view, -1)
        self.assertNotEqual(view.selected, first)

    def test_adaptive_tab_bar_never_drops_tabs_on_narrow_terminal(self):
        view = sv.View(tab="ui")
        rows = sv.build_rows(self.settings, view)
        line = "".join(text for _style, text in sv._tab_line(self.settings, view, rows, 50))
        self.assertIn("外观", line)
        for _tab_id, _label, icon in sv.TABS:
            self.assertIn(icon, line)

    def test_choices_for_enums_and_readonly_keys(self):
        self.assertTrue(len(sv.choices_for(self.settings.keys_of("ui")[0])) >= 5)
        mem_source = next(k for k in KEYS if k.path == "memory.source")
        kb_source = next(k for k in KEYS if k.path == "knowledge.source")
        self.assertEqual(sv.choices_for(mem_source), [])
        self.assertEqual(sv.choices_for(kb_source), [])
        log_level = next(k for k in KEYS if k.path == "log.level")
        self.assertEqual(sv.choices_for(log_level), ["DEBUG", "INFO", "WARNING", "ERROR"])

    def test_log_level_validation_and_normalization_live_in_settings(self):
        with self.assertRaises(ValueError):
            self.settings.set("log.level", "BOGUS")
        self.settings.set("log.level", "debug")
        self.assertEqual(self.settings.get("log.level"), "DEBUG")
        self.settings.set("log.level", " warning ")
        self.assertEqual(self.settings.get("log.level"), "WARNING")

        loaded = Settings({"log.level": "error"})
        self.assertEqual(loaded.get("log.level"), "ERROR")
        self.assertEqual(loaded.warnings, [])

        invalid = Settings({"log.level": "BOGUS"})
        self.assertEqual(invalid.get("log.level"), "INFO")
        self.assertTrue(any("log.level" in w for w in invalid.warnings))

    def test_key_schema_drives_readonly_hidden_and_option_descriptions(self):
        # hidden 与 readonly_hint 由 Key 规范驱动，keys_of 与 set_setting 共用同一真源。
        self.assertEqual(sv.EXCLUDED_KEYS, frozenset(k.path for k in KEYS if k.hidden))
        self.assertEqual(self.settings.keys_of("boundary"), [])
        self.assertNotIn("memory.source", {k.path for k in self.settings.keys_of("memory")})
        self.assertNotIn("knowledge.source", {k.path for k in self.settings.keys_of("knowledge")})

        state = _state(self.settings)
        for path, expected_cmd in (
            ("memory.source", "/memory"),
            ("knowledge.source", "/knowledge"),
            ("boundary.default_mode", "/permissions"),
            ("boundary.default_approval", "/permissions"),
        ):
            ok, msg = settings_cmd.set_setting(state, path, "anything")
            self.assertFalse(ok)
            self.assertEqual(msg, BY_PATH[path].readonly_hint)
            self.assertIn(expected_cmd, msg)

        # 主题与动画选项说明均来自 Key.option_descriptions。
        theme_key = BY_PATH["ui.theme"]
        self.assertEqual(
            sv.option_description("ui.theme", "default", default_value=theme_key.default),
            "默认深色配色（默认）",
        )
        self.assertEqual(
            sv.option_description("ui.theme", "neon", default_value=theme_key.default),
            "霓虹深色配色（品红 / 青色点缀）",
        )

        anim_key = BY_PATH["ui.banner_animation"]
        anim_choices = settings_cmd.animation_choices(state)
        self.assertEqual(anim_choices["default"], "默认")
        self.assertEqual(
            sv.option_description("ui.banner_animation", "default", default_value=anim_key.default),
            "默认",
        )
        for name, desc in anim_key.option_descriptions:
            self.assertEqual(
                sv.option_description("ui.banner_animation", name, default_value=anim_key.default),
                desc,
            )
            if name in anim_choices:
                self.assertEqual(anim_choices[name], desc)


class RenderTest(unittest.TestCase):
    def setUp(self):
        self.settings = Settings()

    def _lines(self, view, columns=100, rows=30):
        return _plain(sv.render(self.settings, _state(self.settings), view, columns, rows))

    def test_panel_is_exactly_terminal_width_and_uses_readable_key_names(self):
        lines = self._lines(sv.View(tab="ui"))
        self.assertEqual(len(lines), 30)
        for line in lines:
            self.assertEqual(display_width(line), 100)
        self.assertIn("设置", lines[0])
        self.assertIn("Enter 修改", lines[-2])
        self.assertNotIn("⏎", lines[-2])

    def test_row_displays_chinese_title_key_path_and_value(self):
        lines = self._lines(sv.View(tab="ui"))
        self.assertTrue(any("配色主题" in line and "ui.theme" in line and "default" in line for line in lines))

    def test_appearance_preview_preserves_theme_styles(self):
        rendered = sv.render(self.settings, _state(self.settings), sv.View(tab="ui"), 100, 30)
        preview_row = next(row for row in rendered if any("预览" in text for _s, text in row))
        styles = {style for style, text in preview_row if text.strip()}
        self.assertTrue(any(s.startswith("class:status.") for s in styles), f"预览行丢失状态条着色：{styles}")

    def test_preview_only_on_appearance_tab(self):
        ui = self._lines(sv.View(tab="ui"))
        model = self._lines(sv.View(tab="model"))
        self.assertTrue(any("预览" in line for line in ui))
        self.assertFalse(any("预览" in line for line in model))

    def test_search_bar_shows_query_and_tab_counts(self):
        lines = self._lines(sv.View(query="banner"))
        self.assertIn("搜索：", lines[3])
        self.assertIn("banner", lines[3])
        self.assertIn("外观(", lines[1])

    def test_description_mentions_path_default_and_apply(self):
        lines = self._lines(sv.View(tab="ui"))
        self.assertTrue(any("ui.theme" in line and "默认" in line and "生效" in line for line in lines))


class InteractiveRunTest(unittest.TestCase):
    def _run(self, keys: str, settings: Settings | None = None, runtime_choices=None):
        s = settings or Settings()
        st = _state(s)
        applied = []

        def fake_apply(_state_arg, path, raw):
            try:
                s.set(path, raw)
            except ValueError as exc:
                return False, str(exc)
            applied.append((path, raw))
            return True, f"{path} = {raw}"

        with create_pipe_input() as source, create_app_session(input=source, output=DummyOutput()):
            source.send_text(keys)
            changed = sv.run(st, fake_apply, theme="default", runtime_choices=runtime_choices)
        return s, applied, changed

    def test_enum_opens_submenu_and_escape_reverts_without_saving(self):
        # 第一项是 ui.theme：Enter 打开子菜单，↓ 移到 contrast，Esc 撤销取消，再 Esc 关闭。
        s, applied, changed = self._run("\r\x1b[B\x1b\x1b")
        self.assertEqual(s.get("ui.theme"), "default")
        self.assertEqual(applied, [])
        self.assertEqual(changed, {})

    def test_enum_submenu_enter_saves_selected_option(self):
        # ui.theme：Enter 打开子菜单，↓ 移到 contrast，Enter 确认，Esc 关闭。
        s, applied, changed = self._run("\r\x1b[B\r\x1b")
        self.assertEqual(s.get("ui.theme"), "contrast")
        self.assertEqual(applied, [("ui.theme", "contrast")])
        self.assertIn("ui.theme", changed)

    def test_bool_toggles_in_place_with_space(self):
        # 移到外观页的 ui.images（bool，默认 True）：按索引下移 + Space 翻转，Esc 关闭。
        steps = sv.COMMON_KEYS["ui"].index("ui.images")
        s, applied, _changed = self._run("\x1b[B" * steps + " \x1b")
        self.assertFalse(s.get("ui.images"))
        self.assertEqual(applied, [("ui.images", "false")])

    def test_text_editor_supports_cursor_movement_and_empty_resets_default(self):
        # 搜索 ui.logo → Enter 打开编辑框 → Ctrl-U 清空 → 输入 "Ω" → Enter 保存 →
        # 再 Enter 打开 → Ctrl-U 清空 → 直接 Enter 恢复默认 "α" → Esc 退出搜索 → Esc 关闭。
        s, applied, _changed = self._run("ui.logo\r\x15Ω\r\r\x15\r\x1b\x1b")
        self.assertEqual(s.get("ui.logo"), "α")
        self.assertEqual(applied, [("ui.logo", "Ω"), ("ui.logo", "α")])

    def test_search_escape_lands_on_matched_tab_and_expands_advanced(self):
        # 搜索高级键 ui.toolbar_width → Esc 退出搜索（应落在外观页且展开高级区、保持选中）→
        # Enter 打开其文本编辑框 → Ctrl-U 清空 → 输入 64 → Enter 保存 → Esc 关闭。
        s, applied, _changed = self._run("toolbar_width\x1b\r\x1564\r\x1b")
        self.assertEqual(s.get("ui.toolbar_width"), 64)
        self.assertEqual(applied, [("ui.toolbar_width", "64")])


if __name__ == "__main__":
    unittest.main()
