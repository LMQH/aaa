"""运行过程显露体系、Agno 全量事件消费与 Ctrl-O 时间线抽屉的回归测试。"""

from __future__ import annotations

import contextlib
import io
import json
import unittest
from types import SimpleNamespace

from agno.models.message import Citations, UrlCitation
from agno.models.response import ToolExecution
from agno.run import agent as agent_events

from aaa.cli.controller import Controller
from aaa.cli.run import HumanEmitter, JsonEmitter, PlainEmitter, _drain
from aaa.cli.settings_view import COMMON_KEYS
from aaa.cli.tool_details import ToolDetails
from aaa.cli.ui import GLYPH, THEME_TOKENS, TOKENS, token_ansi
from aaa.config.settings import APPLY_IMMEDIATE, BY_PATH, coerce


def _plain(rows) -> str:
    return "\n".join(text for _, text in rows)


class _RecordingEmitter:
    """记录 _drain 发出的一切交互态事件，便于直接断言消费结果。"""

    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    def event(self, kind: str, **data) -> None:
        self.events.append((kind, data))

    def ask_approval(self, *args, **kwargs) -> bool:
        return False

    def close(self) -> None:
        pass


class _FakeAgent:
    def __init__(self, model_id: str = "primary-model") -> None:
        self.model = SimpleNamespace(id=model_id)
        self.tools = []

    def cancel_run(self, run_id=None) -> None:
        pass


class DisclosureSettingsTest(unittest.TestCase):
    """三独立显露配置与预览行数上限：键表、默认值、校验与 /config 外观页排布。"""

    def test_disclosure_keys_and_defaults(self) -> None:
        thinking = BY_PATH["ui.thinking_detail"]
        tool = BY_PATH["ui.tool_detail"]
        activity = BY_PATH["ui.activity_detail"]
        preview = BY_PATH["ui.tool_preview_lines"]

        self.assertEqual(thinking.default, "summary")
        self.assertEqual(thinking.apply, APPLY_IMMEDIATE)
        self.assertEqual(coerce(thinking, "off"), "off")
        self.assertEqual(coerce(thinking, "full"), "full")
        with self.assertRaises(ValueError):
            coerce(thinking, "raw")

        self.assertEqual(tool.default, "compact")
        self.assertEqual(coerce(tool, "minimal"), "minimal")
        self.assertEqual(coerce(tool, "verbose"), "verbose")

        self.assertEqual(activity.default, "compact")
        self.assertEqual(coerce(activity, "off"), "off")
        self.assertEqual(coerce(activity, "verbose"), "verbose")

        self.assertEqual(preview.default, 8)
        self.assertEqual(coerce(preview, "12"), 12)
        with self.assertRaises(ValueError):
            coerce(preview, "0")

    def test_settings_view_common_and_advanced_placement(self) -> None:
        ui_common = COMMON_KEYS["ui"]
        self.assertIn("ui.thinking_detail", ui_common)
        self.assertIn("ui.tool_detail", ui_common)
        self.assertIn("ui.activity_detail", ui_common)
        self.assertNotIn("ui.tool_preview_lines", ui_common)

    def test_theme_tokens_include_thinking_and_guide(self) -> None:
        self.assertIn("thinking", TOKENS)
        self.assertIn("guide", TOKENS)
        for name in THEME_TOKENS:
            self.assertTrue(token_ansi("thinking", name, italic=True))
            self.assertTrue(token_ansi("guide", name))
        # 高对比主题不输出斜体 SGR
        self.assertNotIn("\x1b[3m", token_ansi("thinking", "contrast", italic=True))
        self.assertIn("\x1b[3m", token_ansi("thinking", "default", italic=True))


class AgnoEventConsumptionTest(unittest.TestCase):
    """_drain 消费 Agno 双推理通道、压缩、记忆、钩子、Fallback、指标与引用。"""

    def _run_events(self, events: list, emitter, model_id: str = "primary-model") -> dict:
        return _drain(
            _FakeAgent(model_id),
            lambda: iter(events),
            session_id="s1",
            approved=set(),
            render=emitter,
            user_id="u1",
            judge_base=None,
            judge_mode="workspace-write",
            confirm_detail=False,
            handle=None,
        )

    def test_native_reasoning_multi_segment_and_redacted(self) -> None:
        tool = ToolExecution(tool_call_id="c1", tool_name="read_file", tool_args={"path": "a.py"}, result="ok")
        events = [
            agent_events.ModelRequestStartedEvent(model="primary-model", model_provider="openai"),
            agent_events.RunContentEvent(content=None, reasoning_content="第一段"),
            agent_events.RunContentEvent(content=None, reasoning_content="思考"),
            agent_events.ToolCallStartedEvent(tool=tool),
            agent_events.ToolCallCompletedEvent(tool=tool),
            agent_events.RunContentEvent(content=None, reasoning_content="Eo0BCkYICxgCKk" * 5),
            agent_events.RunContentEvent(content="最终回复"),
            agent_events.RunCompletedEvent(content="最终回复"),
        ]
        rec = _RecordingEmitter()
        self._run_events(events, rec)

        dones = [d for k, d in rec.events if k == "reasoning_done"]
        self.assertEqual(len(dones), 2)
        self.assertEqual(dones[0]["text"], "第一段思考")
        self.assertFalse(dones[0]["redacted"])
        self.assertTrue(dones[1]["redacted"])
        self.assertEqual(dones[1]["text"], "")

        kinds = [k for k, _ in rec.events]
        # 第一段思考在工具开始前收束，第二段思考在正文输出前收束
        self.assertLess(kinds.index("reasoning_done"), kinds.index("tool_start"))
        last_done = len(kinds) - 1 - kinds[::-1].index("reasoning_done")
        self.assertLess(last_done, kinds.index("content"))

    def test_agno_step_reasoning_channel_deduplicates_delta(self) -> None:
        step = SimpleNamespace(title="分析", reasoning="先查配置")
        events = [
            agent_events.ReasoningStartedEvent(),
            agent_events.ReasoningContentDeltaEvent(reasoning_content="分析：先查配置"),
            agent_events.ReasoningStepEvent(content=step, reasoning_content="分析：先查配置\n补充细节"),
            agent_events.ReasoningCompletedEvent(),
            agent_events.RunContentEvent(content="完成"),
            agent_events.RunCompletedEvent(content="完成"),
        ]
        rec = _RecordingEmitter()
        self._run_events(events, rec)
        done = next(d for k, d in rec.events if k == "reasoning_done")
        self.assertEqual(done["text"], "分析：先查配置\n补充细节")

    def test_activity_fallback_metrics_hooks_and_citations(self) -> None:
        citations = Citations(urls=[
            UrlCitation(title="Agno Docs", url="https://docs.agno.com"),
            UrlCitation(title="Agno Docs", url="https://docs.agno.com"),
        ])
        events = [
            agent_events.PreHookStartedEvent(pre_hook_name="recall_hook"),
            agent_events.PreHookCompletedEvent(pre_hook_name="recall_hook"),
            agent_events.CompactionStartedEvent(),
            agent_events.CompactionCompletedEvent(messages_compacted=12, tokens_before=90000, tokens_after=14000),
            agent_events.ModelRequestStartedEvent(model="fallback-model", model_provider="deepseek"),
            agent_events.RunContentEvent(content="正文", citations=citations),
            agent_events.ModelRequestCompletedEvent(
                model="fallback-model", input_tokens=12000, output_tokens=300,
                reasoning_tokens=500, cache_read_tokens=4000, time_to_first_token=0.7,
            ),
            agent_events.MemoryUpdateStartedEvent(),
            agent_events.MemoryUpdateCompletedEvent(memories=[SimpleNamespace(memory="用户偏好中文输出")]),
            agent_events.PostHookStartedEvent(post_hook_name="observe_hook"),
            agent_events.PostHookCompletedEvent(post_hook_name="observe_hook"),
            agent_events.CustomEvent(message="自定义进度"),
            agent_events.RunCompletedEvent(content="正文", citations=citations),
        ]
        rec = _RecordingEmitter()
        self._run_events(events, rec, model_id="primary-model")

        by_kind = {}
        for k, d in rec.events:
            by_kind.setdefault(k, []).append(d)

        self.assertEqual(len(by_kind["model_fallback"]), 1)
        self.assertEqual(by_kind["model_fallback"][0]["primary"], "primary-model")
        self.assertEqual(by_kind["model_fallback"][0]["model"], "fallback-model")

        self.assertEqual(by_kind["model_done"][0]["reasoning_tokens"], 500)
        self.assertEqual(by_kind["model_done"][0]["cache_read_tokens"], 4000)

        done_cats = [d["category"] for d in by_kind["activity_done"]]
        self.assertIn("compaction", done_cats)
        self.assertIn("memory", done_cats)
        self.assertIn("hook", done_cats)
        self.assertIn("custom", done_cats)

        # 引用在 RunCompleted 时去重输出一次
        self.assertEqual(len(by_kind["citations"]), 1)
        self.assertEqual(len(by_kind["citations"][0]["items"]), 1)

    def test_non_interactive_emitters_keep_contract_unchanged(self) -> None:
        events = [
            agent_events.PreHookStartedEvent(pre_hook_name="recall"),
            agent_events.PreHookCompletedEvent(pre_hook_name="recall"),
            agent_events.CompactionCompletedEvent(messages_compacted=5, tokens_before=50000, tokens_after=8000),
            agent_events.ModelRequestStartedEvent(model="fallback-model"),
            agent_events.RunContentEvent(content=None, reasoning_content="内部推理"),
            agent_events.RunContentEvent(content="最终正文"),
            agent_events.ModelRequestCompletedEvent(model="fallback-model", input_tokens=100, output_tokens=20),
            agent_events.MemoryUpdateCompletedEvent(memories=["记住一条"]),
            agent_events.RunCompletedEvent(content="最终正文"),
        ]

        plain_out = io.StringIO()
        with contextlib.redirect_stdout(plain_out):
            self._run_events(events, PlainEmitter())
        self.assertEqual(plain_out.getvalue(), "最终正文\n")

        json_out = io.StringIO()
        with contextlib.redirect_stdout(json_out):
            self._run_events(events, JsonEmitter())
        records = [json.loads(line) for line in json_out.getvalue().splitlines() if line.strip()]
        types = [r["type"] for r in records]
        self.assertEqual(types, ["model_start", "content"])


class HumanEmitterDisclosureTest(unittest.TestCase):
    """三层视觉渲染：思考 off/summary/full、工具 minimal/compact/verbose、活动 off/compact/verbose。"""

    def _capture(self, config: dict, fn) -> str:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            emitter = HumanEmitter(settings_get=config.get)
            emitter.colors = False
            fn(emitter)
            emitter.close()
        return out.getvalue()

    def test_thinking_three_modes_and_redacted(self) -> None:
        def emit_thinking(e: HumanEmitter) -> None:
            e.event("reasoning_start")
            e.event("reasoning_delta", text="第一步分析\n第二步验证", redacted=False, chars=11)
            e.event("reasoning_done", text="第一步分析\n第二步验证", duration=2.3, redacted=False)

        off = self._capture({"ui.thinking_detail": "off"}, emit_thinking)
        self.assertEqual(off, "")

        summary = self._capture({"ui.thinking_detail": "summary"}, emit_thinking)
        self.assertIn(GLYPH["mark"], summary)
        self.assertIn("思考 2.3s · 第一步分析", summary)
        self.assertNotIn("第二步验证", summary)

        full = self._capture({"ui.thinking_detail": "full"}, emit_thinking)
        self.assertIn("第一步分析", full)
        self.assertIn("第二步验证", full)
        self.assertEqual(full.count(GLYPH["mark"]), 2)

        redacted = self._capture(
            {"ui.thinking_detail": "summary"},
            lambda e: e.event("reasoning_done", text="", duration=1.5, redacted=True),
        )
        self.assertIn("提供方已隐藏推理细节", redacted)

    def test_read_groups_stop_at_content_failure_and_write(self):
        def events(e):
            for path in ("a", "b", "c", "d", "e"):
                e.event("tool_start", tool="read_file", args={"path": path})
                e.event("tool_done", tool="read_file", duration=0.1, error=path == "d", result="ok")
                if path == "b":
                    e.event("content", text="小结")
            e.event("tool_start", tool="edit_file", args={"path": "a"})

        compact = self._capture({}, events)
        self.assertIn("读取文件 2 次", compact)
        self.assertLess(compact.index("小结"), compact.index("读取文件 c"))
        self.assertIn("读取文件 d", compact)
        self.assertLess(compact.index("读取文件 e"), compact.index("编辑文件 a"))
        self.assertNotIn("read_file", compact)
        self.assertIn("read_file", self._capture({"ui.tool_detail": "verbose"}, events))

    def test_tool_three_modes_and_preview_cap(self) -> None:
        long_result = "\n".join(f"line-{i}" for i in range(1, 13))

        def emit_tool(e: HumanEmitter) -> None:
            e.event("tool_start", tool="run_shell_command", args={"command": "pytest", "cwd": "."}, call_id="c1")
            e.event("tool_done", tool="run_shell_command", duration=1.4, result=long_result, call_id="c1")

        minimal = self._capture({"ui.tool_detail": "minimal"}, emit_tool)
        self.assertNotIn(GLYPH["title"], minimal)
        self.assertNotIn(GLYPH["branch"], minimal)
        self.assertIn(f"{GLYPH['ok']} 执行命令 pytest · 1.4s", minimal)

        compact = self._capture({"ui.tool_detail": "compact"}, emit_tool)
        self.assertIn(f"{GLYPH['title']} 执行命令 pytest", compact)
        self.assertIn(f"{GLYPH['branch']} {GLYPH['ok']} 1.4s", compact)
        self.assertNotIn("line-2", compact)

        verbose = self._capture({"ui.tool_detail": "verbose", "ui.tool_preview_lines": 3}, emit_tool)
        self.assertIn("command: pytest", verbose)
        self.assertIn("line-1", verbose)
        self.assertIn("line-3", verbose)
        self.assertNotIn("line-4", verbose)
        self.assertIn("还有 9 行，按 Ctrl-O 查看全文", verbose)

    def test_activity_three_modes_and_mandatory_fallback(self) -> None:
        def emit_activities(e: HumanEmitter) -> None:
            e.event("model_fallback", primary="gpt-5", model="deepseek-chat")
            e.event("activity_done", category="compaction", messages_compacted=10, tokens_before=80000, tokens_after=12000)
            e.event("activity_done", category="memory", count=1, items=["记住项目路径"])
            e.event("activity_done", category="hook", phase="pre", name="recall", duration=0.12)
            e.event("model_done", model="deepseek-chat", ttft=0.5, input_tokens=12000, output_tokens=200, reasoning_tokens=300)
            e.event("citations", items=[{"title": "文档", "url": "https://example.com"}])

        off = self._capture({"ui.activity_detail": "off"}, emit_activities)
        self.assertIn("已切换至 deepseek-chat", off)
        self.assertNotIn("已压缩上下文", off)
        self.assertNotIn("引用来源", off)

        compact = self._capture({"ui.activity_detail": "compact"}, emit_activities)
        self.assertIn("已切换至 deepseek-chat", compact)
        self.assertIn("已压缩上下文 · 10 条消息 · 80k → 12k tokens", compact)
        self.assertIn("已更新 1 条记忆", compact)
        self.assertIn("引用来源", compact)
        self.assertNotIn("前置钩子", compact)
        self.assertNotIn("请求 deepseek-chat", compact)

        verbose = self._capture({"ui.activity_detail": "verbose"}, emit_activities)
        self.assertIn("记住项目路径", verbose)
        self.assertIn("前置钩子 recall · 0.12s", verbose)
        self.assertIn("请求 deepseek-chat · 首字 0.5s", verbose)
        self.assertIn("思考 300", verbose)


class TimelineDetailsDrawerTest(unittest.TestCase):
    """Ctrl-O 时间线抽屉：本轮多思考段与多工具调用切换、逐行滚动与默认最新定位。"""

    def test_timeline_navigation_and_line_scroll(self) -> None:
        view = ToolDetails()
        view.update("reasoning_start")
        view.update("reasoning_delta", text="第一段思考\n" + "\n".join(f"思{i}" for i in range(1, 12)))
        view.update("reasoning_done", text="第一段思考\n" + "\n".join(f"思{i}" for i in range(1, 12)), duration=2.1)
        view.update("tool_start", tool="read_file", args={"path": "a.py"}, call_id="c1")
        view.update("tool_done", tool="read_file", call_id="c1", duration=0.2, result="alpha")
        view.update("tool_start", tool="grep", args={"pattern": "foo"}, call_id="c2")
        view.update("tool_done", tool="grep", call_id="c2", duration=0.3, result="beta")

        # 打开默认停在最新一条（3/3 grep）
        self.assertTrue(view.toggle())
        latest = _plain(view.render(70, 8))
        self.assertIn("3/3", latest)
        self.assertIn("grep", latest)
        self.assertIn("←→ 切换", latest)

        # 左移到 read_file（2/3）
        view.step(-1)
        mid = _plain(view.render(70, 10))
        self.assertIn("2/3", mid)
        self.assertIn("read_file", mid)
        self.assertIn("alpha", mid)

        # 再左移到思考段（1/3），并用 ↑/↓ 逐行滚动
        view.step(-1)
        head = _plain(view.render(70, 7))
        self.assertIn("思考 1/3", head)
        self.assertIn("第一段思考", head)
        view.scroll_lines(3)
        scrolled = _plain(view.render(70, 7))
        self.assertNotIn("第一段思考", scrolled)
        self.assertIn("思4", scrolled)

        # 边界钳制
        view.step(-5)
        self.assertIn("1/3", _plain(view.render(70, 7)))


class ControllerActivityTrackingTest(unittest.TestCase):
    """RunController 实时追踪思考词元与系统活动标签，结束后复位。"""

    def test_tracks_thinking_tokens_and_activity_label(self) -> None:
        state = SimpleNamespace(session_id="s1", background_delegation=None, delegation_owner=("u1", "s1"))
        ctrl = Controller(state, None, None, lambda *a: None, lambda *a: None, lambda: None)
        ctrl._track_tools("reasoning_start", {})
        self.assertEqual(ctrl.stage, "thinking")
        self.assertEqual(ctrl.thinking_tokens, 0)

        ctrl._track_tools("reasoning_delta", {"text": "abc"})
        self.assertEqual(ctrl.stage, "thinking")

        # 服务端口径：ModelRequestCompletedEvent 逐请求上报词元数，轮内累计。
        ctrl._track_tools("reasoning_tokens", {"tokens": 128})
        ctrl._track_tools("reasoning_tokens", {"tokens": 64})
        self.assertEqual(ctrl.thinking_tokens, 192)

        ctrl._track_tools("activity_start", {"category": "compaction", "label": "正在压缩上下文…"})
        self.assertEqual(ctrl.stage, "activity")
        self.assertEqual(ctrl.current_activity, "正在压缩上下文…")

        ctrl._track_tools("content", {})
        self.assertEqual(ctrl.stage, "streaming")

        ctrl._track_tools("activity_start", {"category": "memory", "label": "正在整理记忆…"})
        self.assertEqual(ctrl.stage, "activity")
        ctrl._track_tools("activity_done", {"category": "memory"})
        self.assertEqual(ctrl.stage, "wrapping")  # 回复已流出：轮末活动结束进入收尾

        # 轮级累计：思考段落与收尾都不清零，仅新轮次归零。
        self.assertEqual(ctrl.thinking_tokens, 192)


if __name__ == "__main__":
    unittest.main()
