"""Native menu input remains usable inside the already-running REPL loop."""

import unittest

import questionary
from prompt_toolkit.application import create_app_session
from prompt_toolkit.completion import Completion
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput
from prompt_toolkit.styles import merge_styles
from prompt_toolkit.styles.defaults import default_ui_style

from aaa.cli import picker
from aaa.cli.commands import _animation_items, _ask_menu
from aaa.cli.ui import (
    COMMANDS,
    GLYPH,
    ICONS,
    completion_rows,
    display_width,
    report_lines,
    style_for,
)


class PickerTests(unittest.TestCase):
    def test_help_disclosure(self):
        import contextlib
        import io
        from types import SimpleNamespace

        from aaa.cli.commands import handle_command

        state = SimpleNamespace(completer=SimpleNamespace(extra_commands=[("/plan", "规划")]))
        for text in ("/help", "/help all", "/help unknown"):
            with contextlib.redirect_stdout(io.StringIO()) as out:
                self.assertTrue(handle_command(state, text))
            if text == "/help":
                self.assertIn("/help all", out.getvalue())
                self.assertNotIn("/plan", out.getvalue())
            elif text == "/help all":
                self.assertIn("/plan", out.getvalue())
                self.assertIn("/insight", out.getvalue())
            else:
                self.assertIn("用法", out.getvalue())

    def choose(self, keys: str, **kwargs):
        with create_pipe_input() as source, create_app_session(input=source, output=DummyOutput()):
            source.send_text(keys)
            return picker.choose(
                "选择",
                [
                    picker.Item("alpha", "alpha", "第一项"),
                    picker.Item("beta", "beta", "第二项"),
                    picker.Item("gamma", "gamma"),
                ],
                **kwargs,
            )

    def test_down_moves_selection_and_enter_confirms(self):
        self.assertEqual(self.choose("\x1b[B\r"), "beta")
        self.assertEqual(self.choose("\x1b[B\x1b[A\x1b[A\r"), "gamma")

    def test_typing_filters_and_escape_clears_query_before_back(self):
        self.assertEqual(self.choose("ga\r"), "gamma")
        # 有筛选词时首次 Esc 清空筛选词，不退出选择器；再按回车选中恢复后的首项。
        self.assertEqual(self.choose("ga\x1b\r"), "gamma")
        # 筛选词为空时 Esc 返回 BACK。
        self.assertEqual(self.choose("\x1b"), picker.BACK)
        self.assertEqual(self.choose("\x03"), picker.ABORT)

    def test_tab_does_not_confirm_selection(self):
        # 统一按键契约：Tab 不再等价于 Enter 确认，必须按 Enter 才提交。
        self.assertEqual(self.choose("\t\x1b[B\r"), "beta")

    def test_choose_many_toggles_with_space_and_confirms_with_enter(self):
        items = [
            picker.Item("a", "alpha"),
            picker.Item("b", "beta"),
            picker.Item("c", "gamma"),
        ]
        with create_pipe_input() as source, create_app_session(input=source, output=DummyOutput()):
            # 初始勾选 a；Space 取消 a，↓ 到 b 按 Space 勾选，↓ 到 c 按 Space 勾选，Enter 确认。
            source.send_text(" \x1b[B \x1b[B \r")
            result = picker.choose_many("多选", items, checked=["a"])
        self.assertEqual(result, ["b", "c"])

    def test_choose_many_resident_mode_toggles_live_and_exits_on_escape(self):
        items = [picker.Item("a", "alpha"), picker.Item("b", "beta")]
        calls = []
        state = {"a": True, "b": False}

        def toggle(value):
            state[value] = not state[value]
            calls.append((value, state[value]))
            return state[value]

        with create_pipe_input() as source, create_app_session(input=source, output=DummyOutput()):
            source.send_text(" \x1b[B \x1b")
            result = picker.choose_many("驻留开关", items, checked=["a"], on_toggle=toggle)
        self.assertEqual(calls, [("a", False), ("b", True)])
        self.assertEqual(result, ["b"])

    def test_text_prompt_returns_default_edit_secret_and_back(self):
        def ask(keys: str, default: str = "", secret: bool = False):
            with create_pipe_input() as source, create_app_session(input=source, output=DummyOutput()):
                source.send_text(keys)
                return picker.ask_text("值", default=default, secret=secret)

        self.assertEqual(ask("hello\r"), "hello")
        self.assertEqual(ask("secret123\r", secret=True), "secret123")
        self.assertEqual(ask("\r", "d"), "d")
        self.assertEqual(ask("\x1b"), picker.BACK)
        self.assertEqual(ask("\x03"), picker.ABORT)

    def test_animation_menu_lists_discovered_animations(self):
        by_name = {item.value: item for item in _animation_items()}
        names = list(by_name)
        self.assertIn("default", names)
        self.assertIn("sharingan", names)
        self.assertEqual(names, sorted(names))
        self.assertEqual(by_name["sharingan"].description, "写轮眼，启动！")
        self.assertEqual(by_name["default"].description, "默认")

    def test_row_fragments_never_exceed_the_terminal_width(self):
        items = [
            picker.Item("approval", "boundary.command_approval = always", "命令类工具的审批策略（always=每条都问，dangerous=仅危险命令）"),
            picker.Item("logo", "α", "另一段明显更长的说明文字，用来覆盖短标签补齐到长标签列宽的情况"),
        ]
        for width in (12, 34, 40, 60):
            label_width = min(
                max(display_width(item.label) for item in items),
                max(8, width // 2),
            )
            for item in items:
                for selected in (False, True):
                    with self.subTest(width=width, label=item.label, selected=selected):
                        fragments = picker.row_fragments(item, selected, width, label_width)
                        line = "".join(text for _, text in fragments)
                        self.assertLessEqual(display_width(line), width)

    def test_empty_choice_list_returns_back_without_opening_an_app(self):
        self.assertEqual(picker.choose("空", []), picker.BACK)

    def test_page_down_moves_past_a_full_screen(self):
        with create_pipe_input() as source, create_app_session(input=source, output=DummyOutput()):
            source.send_text("\x1b[6~\r")
            result = picker.choose(
                "翻页",
                [picker.Item(index, f"item-{index}") for index in range(20)],
            )
        self.assertEqual(result, 10)


class AsyncMenuTest(unittest.IsolatedAsyncioTestCase):
    async def test_picker_runs_inside_a_running_loop(self):
        with create_pipe_input() as source, create_app_session(input=source, output=DummyOutput()):
            source.send_text("\x1b[B\r")
            result = picker.choose(
                "选择",
                [picker.Item("first", "first"), picker.Item("second", "second")],
            )
        self.assertEqual(result, "second")

    async def test_selects_nondefault_choice_inside_running_loop(self):
        with create_pipe_input() as source, create_app_session(input=source, output=DummyOutput()):
            question = questionary.select("选择", choices=["first", "second"])
            source.send_text("\x1b[B\r")
            self.assertEqual(_ask_menu(question), "second")

    async def test_escape_and_interrupt_cancel_without_leaving_repl_loop(self):
        for key in ("\x1b", "\x03"):
            with self.subTest(key=key), create_pipe_input() as source, create_app_session(
                input=source, output=DummyOutput()
            ):
                question = questionary.select("选择", choices=["first", "second"])
                source.send_text(key)
                self.assertIsNone(_ask_menu(question))


class CompletionRowsTest(unittest.TestCase):
    """补全菜单：指针、对齐列与滚动条。"""

    def _items(self, count=3):
        return [
            Completion(f"/cmd{index}", start_position=0, display_meta=f"说明{index}")
            for index in range(count)
        ]

    def _plain(self, rows):
        return ["".join(text for _, text in row) for row in rows]

    def test_pointer_marks_current_row_and_meta_column_lines_up(self):
        rows = completion_rows(self._items(), 1, 60, 10)
        plain = self._plain(rows)
        self.assertTrue(plain[1].startswith(f"{GLYPH['pointer']} "))
        self.assertFalse(plain[0].startswith(GLYPH["pointer"]))
        self.assertEqual(len({line.index("说明") for line in plain}), 1)

    def test_rows_fill_the_width_and_carry_a_scrollbar(self):
        rows = completion_rows(self._items(30), 25, 80, 10)
        self.assertEqual(len(rows), 10)
        for row in rows:
            self.assertEqual(display_width("".join(text for _, text in row)), 80)
        self.assertTrue(self._plain(rows)[-1].startswith(f"{GLYPH['pointer']} "))
        self.assertIn("█", [row[-1][1] for row in rows])

    def test_without_a_selection_no_row_gets_the_pointer(self):
        rows = completion_rows(self._items(), None, 60, 10)
        self.assertFalse(any(text.startswith(GLYPH["pointer"]) for _, text in rows[0]))

    def test_fuzzy_highlight_survives_selection_and_width_limit(self):
        from aaa.cli.completer import _prefix_completion

        item = _prefix_completion("alpha-long-file-name", "ap", "文件")
        row = completion_rows([item], 0, 24)[0]
        matches = "".join(text for style, text in row if "class:completion.match" in style)
        self.assertEqual(matches, "ap")
        self.assertLessEqual(display_width("".join(text for _, text in row)), 24)

    def test_selected_row_uses_color_not_reverse_video(self):
        # prompt_toolkit 自带样式给 completion.current 加了 reverse；必须显式关掉。
        for theme in ("default", "contrast", "neon"):
            with self.subTest(theme=theme):
                merged = merge_styles([default_ui_style(), style_for(theme)])
                attrs = merged.get_attrs_for_style_str("class:completion-menu.completion.current")
                self.assertFalse(attrs.reverse)
                self.assertEqual(attrs.bgcolor, "default")
                self.assertTrue(attrs.bold)

class CommandIconTest(unittest.TestCase):
    def test_every_command_has_an_icon_outside_ascii_mode(self):
        if not ICONS:
            self.skipTest("ASCII 模式不显示图标")
        missing = [name for name, *_ in COMMANDS if name not in ICONS]
        self.assertEqual(missing, [])
        self.assertIn("/plan", ICONS)
        self.assertTrue(all(len(icon.strip()) > 0 for icon in ICONS.values()))

class ReportLinesTest(unittest.TestCase):
    def _plain(self, rows):
        return ["".join(text for _, text in row) for row in rows]

    def test_panel_has_title_borders_and_footer_at_exact_width(self):
        rows = self._plain(report_lines("/trust", ["一", "二"], 0, 60, 10))
        self.assertEqual(len(rows), 10)
        for line in rows:
            self.assertEqual(display_width(line), 60)
        self.assertIn("/trust", rows[0])
        self.assertTrue(rows[0].startswith("╭"))
        self.assertTrue(rows[-1].startswith("╰"))
        self.assertIn("Esc 关闭", rows[-2])

    def test_scroll_clamps_and_footer_shows_range(self):
        lines = [f"第 {index} 行" for index in range(40)]
        rows = self._plain(report_lines("/usage", lines, 0, 80, 12))
        self.assertIn("1–8/40", rows[-2])
        rows = self._plain(report_lines("/usage", lines, 35, 80, 12))
        self.assertIn("33–40/40", rows[-2])
        rows = self._plain(report_lines("/usage", lines, 999, 80, 12))
        self.assertIn("33–40/40", rows[-2])

    def test_empty_lines_keep_the_frame(self):
        rows = self._plain(report_lines("/x", [], 0, 40, 7))
        self.assertEqual(len(rows), 7)
        self.assertTrue(all(display_width(line) == 40 for line in rows))


class PickerHeaderAndHighlightTest(unittest.TestCase):
    """分组标题条目：不可选、导航跳过、筛选保留命中分组；命中字符高亮。"""

    def _choose(self, keys: str, items, **kwargs):
        with create_pipe_input() as source, create_app_session(input=source, output=DummyOutput()):
            source.send_text(keys)
            return picker.choose("分组", items, **kwargs)

    def test_headers_are_skipped_by_navigation(self):
        items = [
            picker.Item(None, "甲组", header=True),
            picker.Item("a", "alpha"),
            picker.Item(None, "乙组", header=True),
            picker.Item("b", "beta"),
        ]
        # 从 alpha 下移一次落在 beta（跳过标题），标题上按 Enter 无效果。
        self.assertEqual(self._choose("\r", items), "a")
        self.assertEqual(self._choose("\x1b[B\r", items), "b")
        self.assertEqual(self._choose("\x1b[B\x1b[A\r", items), "a")

    def test_filtered_groups_remain_contiguous(self):
        items = [
            picker.Item(None, "甲", header=True),
            picker.Item("a1", "x"),
            picker.Item("a2", "ax"),
            picker.Item(None, "乙", header=True),
            picker.Item("b1", "x"),
        ]
        chooser = picker._Chooser("分组", items, None, "")
        chooser.type_text("x")
        self.assertEqual([item.label for item in chooser.filtered], ["甲", "x", "ax", "乙", "x"])

    def test_filter_keeps_groups_with_hits(self):
        items = [
            picker.Item(None, "甲组", header=True),
            picker.Item("a", "alpha"),
            picker.Item(None, "乙组", header=True),
            picker.Item("b", "beta"),
        ]
        chooser = picker._Chooser("分组", items, None, "")
        chooser.type_text("alp")
        self.assertEqual([item.label for item in chooser.filtered], ["甲组", "alpha"])
        chooser.type_text("zz")
        self.assertEqual([item.label for item in chooser.filtered], [])
        self.assertIsNone(chooser.current())

    def test_row_fragments_highlight_matched_chars(self):
        item = picker.Item("a", "alpha")
        chooser = picker._Chooser("分组", [item], None, "")
        chooser.type_text("lp")
        fragments = picker.row_fragments(item, False, 40, 20, chooser._indices[id(item)])
        matched = "".join(text for style, text in fragments if style == "class:picker.match")
        self.assertEqual(matched, "lp")

    def test_score_returns_match_indices(self):
        self.assertEqual(picker._score("alpha", "lp"), ((0, 1), {1, 2}))
        self.assertEqual(picker._score("alpha", "ap"), ((1, 2), {0, 2}))
        self.assertIsNone(picker._score("alpha", "zq"))


class SlashCommandUxTest(unittest.TestCase):
    """补全动态状态、子命令补全、/session 直达与 /plugin 驻留批量开关。"""

    def test_completer_subcommands_and_live_status_descriptions(self):
        from prompt_toolkit.document import Document

        from aaa.cli.completer import SlashCompleter
        from aaa.config.settings import Settings

        completer = SlashCompleter(
            [],
            Settings(),
            extra_commands=[("/plan", "[工作模式] 先规划后执行")],
            status_provider=lambda: {
                "mode": "workspace-write",
                "approval": "hitl",
                "memory": "miniviking",
                "knowledge": "内置",
                "work_mode": "plan",
            },
        )
        for prefix, expected in (
            ("/session ", {"rename", "delete", "results"}),
            ("/mcp ", {"add", "remove", "test"}),
            ("/usage ", {"day", "3d", "week", "month", "all"}),
        ):
            got = {item.text for item in completer.get_completions(Document(prefix), None)}
            self.assertEqual(got, expected, prefix)

        model_args = {item.text for item in completer.get_completions(Document("/model "), None)}
        self.assertIn("types", model_args)
        self.assertNotIn("roles", model_args)

        # /config 三级渐进：start 主键 → 分组 → 组内键名；未带「.」不倾泻键名。
        self.assertIn("start", {i.text for i in completer.get_completions(Document("/config s"), None)})
        self.assertEqual(
            {i.text for i in completer.get_completions(Document("/config start"), None)}, {"start"},
        )
        names = {i.text for i in completer.get_completions(Document("/config start "), None)}
        self.assertLessEqual({"default", "sharingan", "skyblock"}, names)
        self.assertTrue({i.display_meta_text for i in completer.get_completions(Document("/config start "), None)}
                        & {"空岛"})
        self.assertEqual(
            {i.text for i in completer.get_completions(Document("/config start sky"), None)}, {"skyblock"},
        )
        self.assertNotIn("start", {i.text for i in completer.get_completions(Document("/config start "), None)})
        empty = {i.text for i in completer.get_completions(Document("/config "), None)}
        self.assertIn("start", empty)
        self.assertIn("ui.", empty)
        self.assertNotIn("ui.startup_info", empty)
        self.assertEqual(
            {i.text for i in completer.get_completions(Document("/config ui"), None)}, {"ui."},
        )
        self.assertIn(
            "ui.startup_info", {i.text for i in completer.get_completions(Document("/config ui."), None)},
        )
        self.assertEqual(
            {i.text for i in completer.get_completions(Document("/config ui.s"), None)},
            {"ui.startup_info", "ui.status_detail"},
        )

        top = {
            item.text: item.display_meta_text
            for item in completer.get_completions(Document("/"), None)
        }
        self.assertNotIn("当前：", top["/permissions"])  # 权限值由状态条常驻显示，补全不再重复
        self.assertNotIn("/mode", top)
        self.assertNotIn("/approval", top)
        self.assertEqual(set(top), set("/new /session /model /provide /permissions /config /export /exit".split()))
        top = {item.text: item.display_meta_text for prefix in ("/me", "/kn", "/pl")
               for item in completer.get_completions(Document(prefix), None)}
        self.assertIn("当前：miniviking", top["/memory"])
        self.assertIn("当前：内置", top["/knowledge"])
        self.assertIn("当前激活", top["/plan"])

    def test_session_direct_switch_and_no_arg_rename_delete(self):
        import contextlib
        import io
        from types import SimpleNamespace
        from unittest import mock

        from aaa.cli.commands import handle_command
        from aaa.cli.commands import session as session_cmd
        from aaa.config.settings import Settings

        s1 = SimpleNamespace(session_id="s1", session_data={"session_name": "当前标题"}, updated_at=2)
        s2 = SimpleNamespace(session_id="s2", session_data={"session_name": "旧会话"}, updated_at=1)
        renamed = []
        deleted = []
        selected = []
        db = SimpleNamespace(
            rename_session=lambda sid, stype, title: renamed.append((sid, title)),
            delete_session=lambda session_id: deleted.append(session_id),
        )
        state = SimpleNamespace(
            settings=Settings(),
            session_id="s1",
            runnable=SimpleNamespace(db=db),
            select_session=lambda sess: (selected.append(sess.session_id), setattr(state, "session_id", sess.session_id)),
        )

        # /session 裸命令直接打开会话列表并切换（不经过五选一中转）。
        buf = io.StringIO()
        with mock.patch.object(session_cmd, "list_sessions", return_value=[s1, s2]), \
                mock.patch.object(session_cmd, "_menu", return_value=s2) as menu_mock, \
                contextlib.redirect_stdout(buf):
            self.assertTrue(handle_command(state, "/session"))
        self.assertEqual(menu_mock.call_args.args[1], "切换会话")
        self.assertEqual(selected, ["s2"])
        self.assertIn("已切换会话：s2", buf.getvalue())

        # /session rename 无参弹输入框并预填当前标题。
        state.session_id = "s1"
        buf = io.StringIO()
        with mock.patch.object(session_cmd, "list_sessions", return_value=[s1, s2]), \
                mock.patch.object(session_cmd, "_ask_value", return_value="改后标题") as ask_mock, \
                contextlib.redirect_stdout(buf):
            self.assertTrue(handle_command(state, "/session rename"))
        self.assertEqual(ask_mock.call_args.kwargs.get("default"), "当前标题")
        self.assertEqual(renamed, [("s1", "改后标题")])

        # /session delete 无参直接弹可删会话列表并确认删除。
        buf = io.StringIO()
        with mock.patch.object(session_cmd, "list_sessions", return_value=[s1, s2]), \
                mock.patch.object(session_cmd, "_menu", return_value=s2), \
                mock.patch.object(session_cmd, "_confirm", return_value=True), \
                mock.patch.object(session_cmd.index, "forget"), \
                contextlib.redirect_stdout(buf):
            self.assertTrue(handle_command(state, "/session delete"))
        self.assertEqual(deleted, ["s2"])
        self.assertIn("已删除会话：s2", buf.getvalue())

    def test_plugin_resident_batch_toggle_reports_net_changes(self):
        import contextlib
        import io
        from pathlib import Path
        from types import SimpleNamespace
        from unittest import mock

        from aaa.cli.commands import extensions as ext_cmd
        from aaa.cli.commands import handle_command
        from aaa.config.settings import Settings
        from aaa.plugins import SkillPack

        pack = SkillPack(name="p1", description="技能包", path=Path("/tmp/p1"), members=("s1",), enabled=True)
        ext = SimpleNamespace(name="mcp1", path=Path("/tmp/mcp1"), enabled=False, source="user")
        state = SimpleNamespace(
            settings=Settings(),
            plugin_extensions=[ext],
            skill_pack_info=[pack],
        )

        def fake_choose_many(title, items, *, checked=(), on_toggle=None, **_kwargs):
            selectable = [it for it in items if not it.header]
            # 停用 p1、启用 mcp1。
            on_toggle(selectable[0].value)
            on_toggle(selectable[1].value)
            return []

        buf = io.StringIO()
        with mock.patch.object(ext_cmd, "_file_modes", return_value=[]), \
                mock.patch.object(ext_cmd, "toggle_extension", side_effect=[False, True]), \
                mock.patch.object(ext_cmd.picker, "choose_many", side_effect=fake_choose_many), \
                contextlib.redirect_stdout(buf):
            self.assertTrue(handle_command(state, "/plugin"))
        out = buf.getvalue()
        self.assertIn("已调整 2 项", out)
        self.assertIn("启用：mcp1", out)
        self.assertIn("停用：p1", out)
        self.assertIn("重启后生效", out)
