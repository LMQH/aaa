"""Candidate 02 + Candidate 06 架构深化测试：
1. capabilities.index_slug 识别 ultra 等全部思考后缀；
2. catalog.resolve_model_spec 冒号安全解析与 roles / actors 复用；
3. build_agent 单份共享 ActorFactory 与不可变 AgentBlueprint；
4. plan 模式 + 自定义角色下 build_agent 与 insight.collect 零漂移（含蓝图直读与回退路径）；
5. delegation 与 workflow_runtime 共用 _subactor_support.budgeted_summary（头 75% 尾 25% + 落盘）。
"""

from __future__ import annotations

import sys
import tempfile
import unittest
from dataclasses import FrozenInstanceError
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from agno.db.sqlite import SqliteDb
from agno.tools.function import Function

import aaa.insight.collect  # noqa: F401
from aaa.boundary.policy import MODE_READ, MODE_WRITE
from aaa.config.settings import Settings
from aaa.insight import tokens as tokens_mod
from aaa.model import capabilities
from aaa.model.catalog import (
    Ambiguous,
    Catalog,
    ModelRef,
    NotFound,
    Resolved,
    resolve_model_spec,
)
from aaa.model.governance import THINKING_DEFAULT, THINKING_LEVELS, default_governance
from aaa.model.provider import Channel, ChannelModel
from aaa.roles import AgentRole
from aaa.runtime import _subactor_support as subactor_support
from aaa.runtime import agent as agent_mod
from aaa.runtime import delegation as delegation_mod
from aaa.runtime import workflow_runtime as workflow_runtime_mod
from aaa.runtime.actors import ActorFactory
from aaa.runtime.delegation_registry import DelegationRegistry
from aaa.runtime.roles import resolve_role_target
from aaa.workflow.registry import WorkflowRegistry

collect_mod = sys.modules["aaa.insight.collect"]


class _StubSandbox:
    def probe(self):
        return SimpleNamespace(available=True, backend="stub", reason="", hint="")

    def run(self, argv, *, cwd, policy, timeout, max_output_bytes, cancel_check=None):
        raise AssertionError("not expected to execute commands in assembly test")


def _sample_catalog() -> Catalog:
    settings = Settings()
    channels = {
        "ollama": Channel(
            id="ollama",
            name="Ollama",
            api="openai-completions",
            base_url="http://127.0.0.1:11434/v1",
            api_key="local",
            models=(
                ChannelModel(id="qwen3:8b", context_window=131_072),
                ChannelModel(id="demo:high", context_window=131_072),
            ),
        ),
        "openai": Channel(
            id="openai",
            name="OpenAI",
            api="openai-completions",
            base_url="https://api.openai.com/v1",
            api_key="sk-test",
            models=(
                ChannelModel(id="gpt-5", context_window=200_000),
                ChannelModel(id="qwen3:8b", context_window=131_072),
            ),
        ),
    }
    return Catalog(channels, settings)


class CapabilitiesAndModelSpecTests(unittest.TestCase):
    def test_index_slug_strips_ultra_and_all_effort_levels(self) -> None:
        self.assertEqual(capabilities.index_slug("GPT-5 (Ultra)"), "gpt-5")
        self.assertEqual(capabilities.index_slug("GPT-5 (Ultra Reasoning)"), "gpt-5")
        self.assertEqual(capabilities.index_slug("Claude 4.5 (xhigh)"), "claude-4-5")
        self.assertEqual(capabilities.index_slug("DeepSeek V4 (Non-Reasoning)"), "deepseek-v4")
        # 非思考档位的括号说明不被误删
        self.assertEqual(capabilities.index_slug("Model X (Preview)"), "model-x-preview")
        # 确认 THINKING_LEVELS 中的 effort 档位均被覆盖
        for level in THINKING_LEVELS:
            if level in ("default", "off", "on"):
                continue
            self.assertEqual(
                capabilities.index_slug(f"Sample Model ({level})"),
                "sample-model",
                f"思考档位 {level} 未被 index_slug 剥离",
            )

    def test_resolve_model_spec_colon_safe_and_thinking_suffix(self) -> None:
        catalog = _sample_catalog()

        # 模型名本身含冒号：整体直接命中，thinking 保持 default
        res, thinking = resolve_model_spec(catalog, "ollama/qwen3:8b")
        self.assertEqual(res, Resolved(ModelRef("ollama", "qwen3:8b")))
        self.assertEqual(thinking, THINKING_DEFAULT)

        # 模型名含冒号 + 思考后缀 high / ultra
        res_h, thinking_h = resolve_model_spec(catalog, "ollama/qwen3:8b:high")
        self.assertEqual(res_h, Resolved(ModelRef("ollama", "qwen3:8b")))
        self.assertEqual(thinking_h, "high")

        res_u, thinking_u = resolve_model_spec(catalog, "ollama/qwen3:8b:ultra")
        self.assertEqual(res_u, Resolved(ModelRef("ollama", "qwen3:8b")))
        self.assertEqual(thinking_u, "ultra")

        # 模型名本身以思考词结尾：先整体匹配，不误切
        res_lit, thinking_lit = resolve_model_spec(catalog, "ollama/demo:high")
        self.assertEqual(res_lit, Resolved(ModelRef("ollama", "demo:high")))
        self.assertEqual(thinking_lit, THINKING_DEFAULT)

        # 在字面量以思考词结尾的模型上再挂新思考档
        res_lit2, thinking_lit2 = resolve_model_spec(catalog, "ollama/demo:high:ultra")
        self.assertEqual(res_lit2, Resolved(ModelRef("ollama", "demo:high")))
        self.assertEqual(thinking_lit2, "ultra")

        # 非法冒号后缀不切分
        res_bad, thinking_bad = resolve_model_spec(catalog, "ollama/qwen3:8b:notalevel")
        self.assertIsInstance(res_bad, NotFound)
        self.assertEqual(thinking_bad, THINKING_DEFAULT)

        # 裸名有歧义 + 合法思考后缀：保留 Ambiguous 语义
        res_amb, thinking_amb = resolve_model_spec(catalog, "qwen3:8b:ultra")
        self.assertIsInstance(res_amb, Ambiguous)
        self.assertEqual(thinking_amb, "ultra")

    def test_roles_and_actors_reuse_resolve_model_spec(self) -> None:
        catalog = _sample_catalog()
        gov = default_governance()
        role = AgentRole(id="reviewer", name="Reviewer", model="ollama/qwen3:8b:ultra")
        target = resolve_role_target(role, "main", gov, catalog)
        self.assertEqual(target.primary.provider, "ollama")
        self.assertEqual(target.primary.model_id, "qwen3:8b")
        self.assertEqual(target.primary.thinking, "ultra")

        factory = ActorFactory(
            catalog,
            catalog.refs(),
            ModelRef("openai", "gpt-5"),
            lambda: [],
            Settings(),
            mode=MODE_READ,
            base=Path.cwd(),
            sandbox=_StubSandbox(),
        )
        actor_target = factory.resolve_actor_target({"model": "ollama/qwen3:8b:ultra"})
        self.assertEqual(actor_target.primary.provider, "ollama")
        self.assertEqual(actor_target.primary.model_id, "qwen3:8b")
        self.assertEqual(actor_target.primary.thinking, "ultra")


class AssemblyBlueprintAndInsightTests(unittest.TestCase):
    def test_build_agent_creates_single_shared_actor_factory_and_immutable_blueprint(self) -> None:
        catalog = _sample_catalog()
        settings = Settings()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = SqliteDb(db_file=str(root / "sessions.db"))
            delegation = DelegationRegistry(root / "delegations")
            workflows = WorkflowRegistry(root / "workflows")
            factory_inits: list[ActorFactory] = []
            orig_init = ActorFactory.__init__

            def spy_init(self_obj, *args, **kwargs):
                orig_init(self_obj, *args, **kwargs)
                factory_inits.append(self_obj)

            extra_mcp = Function(
                name="mcp_demo_ping",
                description="demo mcp tool",
                parameters={"type": "object", "properties": {}, "required": []},
                entrypoint=lambda: "pong",
            )
            with mock.patch.object(agent_mod, "_session_db", return_value=db), \
                    mock.patch.object(ActorFactory, "__init__", spy_init):
                agent = agent_mod.build_agent(
                    catalog,
                    "openai",
                    "gpt-5",
                    MODE_READ,
                    settings,
                    extra_tools=[extra_mcp],
                    delegation=delegation,
                    delegation_models=catalog.refs(),
                    workflows=workflows,
                    sandbox=_StubSandbox(),
                    cwd=root,
                )

            # 只构造一份共享 ActorFactory
            self.assertEqual(len(factory_inits), 1)
            bp = agent_mod.blueprint_of(agent)
            self.assertIsNotNone(bp)
            self.assertEqual(bp.provider, "openai")
            self.assertEqual(bp.model_id, "gpt-5")
            self.assertEqual(bp.effective_mode, MODE_READ)
            self.assertEqual(bp.window, 200_000)
            self.assertIn("read_file", bp.builtin_tool_names)
            self.assertIn("delegate_task", bp.builtin_tool_names)
            self.assertIn("run_workflow", bp.builtin_tool_names)
            self.assertIn("mcp_demo_ping", bp.custom_tool_names)
            self.assertNotIn("mcp_demo_ping", bp.builtin_tool_names)
            with self.assertRaises(FrozenInstanceError):
                bp.effective_mode = MODE_WRITE  # type: ignore[misc]
            db.db_engine.dispose()

    def test_plan_mode_and_role_prompt_zero_drift_between_build_agent_and_insight(self) -> None:
        catalog = _sample_catalog()
        settings = Settings()
        role = AgentRole(
            id="architect",
            name="架构师",
            instructions="始终先输出边界与不变量再做改动。",
        )
        plan_prompt = "你处于计划模式，只读分析并形成方案。"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = SqliteDb(db_file=str(root / "sessions.db"))
            extra_mcp = Function(
                name="mcp_search_docs",
                description="search docs",
                parameters={"type": "object", "properties": {}, "required": []},
                entrypoint=lambda: "ok",
            )
            # 主会话配置为 workspace-write，但 plan 模式生效沙箱必须收窄为 read-only
            with mock.patch.object(agent_mod, "_session_db", return_value=db):
                agent = agent_mod.build_agent(
                    catalog,
                    "openai",
                    "gpt-5",
                    MODE_READ,
                    settings,
                    extra_tools=[extra_mcp],
                    sandbox=_StubSandbox(),
                    cwd=root,
                    work_mode="plan",
                    work_mode_prompt=plan_prompt,
                    role=role,
                )
            bp = agent_mod.blueprint_of(agent)
            self.assertIsNotNone(bp)
            self.assertEqual(bp.effective_mode, MODE_READ)
            self.assertIn('<role name="architect">', bp.role_prompt)
            self.assertIn("始终先输出边界与不变量再做改动。", bp.instructions)
            self.assertIn(plan_prompt, bp.instructions)
            self.assertIn("read-only", bp.instructions)

            state = SimpleNamespace(
                settings=settings,
                mode=MODE_WRITE,  # 原始配置是 workspace-write
                effective_sandbox_mode=lambda: MODE_READ,  # plan 生效模式为 read-only
                approval="on-request",
                provider="openai",
                model_id="gpt-5",
                catalog=catalog,
                runnable=agent,
                session_id="plan-session",
                memory=None,
                knowledge=None,
                plugin_skills=None,
                delegation=None,
                workflows=None,
                work_mode="plan",
                work_mode_prompt=lambda m: plan_prompt if m == "plan" else "",
                role_obj=role,
            )

            captured_texts: list[str] = []

            def fake_count_text(text: str, model_id: str) -> tokens_mod.CountResult:
                captured_texts.append(text)
                return tokens_mod.CountResult(len(text) // 4, False)

            def fake_count_schemas(payloads, model_id: str) -> tokens_mod.CountResult:
                return tokens_mod.CountResult(len(payloads) * 10, False)

            # 走蓝图路径时，不得再重跑 system_instructions 或 tools_for_policy
            with mock.patch.object(collect_mod, "count_text", side_effect=fake_count_text), \
                    mock.patch.object(collect_mod, "count_tool_schemas", side_effect=fake_count_schemas), \
                    mock.patch.object(collect_mod, "system_instructions",
                                      side_effect=AssertionError("蓝图存在时不应重跑 system_instructions")), \
                    mock.patch.object(collect_mod, "tools_for_policy",
                                      side_effect=AssertionError("蓝图存在时不应重跑 tools_for_policy")):
                insight = collect_mod.collect(state)

            # 第一段即基础提示词，必须与 build_agent 真实 instructions 逐字一致
            self.assertEqual(captured_texts[0], bp.instructions)
            by = {seg.en_name: seg for seg in insight.segments}
            self.assertIn("角色 (architect)", by["Base Prompt"].source)
            self.assertIn("工作模式 (plan)", by["Base Prompt"].source)
            self.assertEqual(by["Custom Tools"].count.tokens, 10)
            self.assertIn("1 个 MCP 工具", by["Custom Tools"].source)
            self.assertGreater(by["Built-in Tools"].count.tokens, 0)
            db.db_engine.dispose()

    def test_insight_fallback_without_blueprint_respects_effective_mode_and_role(self) -> None:
        settings = Settings()
        role = AgentRole(id="auditor", name="审计员", instructions="严格只读审计。")
        fake_agent = SimpleNamespace(tools=[], db=SimpleNamespace(get_runs=lambda **kwargs: []))
        state = SimpleNamespace(
            settings=settings,
            mode=MODE_WRITE,
            effective_sandbox_mode=lambda: MODE_READ,
            approval="on-request",
            provider="openai",
            model_id="gpt-5",
            catalog=SimpleNamespace(window=lambda p, m: 200_000),
            runnable=fake_agent,
            session_id="fallback-session",
            memory=None,
            knowledge=None,
            plugin_skills=None,
            delegation=None,
            work_mode="plan",
            work_mode_prompt=lambda m: "计划模式" if m == "plan" else "",
            role_obj=role,
        )
        seen_args: dict = {}

        def fake_sys(mode, *args, **kwargs):
            seen_args["mode"] = mode
            seen_args.update(kwargs)
            return "回退提示词"

        with mock.patch.object(collect_mod, "system_instructions", side_effect=fake_sys), \
                mock.patch.object(collect_mod, "tools_for_policy", return_value=[]), \
                mock.patch.object(collect_mod, "count_text",
                                  side_effect=lambda t, m: tokens_mod.CountResult(len(t), False)), \
                mock.patch.object(collect_mod, "count_tool_schemas",
                                  side_effect=lambda p, m: tokens_mod.CountResult(0, False)):
            insight = collect_mod.collect(state)

        self.assertEqual(seen_args["mode"], MODE_READ)
        self.assertIn('<role name="auditor">', seen_args["role_prompt"])
        self.assertIn("严格只读审计。", seen_args["role_prompt"])
        by = {seg.en_name: seg for seg in insight.segments}
        self.assertIn("角色 (auditor)", by["Base Prompt"].source)


class SharedSubactorSupportTests(unittest.TestCase):
    def test_delegation_and_workflow_share_budgeted_summary_and_spill_full_text(self) -> None:
        self.assertIs(delegation_mod._budgeted_summary, subactor_support.budgeted_summary)
        self.assertIs(workflow_runtime_mod._budgeted_summary, subactor_support.budgeted_summary)

        lines = [f"line-{i:03d}: payload-content" for i in range(40)]
        full = "\n".join(lines)
        with tempfile.TemporaryDirectory() as tmp:
            spill = Path(tmp) / "sub" / "summary.md"
            result = subactor_support.budgeted_summary(full, 200, spill)
            self.assertIn("summary_spill", result)
            self.assertEqual(Path(result["summary_spill"]), spill)
            self.assertEqual(spill.read_text(encoding="utf-8"), full)
            content = result["content"]
            # 保留头部起始行与尾部结尾行，并附带预算截断与回读提示
            self.assertTrue(content.startswith("line-000:"))
            self.assertIn("line-039: payload-content", content)
            self.assertIn("结果超出 200 字符预算，已截断", content)
            self.assertIn(str(spill), content)

            # 未超预算时不截断、不落盘
            spill_unused = Path(tmp) / "unused.md"
            short = subactor_support.budgeted_summary("short text", 200, spill_unused)
            self.assertEqual(short, {"content": "short text"})
            self.assertFalse(spill_unused.exists())


if __name__ == "__main__":
    unittest.main()
