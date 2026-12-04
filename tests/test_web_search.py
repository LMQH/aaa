"""验证网页搜索的可见性、审批与各服务的结果收敛。"""

import importlib
import inspect
import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import httpx
from fixtures import FakeModel, text, tool_call

from aaa.config.settings import Settings
from aaa.runtime import agent as agent_mod
from aaa.runtime import prompt
from aaa.tools.builtin import web_search as web_search_mod

MODULES = {
    "keenable": "agno.tools.keenable",
    "baidu": "agno.tools.baidusearch",
    "exa": "agno.tools.exa",
    "tavily": "agno.tools.tavily",
    "serply": "agno.tools.serply",
    "searchapi": "agno.tools.searchapi",
    "sofya": "agno.tools.sofya",
    "perplexity": "agno.tools.perplexity",
    "parallel": "agno.tools.parallel",
    "valyu": "agno.tools.valyu",
    "oxylabs": "agno.tools.oxylabs",
}

# 每个服务的返回形状取自 Agno 3.1.12 源码中的字段名。
PAYLOADS = {
    "keenable": {"results": [{"title": "T", "url": "u", "content": "S"}]},
    "baidu": [{"title": "T", "url": "u", "abstract": "S"}],
    "exa": [{"title": "T", "url": "u", "text": "S"}],
    "tavily": {"query": "q", "results": [{"title": "T", "url": "u", "content": "S"}]},
    "serply": {"results": [{"title": "T", "link": "u", "description": "S"}]},
    "searchapi": {"organic_results": [{"title": "T", "link": "u", "snippet": "S"}]},
    "sofya": {"query": "q", "results": [{"title": "T", "url": "u", "content": "S"}]},
    "perplexity": [{"title": "T", "url": "u", "snippet": "S"}],
    "parallel": {"search_id": "x", "results": [{"title": "T", "url": "u", "excerpts": ["a", "b"]}]},
    "valyu": [{"title": "T", "url": "u", "content": "S"}],
    "oxylabs": {"tool": "search_google", "results": [{"title": "T", "url": "u", "description": "S"}]},
    "deepseek": {"results": [{"title": "T", "url": "u", "snippet": "S", "summary": "L"}]},
}


def _expected(provider: str, snippet: str = "S") -> list:
    return [{"title": "T", "url": "u", "snippet": snippet}]


class WebSearchTest(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(agent_mod, "DB_FILE", root / "sessions.db"))
        self.enterContext(patch.object(agent_mod, "DATA_DIR", root))
        self.enterContext(patch.object(prompt, "SYSTEM_PROMPT_FILE", root / "SYSTEM.md"))
        self.enterContext(patch.object(prompt, "APPEND_SYSTEM_PROMPT_FILE", root / "APPEND_SYSTEM.md"))

    def _agent(self, *script, provider=None):
        model = FakeModel(list(script))
        catalog = SimpleNamespace(
            require=lambda *_: (None, SimpleNamespace(context_window=100000)),
            build=lambda *_: model,
            fallbacks=lambda *_: [],
        )
        settings = Settings()
        if provider is not None:
            settings.set("tools.web_search", provider)
        agent = agent_mod.build_agent(catalog, "test", "model", "read-only", settings)
        self.addCleanup(agent.db.db_engine.dispose)
        return agent

    def test_default_does_not_advertise_search(self) -> None:
        agent = self._agent(text("完成"))
        agent.run("你好")
        names = {item["function"]["name"] for item in agent.model.invocations[0]["tools"]}
        self.assertNotIn("web_search", names)

    def test_configured_agent_advertises_single_entry_after_approval(self) -> None:
        agent = self._agent(tool_call("web_search", {"query": "public docs"}), text("完成"), provider="keenable")
        with patch("agno.tools.keenable.getenv", return_value=None), patch("agno.tools.keenable.httpx.post") as post:
            url = "https://api.keenable.ai/v1/search/public"
            post.return_value = httpx.Response(
                200, request=httpx.Request("POST", url),
                json={"results": [{"title": "Docs", "url": "https://example.com", "snippet": "Excerpt"}]},
            )
            paused = agent.run("搜索公开文档", session_id="s1")
            post.assert_not_called()
            requirement = paused.requirements[0]
            requirement.confirm()
            resumed = agent.continue_run(run_response=paused, requirements=[requirement])
        self.assertEqual(
            json.loads(next(t.result for t in resumed.tools if t.tool_name == "web_search")),
            [{"title": "Docs", "url": "https://example.com", "snippet": "Excerpt"}],
        )
        names = {item["function"]["name"] for item in agent.model.invocations[0]["tools"]}
        self.assertEqual({"web_search"} <= names, True)
        self.assertNotIn("keenable", names, "只应暴露统一入口")

    def test_every_provider_normalizes_to_same_shape(self) -> None:
        for provider, payload in PAYLOADS.items():
            snippet = "a\nb" if provider == "parallel" else "S"
            with self.subTest(provider=provider):
                tool = web_search_mod.build_web_search(provider)
                with patch.dict(web_search_mod._CALLS, {provider: lambda _q, p=payload: json.dumps(p)}):
                    self.assertEqual(json.loads(tool.entrypoint("q")), _expected(provider, snippet))

    def test_provider_errors_become_tool_text(self) -> None:
        for provider in PAYLOADS:
            with self.subTest(provider=provider):
                tool = web_search_mod.build_web_search(provider)
                with patch.dict(web_search_mod._CALLS, {provider: lambda _q: json.dumps({"error": "boom"})}):
                    self.assertTrue(tool.entrypoint("q").startswith(f"Error: {provider}"))
                with patch.dict(web_search_mod._CALLS, {provider: lambda _q: "not json"}):
                    self.assertTrue(tool.entrypoint("q").startswith(f"Error: {provider}"))

    def test_deepseek_calls_official_search_api_with_bearer_token(self) -> None:
        tool = web_search_mod.build_web_search("deepseek")
        response = MagicMock()
        response.__enter__.return_value.read.return_value = json.dumps(PAYLOADS["deepseek"]).encode()
        with patch.dict("os.environ", {"DEEPSEEK_API_KEY": "k"}), patch(
            "urllib.request.urlopen", return_value=response
        ) as urlopen:
            self.assertEqual(json.loads(tool.entrypoint("  DeepSeek V4  ")), _expected("deepseek"))
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.deepseek.com/v1/tools/search")
        self.assertEqual(request.get_header("Authorization"), "Bearer k")
        self.assertEqual(json.loads(request.data)["query"], "DeepSeek V4")
        self.assertFalse(json.loads(request.data)["need_content"])

    def test_deepseek_requires_key_and_reports_http_errors(self) -> None:
        tool = web_search_mod.build_web_search("deepseek")
        with patch.dict("os.environ", {}, clear=True):
            self.assertIn("DEEPSEEK_API_KEY", tool.entrypoint("q"))
        error = urllib.error.HTTPError(
            "https://api.deepseek.com/v1/tools/search", 402, "Payment Required", {},
            io.BytesIO(json.dumps({"error": {"message": "余额不足"}}).encode()),
        )
        with patch.dict("os.environ", {"DEEPSEEK_API_KEY": "k"}), patch(
            "urllib.request.urlopen", side_effect=error
        ):
            result = tool.entrypoint("q")
        self.assertIn("402", result)
        self.assertIn("余额不足", result)

    def test_non_auth_failure_does_not_point_at_the_key(self) -> None:
        tool = web_search_mod.build_web_search("exa")
        with patch.dict(web_search_mod._CALLS, {"exa": lambda _q: (_ for _ in ()).throw(RuntimeError("x"))}):
            result = tool.entrypoint("q")
        self.assertIn("RuntimeError", result)
        self.assertNotIn("EXA_API_KEY", result)

    def test_auth_failure_points_at_the_key(self) -> None:
        tool = web_search_mod.build_web_search("exa")
        with patch.dict(web_search_mod._CALLS, {"exa": lambda _q: (_ for _ in ()).throw(RuntimeError("HTTP 401"))}):
            self.assertIn("EXA_API_KEY", tool.entrypoint("q"))

    def test_client_error_strings_are_reported_as_tool_errors(self) -> None:
        tool = web_search_mod.build_web_search("valyu")
        with patch.dict(web_search_mod._CALLS, {"valyu": lambda _q: "Error: Valyu search failed: boom"}):
            result = tool.entrypoint("q")
        self.assertIn("valyu", result)
        self.assertIn("boom", result)

    def test_no_results_string_is_an_empty_list(self) -> None:
        tool = web_search_mod.build_web_search("keenable")
        with patch.dict(web_search_mod._CALLS, {"keenable": lambda _q: "No results found."}):
            self.assertEqual(tool.entrypoint("q"), "[]")

    def test_results_and_snippets_are_capped(self) -> None:
        tool = web_search_mod.build_web_search("keenable")
        payload = {"results": [
            {"title": f"T{i}", "url": f"u{i}", "content": "x" * 900} for i in range(20)
        ]}
        with patch.dict(web_search_mod._CALLS, {"keenable": lambda _q: json.dumps(payload)}):
            results = json.loads(tool.entrypoint("q"))
        self.assertEqual(len(results), web_search_mod.RESULTS_LIMIT)
        self.assertLessEqual(len(results[0]["snippet"]), web_search_mod.SNIPPET_LIMIT)
        self.assertTrue(results[0]["snippet"].endswith("…"))

    def test_all_modes_expose_web_search_when_enabled(self) -> None:
        from aaa.boundary.policy import MODES, sandbox_policy
        from aaa.config.settings import Settings
        from aaa.runtime.agent import tools_for_policy
        from aaa.tools.assemble import tool_names

        settings = Settings({"tools.web_search": "keenable"})
        for mode in MODES:
            with self.subTest(mode=mode):
                names = set(tool_names(tools_for_policy(sandbox_policy(mode), settings)))
                self.assertIn("web_search", names)

    def test_adapter_signatures_match_installed_agno(self) -> None:
        contracts = {
            "keenable": ("agno.tools.keenable", "KeenableTools", "web_search", ("format",)),
            "baidu": ("agno.tools.baidusearch", "BaiduSearchTools", "baidu_search", ()),
            "exa": ("agno.tools.exa", "ExaTools", "search_exa", ("text", "text_length_limit")),
            "tavily": ("agno.tools.tavily", "TavilyTools", "web_search_using_tavily",
                       ("include_answer", "enable_extract", "format")),
            "serply": ("agno.tools.serply", "SerplyTools", "search_web", ()),
            "searchapi": ("agno.tools.searchapi", "SearchApiTools", "search_google", ()),
            "sofya": ("agno.tools.sofya", "SofyaTools", "search_web", ("format", "include_answer")),
            "perplexity": ("agno.tools.perplexity", "PerplexitySearch", "search", ()),
            "parallel": ("agno.tools.parallel", "ParallelTools", "parallel_search", ("enable_extract",)),
            "valyu": ("agno.tools.valyu", "ValyuTools", "search_web",
                      ("enable_academic_search", "enable_paper_search")),
            "oxylabs": ("agno.tools.oxylabs", "OxylabsTools", "search_google", ()),
        }
        for provider, (module, name, method, kwargs) in contracts.items():
            with self.subTest(provider=provider):
                cls = getattr(importlib.import_module(module), name)
                self.assertTrue(hasattr(cls, method))
                params = inspect.signature(cls.__init__).parameters
                for kwarg in kwargs:
                    self.assertIn(kwarg, params)

    def test_all_provider_clients_are_installed(self) -> None:
        for provider, module in MODULES.items():
            with self.subTest(provider=provider):
                importlib.import_module(module)
        self.assertTrue(set(MODULES) <= set(web_search_mod.PROVIDERS))
        self.assertEqual(set(PAYLOADS), set(web_search_mod.PROVIDERS))
