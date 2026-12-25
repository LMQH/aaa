"""第 18 项：超时治理、小窗口 5 件套自适应、本地探测与小模型适配模式测试。"""

from __future__ import annotations

import http.server
import json
import tempfile
import threading
import unittest
from pathlib import Path

import httpx
from agno.offload.store import ResultStore
from agno.skills import LocalSkills, Skills
from agno.tools.function import Function

from aaa.boundary.policy import DEFAULT_MODE, MODE_READ
from aaa.cli.prediction import should_skip_prediction
from aaa.config.loader import is_local_base_url, probe_models
from aaa.config.settings import Settings
from aaa.context.params import (
    compact_threshold,
    compaction_budget,
    history_runs,
    resolve_small_model_profile,
)
from aaa.model.catalog import Catalog
from aaa.model.provider import Channel, ChannelModel, build_model
from aaa.model.transport import build_http_timeout
from aaa.runtime.agent import build_agent, model_tool_count
from aaa.runtime.delegation_registry import DelegationRegistry
from aaa.tools.assemble import tool_names
from aaa.workflow.registry import WorkflowRegistry


class _StubSandbox:
    def probe(self):
        return type("Probe", (), {"available": True, "backend": "stub", "reason": "", "hint": ""})()

    def run(self, argv, *, cwd, policy, timeout, max_output_bytes, cancel_check=None):
        raise AssertionError("not expected to execute commands in assembly test")


class TimeoutAndHttpConfigTests(unittest.TestCase):
    def test_default_timeouts_and_split_httpx_timeout(self) -> None:
        settings = Settings()
        self.assertEqual(settings.get("model.timeout"), 600)
        self.assertEqual(settings.get("goal.judge_timeout"), 60.0)

        t600 = build_http_timeout(600)
        self.assertIsInstance(t600, httpx.Timeout)
        self.assertEqual(t600.read, 600.0)
        self.assertEqual(t600.connect, 15.0)
        self.assertEqual(t600.write, 60.0)
        self.assertEqual(t600.pool, 30.0)

        t5 = build_http_timeout(5)
        self.assertEqual(t5.read, 5.0)
        self.assertEqual(t5.connect, 5.0)
        self.assertEqual(t5.write, 5.0)
        self.assertEqual(t5.pool, 5.0)

        channel = Channel(
            id="local",
            name="Local",
            api="openai-completions",
            base_url="http://127.0.0.1:11434/v1",
            api_key="local",
            models=(ChannelModel(id="m1", context_window=32768),),
        )
        model = build_model(channel, channel.models[0], settings)
        try:
            self.assertEqual(model.timeout, 600)
            self.assertEqual(model.http_client.timeout.read, 600.0)
            self.assertEqual(model.http_client.timeout.connect, 15.0)
        finally:
            model.http_client.close()


class SmallWindowAdaptiveParamsTests(unittest.TestCase):
    def test_five_adaptive_knobs_across_window_sizes(self) -> None:
        s = Settings()
        # 8k / 16k 不再坍缩到 1
        self.assertEqual(compact_threshold(8_192, s), 6_144)
        self.assertEqual(compact_threshold(16_384, s), 12_288)
        self.assertEqual(compact_threshold(32_768, s), 24_576)
        self.assertEqual(compact_threshold(65_536, s), 49_152)
        # 128k+ 保持 85% 行为完全不变
        self.assertEqual(compact_threshold(131_072, s), 111_412)
        self.assertEqual(compact_threshold(200_000, s), 170_000)
        self.assertEqual(compact_threshold(1_000_000, s), 850_000)

        self.assertEqual(compaction_budget(s, window=16_384), 3_276)
        self.assertEqual(compaction_budget(s, window=32_768), 6_553)
        self.assertEqual(compaction_budget(s, window=131_072), 10_000)

        self.assertEqual(history_runs(s, window=16_384), 4)
        self.assertEqual(history_runs(s, window=32_768), 4)
        self.assertEqual(history_runs(s, window=65_536), 8)
        self.assertEqual(history_runs(s, window=131_072), 15)

        p16 = resolve_small_model_profile(16_384, s)
        self.assertTrue(p16.active)
        self.assertEqual(p16.reason, "auto")
        self.assertEqual(p16.offload_threshold_chars, 4_000)
        self.assertEqual(p16.offload_preview_chars, 600)
        self.assertEqual(p16.project_max_chars, 2_000)
        self.assertEqual(p16.tool_call_limit, 20)

        p64 = resolve_small_model_profile(65_536, s)
        self.assertFalse(p64.active)
        self.assertEqual(p64.offload_threshold_chars, 8_000)
        self.assertEqual(p64.offload_preview_chars, 800)
        self.assertEqual(p64.project_max_chars, 4_000)
        self.assertIsNone(p64.tool_call_limit)

        p200 = resolve_small_model_profile(200_000, s)
        self.assertFalse(p200.active)
        self.assertEqual(p200.offload_threshold_chars, 16_000)
        self.assertEqual(p200.offload_preview_chars, 1_200)
        self.assertEqual(p200.project_max_chars, 8_000)
        self.assertIsNone(p200.tool_call_limit)

    def test_small_model_mode_on_and_off_override_window(self) -> None:
        forced_on = Settings({"model.small_model_mode": "on", "model.small_model_tool_call_limit": 0})
        p_on = resolve_small_model_profile(200_000, forced_on)
        self.assertTrue(p_on.active)
        self.assertEqual(p_on.reason, "on")
        self.assertIsNone(p_on.tool_call_limit)
        self.assertEqual(p_on.offload_threshold_chars, 4_000)

        forced_off = Settings({"model.small_model_mode": "off"})
        p_off = resolve_small_model_profile(16_384, forced_off)
        self.assertFalse(p_off.active)
        self.assertEqual(p_off.reason, "off")
        # 关闭裁剪模式时，小窗口仍保留 ResultStore 与 AGENTS.md 保护
        self.assertEqual(p_off.offload_threshold_chars, 4_000)
        self.assertEqual(p_off.project_max_chars, 2_000)


class LocalWindowProbeTests(unittest.TestCase):
    def test_is_local_base_url(self) -> None:
        self.assertTrue(is_local_base_url("http://localhost:11434/v1"))
        self.assertTrue(is_local_base_url("http://127.0.0.1:1234/v1"))
        self.assertFalse(is_local_base_url("https://api.openai.com/v1"))

    def test_probe_models_reads_lmstudio_and_ollama_windows(self) -> None:
        mode = {"backend": "lmstudio"}

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_GET(self):
                if self.path == "/v1/models":
                    payload = {"data": [{"id": "minicpm5-15b"}, {"id": "qwen3-8b"}]}
                    body = json.dumps(payload).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path == "/api/v0/models" and mode["backend"] == "lmstudio":
                    payload = {
                        "data": [
                            {"id": "minicpm5-15b", "loaded_context_length": 32768, "max_context_length": 131072},
                            {"id": "qwen3-8b", "max_context_length": 40960},
                        ]
                    }
                    body = json.dumps(payload).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

            def do_POST(self):
                if self.path == "/api/show" and mode["backend"] == "ollama":
                    length = int(self.headers.get("Content-Length", "0"))
                    req = json.loads(self.rfile.read(length).decode("utf-8"))
                    if req.get("name") == "minicpm5-15b":
                        payload = {"model_info": {"minicpm.context_length": 32768}}
                    else:
                        payload = {"parameters": "num_ctx 16384\ntemperature 0.7"}
                    body = json.dumps(payload).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_response(404)
                self.end_headers()

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            models, windows = probe_models(f"http://127.0.0.1:{port}/v1", "local")
            self.assertEqual(models, ["minicpm5-15b", "qwen3-8b"])
            self.assertEqual(windows["minicpm5-15b"], 32768)
            self.assertEqual(windows["qwen3-8b"], 40960)

            mode["backend"] = "ollama"
            models2, windows2 = probe_models(f"http://127.0.0.1:{port}/v1", "local")
            self.assertEqual(models2, ["minicpm5-15b", "qwen3-8b"])
            self.assertEqual(windows2["minicpm5-15b"], 32768)
            self.assertEqual(windows2["qwen3-8b"], 16384)
        finally:
            server.shutdown()
            server.server_close()


class SmallModelAgentAssemblyTests(unittest.TestCase):
    def _make_catalog(self, settings: Settings) -> Catalog:
        channels = {
            "local": Channel(
                id="local",
                name="LM Studio",
                api="openai-completions",
                base_url="http://127.0.0.1:1234/v1",
                api_key="local",
                models=(
                    ChannelModel(id="small-32k", context_window=32_768),
                    ChannelModel(id="big-200k", context_window=200_000),
                ),
            ),
        }
        return Catalog(channels, settings)

    def _make_skill_dir(self, root: Path) -> Skills:
        skill = root / "demo-skill"
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text("---\nname: demo-skill\ndescription: demo\n---\nbody\n", encoding="utf-8")
        return Skills(loaders=[LocalSkills(str(root))])

    def test_small_model_assembly_trims_tools_skills_prompt_and_keeps_memory_and_safety(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            skills = self._make_skill_dir(tmp_path / "skills")
            delegation = DelegationRegistry(tmp_path / "delegations")
            workflows = WorkflowRegistry(tmp_path / "workflows")
            mcp_extra = [Function(name="mcp_demo_ping", entrypoint=lambda: "ok")]

            settings = Settings()
            catalog = self._make_catalog(settings)

            small_agent = build_agent(
                catalog,
                "local",
                "small-32k",
                DEFAULT_MODE,
                settings,
                extra_tools=mcp_extra,
                skills=skills,
                memory="builtin",
                delegation=delegation,
                workflows=workflows,
                sandbox=_StubSandbox(),
                cwd=tmp_path,
            )
            big_agent = build_agent(
                catalog,
                "local",
                "big-200k",
                DEFAULT_MODE,
                settings,
                extra_tools=mcp_extra,
                skills=skills,
                memory="builtin",
                delegation=delegation,
                workflows=workflows,
                sandbox=_StubSandbox(),
                cwd=tmp_path,
            )

            small_names = set(tool_names(list(small_agent.tools or ())))
            big_names = set(tool_names(list(big_agent.tools or ())))

            # 核心文件与命令工具保留
            for core in ("read_file", "edit_file", "write_file", "grep", "find", "run_shell_command"):
                self.assertIn(core, small_names)
            # 委派 / Workflow / Todo / 后台作业 / MCP 全部停装
            for trimmed in ("delegate_task", "run_workflow", "todo_add", "job_output", "job_kill", "mcp_demo_ping"):
                self.assertNotIn(trimmed, small_names)
                self.assertIn(trimmed, big_names)
            # 内置记忆开启时保留记忆能力
            self.assertTrue(small_agent.enable_agentic_memory)
            self.assertIsNotNone(small_agent.memory_manager)
            # 自动技能索引省略（手动 $skill 仍在宿主层可用）
            self.assertIsNone(small_agent.skills)
            self.assertIsNotNone(big_agent.skills)
            # 工具数显著减少
            self.assertLess(model_tool_count(small_agent), model_tool_count(big_agent))
            # 紧凑提示词明显更短，但仍包含权限与沙箱标记
            self.assertLess(len(str(small_agent.instructions)), len(str(big_agent.instructions)))
            self.assertIn("<permission_mode>workspace-write</permission_mode>", str(small_agent.instructions))
            # ResultStore 与 Compaction 与 tool_call_limit 生效
            self.assertIsInstance(small_agent.offload_tool_results, ResultStore)
            self.assertEqual(small_agent.offload_tool_results.threshold_chars, 4_000)
            self.assertEqual(big_agent.offload_tool_results.threshold_chars, 16_000)
            self.assertEqual(small_agent.compaction.compact_at_tokens, 24_576)
            self.assertEqual(small_agent.compaction.uncompacted_runs, 4)
            self.assertEqual(small_agent.tool_call_limit, 20)
            self.assertIsNone(big_agent.tool_call_limit)

            # 只读模式下安全边界不降级：写工具依旧挂确认暂停
            ro_agent = build_agent(
                catalog,
                "local",
                "small-32k",
                MODE_READ,
                settings,
                sandbox=_StubSandbox(),
                cwd=tmp_path,
            )
            self.assertIn("<permission_mode>read-only</permission_mode>", str(ro_agent.instructions))
            write_fn = None
            for tool in ro_agent.tools or ():
                fns = getattr(tool, "functions", None)
                if isinstance(fns, dict) and "write_file" in fns:
                    write_fn = fns["write_file"]
            self.assertIsNotNone(write_fn)
            self.assertTrue(write_fn.requires_confirmation)

            # /insight 与 startup_lines 同源感知小模型适配模式
            from types import SimpleNamespace

            from aaa import insight as insight_mod
            from aaa.cli.state import AppState

            fake_state = SimpleNamespace(
                runnable=small_agent,
                provider="local",
                model_id="small-32k",
                mode=DEFAULT_MODE,
                approval="on-request",
                settings=settings,
                catalog=catalog,
                memory="builtin",
                knowledge=None,
                plugin_skills=skills,
                skill_sources={"demo-skill": "user"},
                mcp_status={},
                plugin_extensions=[],
                extension_registry=SimpleNamespace(loaded=[]),
                session_id="s-small",
                work_mode="default",
                work_modes=(),
                sandbox=_StubSandbox(),
                delegation=delegation,
                workflows=workflows,
            )
            ins = insight_mod.collect(fake_state)
            self.assertIsNotNone(ins.small_model_note)
            self.assertIn("auto", ins.small_model_note)
            skill_seg = next(seg for seg in ins.segments if seg.en_name == "Skill Injections")
            self.assertEqual(skill_seg.count.tokens, 0)
            self.assertIn("小模型适配", skill_seg.source)

            lines = AppState.startup_lines(fake_state)
            self.assertTrue(any("小模型适配：已启用" in line for line in lines))
            self.assertTrue(any("仅手动 $触发" in line for line in lines))


class PredictionSlotProtectionTests(unittest.TestCase):
    def test_skip_prediction_for_local_contention_and_keep_external_tiny(self) -> None:
        # 本地同端点：即使非小模型模式也跳过，避免单卡排队
        self.assertTrue(
            should_skip_prediction(
                small_model_active=False,
                main_base_url="http://127.0.0.1:1234/v1",
                tiny_base_url="http://127.0.0.1:1234/v1/",
            )
        )
        # 小模型模式 + 本地 tiny：跳过
        self.assertTrue(
            should_skip_prediction(
                small_model_active=True,
                main_base_url="http://localhost:11434/v1",
                tiny_base_url="http://127.0.0.1:1234/v1",
            )
        )
        # 小模型模式 + 外部云端快模型 tiny：不跳过
        self.assertFalse(
            should_skip_prediction(
                small_model_active=True,
                main_base_url="http://127.0.0.1:1234/v1",
                tiny_base_url="https://api.deepseek.com",
            )
        )
        # 常规云端模型：不跳过
        self.assertFalse(
            should_skip_prediction(
                small_model_active=False,
                main_base_url="https://api.openai.com/v1",
                tiny_base_url="https://api.openai.com/v1",
            )
        )


if __name__ == "__main__":
    unittest.main()
