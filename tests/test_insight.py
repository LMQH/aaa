"""`/insight`：十层采集、工具 schema 提取与只读渲染。"""

import contextlib
import io
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

from agno.tools.toolkit import Toolkit

import aaa.insight.collect  # noqa: F401  先加载子模块
from aaa.cli.commands import handle_command
from aaa.config.settings import Settings
from aaa.insight import tokens as tokens_mod

collect_mod = sys.modules["aaa.insight.collect"]

SEGMENT_SPEC = [
    ("fixed", "基础提示词", "Base Prompt"),
    ("fixed", "内置工具", "Built-in Tools"),
    ("fixed", "自定义工具", "Custom Tools"),
    ("fixed", "技能索引", "Skill Injections"),
    ("history", "注入上下文", "Injected Context"),
    ("history", "用户消息", "User Messages"),
    ("history", "工具调用", "Tool Calls"),
    ("history", "工具结果", "Tool Results"),
    ("history", "思考推理", "Reasoning"),
    ("history", "助手回复", "Answers"),
]


def _fake_state(*, memory=None, runs=None, window=None, delegation=None, collaboration_mode="default"):
    if runs is None:
        messages = [
            SimpleNamespace(role="user", content="问题一"),
            SimpleNamespace(
                role="assistant", content="回答一", reasoning_content="想一想",
                tool_calls=[{"function": {"name": "read", "arguments": {"path": "a"}}}],
            ),
            SimpleNamespace(role="tool", content="文件内容"),
            SimpleNamespace(role="user", content="摘要正文", from_history=True),
        ]
        runs = [
            SimpleNamespace(
                messages=messages,
                metrics={"input_tokens": 100, "output_tokens": 20, "cached_tokens": 50},
            )
        ]
    agent = SimpleNamespace(tools=[], db=SimpleNamespace(get_runs=lambda **kwargs: runs))
    catalog = SimpleNamespace(window=lambda p, m: window) if window is not None else None
    return SimpleNamespace(
        settings=Settings({}), mode="read-only", approval="on-request",
        provider="deepseek", model_id="deepseek-chat",
        catalog=catalog, runnable=agent, session_id="s",
        memory=memory, knowledge=None, plugin_skills=[],
        delegation=delegation,
        collaboration_mode=collaboration_mode,
        collaboration_prompt=lambda m: "计划模式指令" if m == "plan" else "",
    )


def _patched_collect(state, tools_count=None, builtin_tools=None, instructions_mock=None, text_count=None):
    """把采集依赖替换成确定性假实现，返回 Insight。"""
    def counter(text, model_id):
        if text_count is not None:
            return text_count(text, model_id)
        return tokens_mod.CountResult(max(0, len(text) // 4), False)

    def schemas(payloads, model_id):
        return tokens_mod.CountResult(len(payloads) * 10, False)

    sys_patch = (
        mock.patch.object(collect_mod, "system_instructions", side_effect=instructions_mock)
        if instructions_mock is not None
        else mock.patch.object(collect_mod, "system_instructions", return_value="系统提示")
    )
    with mock.patch.object(collect_mod, "count_text", side_effect=counter), \
            mock.patch.object(collect_mod, "count_tool_schemas",
                              side_effect=tools_count or schemas), \
            sys_patch, \
            mock.patch.object(collect_mod, "tools_for_policy",
                              return_value=builtin_tools or []):
        return collect_mod.collect(state)


class _SampleToolkit(Toolkit):
    def __init__(self) -> None:
        super().__init__(name="sample", tools=[self.read_doc])

    def read_doc(self, path: str, limit: int = 100) -> str:
        """读取指定路径的文档内容并限制最大返回行数。"""
        return f"{path}:{limit}"


def _sample_plain_tool(title: str, priority: int = 1) -> str:
    """添加一条待办任务到当前会话清单。"""
    return f"{title}:{priority}"


class TokensTest(unittest.TestCase):
    def setUp(self) -> None:
        tokens_mod._cache.clear()

    def test_fallback_when_tokenizer_fails(self) -> None:
        with mock.patch.object(tokens_mod.agno_tokens, "count_text_tokens",
                               side_effect=RuntimeError("no tokenizer")):
            result = tokens_mod.count_text("你好世界", "deepseek-chat")
        self.assertTrue(result.approximate)
        self.assertEqual(result.tokens, (len("你好世界".encode("utf-8")) + 3) // 4)

    def test_prefilter_skips_tokenizer_for_huge_text(self) -> None:
        big = "a" * (tokens_mod._PREFILTER_BYTES + 1)
        with mock.patch.object(tokens_mod.agno_tokens, "count_text_tokens",
                               side_effect=AssertionError("不应调用分词器")):
            result = tokens_mod.count_text(big, "m")
        self.assertTrue(result.approximate)
        self.assertGreater(result.tokens, 0)

    def test_cache_hits_once(self) -> None:
        calls: list[str] = []

        def counter(text, model_id="gpt-4o"):
            calls.append(text)
            return 7

        with mock.patch.object(tokens_mod.agno_tokens, "count_text_tokens", side_effect=counter):
            self.assertEqual(tokens_mod.count_text("same text", "m").tokens, 7)
            self.assertEqual(tokens_mod.count_text("same text", "m").tokens, 7)
        self.assertEqual(len(calls), 1)

    def test_tool_schemas_via_agno(self) -> None:
        with mock.patch.object(tokens_mod.agno_tokens, "count_tool_tokens", return_value=42):
            result = tokens_mod.count_tool_schemas([{"name": "read"}], "m")
        self.assertEqual(result.tokens, 42)
        self.assertFalse(result.approximate)

    def test_tool_schema_extracts_plain_callable_and_lazy_toolkit_without_mutation(self) -> None:
        toolkit = _SampleToolkit()
        raw_fn = toolkit.functions["read_doc"]
        self.assertEqual(raw_fn.parameters.get("properties"), {})
        self.assertIsNone(raw_fn.description)

        payloads = tokens_mod.tool_schema_payloads([toolkit, _sample_plain_tool])
        by_name = {item["name"]: item for item in payloads}

        self.assertIn("read_doc", by_name)
        self.assertIn("path", by_name["read_doc"]["parameters"]["properties"])
        self.assertIn("limit", by_name["read_doc"]["parameters"]["properties"])
        self.assertIn("文档", by_name["read_doc"]["description"])

        self.assertIn("_sample_plain_tool", by_name)
        self.assertIn("title", by_name["_sample_plain_tool"]["parameters"]["properties"])
        self.assertIn("待办", by_name["_sample_plain_tool"]["description"])

        # 只读保证：原 Toolkit 内的 Function 未被就地改写。
        self.assertEqual(raw_fn.parameters.get("properties"), {})
        self.assertIsNone(raw_fn.description)

        # 交给 Agno 计数不应因 parameters=None 抛异常降级。
        with mock.patch.object(tokens_mod.agno_tokens, "count_text_tokens",
                               side_effect=lambda text, model_id="gpt-4o": len(text) // 4):
            result = tokens_mod.count_tool_schemas(payloads, "gpt-4o")
        self.assertFalse(result.approximate)
        self.assertGreater(result.tokens, 20)


class CollectTest(unittest.TestCase):
    def test_segments_fixed_order_and_english_labels(self) -> None:
        data = _patched_collect(_fake_state(window=128_000))
        self.assertEqual(
            [(seg.group, seg.name, seg.en_name) for seg in data.segments],
            SEGMENT_SPEC,
        )
        by = {seg.en_name: seg for seg in data.segments}
        self.assertGreater(by["Injected Context"].count.tokens, 0)
        self.assertGreater(by["User Messages"].count.tokens, 0)
        self.assertGreater(by["Tool Calls"].count.tokens, 0)
        self.assertGreater(by["Tool Results"].count.tokens, 0)
        self.assertGreater(by["Reasoning"].count.tokens, 0)
        self.assertGreater(by["Answers"].count.tokens, 0)
        self.assertEqual(data.usage, {"input": 100, "output": 20, "cached": 50})
        self.assertEqual(data.window, 128_000)
        self.assertIsNotNone(data.compact_at)
        self.assertEqual(data.runs_count, 1)

    def test_builtin_and_custom_tools_split(self) -> None:
        state = _fake_state(delegation=object())
        state.runnable.tools = [
            {"name": "read_file", "description": "读文件"},
            {"name": "delegate_task", "description": "委派"},
            {"name": "create_plugin", "description": "创建插件"},
            {"name": "mcp_github_issue", "description": "MCP"},
            {"name": "my_ext_tool", "description": "扩展"},
        ]
        data = _patched_collect(state, builtin_tools=[SimpleNamespace(name="read_file")])
        by = {seg.en_name: seg for seg in data.segments}
        # read_file + delegate_task + create_plugin 均为内置工具（3 * 10 = 30）
        self.assertEqual(by["Built-in Tools"].count.tokens, 30)
        self.assertIn("3 个工具", by["Built-in Tools"].source)
        # mcp_github_issue + my_ext_tool 为自定义工具（2 * 10 = 20）
        self.assertEqual(by["Custom Tools"].count.tokens, 20)
        self.assertIn("MCP 1", by["Custom Tools"].source)
        self.assertIn("扩展 1", by["Custom Tools"].source)

    def test_memory_status_builtin_external_and_off(self) -> None:
        off_data = _patched_collect(_fake_state(memory=None))
        self.assertEqual(off_data.memory_status, "记忆未启用")

        builtin_data = _patched_collect(_fake_state(memory="builtin"))
        self.assertIn("内置记忆已启用", builtin_data.memory_status)

        host = SimpleNamespace(
            engine_id="miniviking",
            instructions=lambda text: text,
            tool_specs=lambda: [],
            prompt_block=lambda: "记忆说明",
        )
        state = _fake_state(memory=host)
        with mock.patch.object(collect_mod, "MemoryHost", SimpleNamespace):
            ext_data = _patched_collect(state)
        self.assertIn("外置记忆已启用", ext_data.memory_status)
        self.assertIn("miniviking", ext_data.memory_status)
        by = {seg.en_name: seg for seg in ext_data.segments}
        self.assertIn("记忆引导", by["Base Prompt"].source)

    def test_base_prompt_forwards_collaboration_and_policy(self) -> None:
        captured = {}

        def fake_sys(*args, **kwargs):
            captured.update(kwargs)
            return "系统提示 + 计划模式"

        state = _fake_state(collaboration_mode="plan")
        state.approval = "hitl"
        state.sandbox = SimpleNamespace(probe=lambda: SimpleNamespace(available=False))
        data = _patched_collect(state, instructions_mock=fake_sys)

        self.assertEqual(captured["approval"], "hitl")
        self.assertFalse(captured["sandbox_available"])
        self.assertEqual(captured["collaboration_mode"], "plan")
        self.assertEqual(captured["collaboration_prompt"], "计划模式指令")
        by = {seg.en_name: seg for seg in data.segments}
        self.assertIn("协作模式 (plan)", by["Base Prompt"].source)

    def test_base_prompt_forwards_approved_goal(self) -> None:
        captured = {}

        def fake_sys(*args, **kwargs):
            captured.update(kwargs)
            return "系统提示"

        state = _fake_state()
        _patched_collect(state, instructions_mock=fake_sys)
        self.assertEqual(captured["active_goal"], "")
        state.active_goal_sections = lambda: "<goal>给命令清单加搜索</goal>"
        data = _patched_collect(state, instructions_mock=fake_sys)
        self.assertEqual(captured["active_goal"], "<goal>给命令清单加搜索</goal>")
        by = {seg.en_name: seg for seg in data.segments}
        self.assertIn("已批准的目标", by["Base Prompt"].source)

    def test_base_prompt_resolves_external_memory_callable(self) -> None:
        render_calls: list = []

        def render(run_context):
            render_calls.append(run_context)
            return "系统提示（静态正文）"

        # 模拟外置记忆：instructions(base) 返回每轮渲染闭包而非字符串。
        host = SimpleNamespace(
            engine_id="miniviking",
            instructions=lambda text: render,
            tool_specs=lambda: [],
            prompt_block=lambda: "记忆说明",
        )
        state = _fake_state(memory=host)

        def fake_sys(*args, **kwargs):
            return render

        with mock.patch.object(collect_mod, "MemoryHost", SimpleNamespace):
            data = _patched_collect(state, instructions_mock=fake_sys)

        base = {seg.en_name: seg for seg in data.segments}["Base Prompt"]
        self.assertEqual(base.count.tokens, len("系统提示（静态正文）") // 4)
        self.assertEqual(base.note, "召回块未计入")
        # 只以空上下文渲染一次，不触发任何按轮召回。
        self.assertEqual(render_calls, [None])

    def test_segment_count_failure_degrades_without_aborting(self) -> None:
        calls = {"n": 0}

        def flaky(text, model_id):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("分词器崩溃")
            return tokens_mod.CountResult(len(text) // 4, False)

        data = _patched_collect(_fake_state(window=128_000), text_count=flaky)
        by = {seg.en_name: seg for seg in data.segments}
        # 第一段（基础提示词）计数失败：降级为 0 并记入告警，整体不中断。
        self.assertEqual(by["Base Prompt"].count.tokens, 0)
        self.assertTrue(any("基础提示词" in w for w in data.warnings))
        # 其余段正常计数。
        self.assertGreater(by["User Messages"].count.tokens, 0)
        self.assertGreater(by["Answers"].count.tokens, 0)
        self.assertEqual(calls["n"], 8)


class CommandTest(unittest.TestCase):
    def test_command_renders_fresh_session_without_5a_5b_and_collapses_history(self) -> None:
        state = _fake_state(runs=[], window=1_050_000)
        buf = io.StringIO()
        with mock.patch("aaa.insight.collect", return_value=_patched_collect(state)), \
                contextlib.redirect_stdout(buf):
            self.assertTrue(handle_command(state, "/insight"))
        output = buf.getvalue()
        self.assertIn("deepseek/deepseek-chat", output)
        self.assertRegex(output, r"已用 +可用 +上下文窗口 +压缩阈值")
        self.assertIn("1.05M", output)
        self.assertRegex(output, r"类别 +Tokens +占已用 +说明")
        self.assertRegex(output, r"固定开销 +[\d,]+ +100\.0% +每轮请求携带")
        for group, name, english in SEGMENT_SPEC:
            if group == "fixed":
                self.assertIn(f"{name} ({english})", output)
        self.assertRegex(output, r"对话历史 +0 +0\.0% +0 轮")
        self.assertNotIn("用户消息", output)
        self.assertTrue(output.rstrip().splitlines()[-1].startswith("合计"))
        self.assertNotIn("5a", output)
        self.assertNotIn("5b", output)
        self.assertNotIn("见 1", output)

    def test_command_renders_active_session_in_fixed_semantic_order(self) -> None:
        messages = [
            SimpleNamespace(role="user", content="短问题"),
            SimpleNamespace(role="assistant", content="很长很长很长很长很长很长的回复正文" * 20),
        ]
        runs = [
            SimpleNamespace(
                messages=messages,
                metrics={"input_tokens": 1200, "output_tokens": 300, "cached_tokens": 800},
            ),
            SimpleNamespace(
                messages=messages,
                metrics={"input_tokens": 800, "output_tokens": 200, "cached_tokens": 400},
            ),
        ]
        state = _fake_state(runs=runs, window=None)
        buf = io.StringIO()
        with mock.patch("aaa.insight.collect", return_value=_patched_collect(state)), \
                contextlib.redirect_stdout(buf):
            self.assertTrue(handle_command(state, "/insight"))
        output = buf.getvalue()
        self.assertRegex(output, r"未知 +未知 +—")
        self.assertIn("会话累计", output)
        self.assertRegex(output, r"会话累计：输入 (?:2\.0k|2,?000) · 输出 500 · 缓存读 (?:1\.2k|1,?200) · 命中率 60\.0%")
        self.assertRegex(output, r"对话历史 +[\d,]+ +[\d.]+% +2 轮")
        labels = ["注入上下文 (Injected Context)", "用户消息 (User Messages)",
                  "工具记录 (Tool Records)", "思考推理 (Reasoning)", "模型回复 (Answers)"]
        positions = [output.index(label) for label in labels]
        self.assertEqual(positions, sorted(positions))
        self.assertRegex(output, r"注入上下文 \(Injected Context\) +0 +0\.0%")
        self.assertRegex(output, r"用户消息 \(User Messages\) +[\d,]+ +[\d.]+% +2 条消息")


if __name__ == "__main__":
    unittest.main()
