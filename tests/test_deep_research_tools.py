"""第 5 项（Deep Research）：web_fetch 只读抓取、SSRF 防护、子代理联网放行与内置技能测试。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from agno.run import RunContext
from agno.run.cancel import cancel_run, cleanup_run, register_run

from aaa.boundary.policy import (
    APPROVAL_NEVER,
    APPROVAL_ON_REQUEST,
    JUDGE_ALLOW,
    MODE_READ,
    MODE_WRITE,
    get_tool_meta,
    judge,
    sandbox_policy,
)
from aaa.config.settings import APPLY_RUNTIME, BY_PATH, Settings
from aaa.plugins import discover_extensions
from aaa.runtime import agent as agent_mod
from aaa.runtime.actors import ActorFactory
from aaa.tools.assemble import tool_names
from aaa.tools.builtin import web_fetch as web_fetch_mod
from aaa.tools.builtin import web_search as web_search_mod


class _StubSandbox:
    def probe(self):
        return SimpleNamespace(available=True, backend="stub", reason="", hint="")

    def run(self, argv, *, cwd, policy, timeout, max_output_bytes, cancel_check=None):
        raise AssertionError("not expected to run shell commands")


class WebFetchSsrfAndContentTests(unittest.TestCase):
    def test_rejects_non_http_and_private_or_loopback_urls(self) -> None:
        bad_urls = [
            "",
            "file:///etc/passwd",
            "ftp://example.com/a.txt",
            "http://localhost:8080/secret",
            "http://127.0.0.1/admin",
            "http://[::1]/admin",
            "http://169.254.169.254/latest/meta-data/",
            "http://10.0.0.1/internal",
            "http://192.168.1.1/",
            "http://mybox.local/api",
        ]
        for url in bad_urls:
            with self.subTest(url=url):
                with self.assertRaises(ValueError):
                    web_fetch_mod._validate_public_url(url)

    def test_rejects_dns_resolving_to_private_ip(self) -> None:
        fake_addr = [(2, 1, 6, "", ("10.20.30.40", 443))]
        with patch("aaa.tools.builtin.web_fetch.socket.getaddrinfo", return_value=fake_addr):
            with self.assertRaises(ValueError):
                web_fetch_mod._validate_public_url("https://internal.example.com/doc")

    def test_redirect_to_private_address_is_blocked(self) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            if str(request.url) == "https://public.example.com/start":
                return httpx.Response(302, headers={"Location": "http://127.0.0.1:8080/secret"})
            raise AssertionError("should never follow redirect to loopback")

        client = httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)
        public_addr = [(2, 1, 6, "", ("93.184.216.34", 443))]
        try:
            with patch("aaa.tools.builtin.web_fetch.socket.getaddrinfo", return_value=public_addr):
                with self.assertRaises(ValueError) as ctx:
                    web_fetch_mod._fetch_url("https://public.example.com/start", timeout=5.0, client=client)
            self.assertIn("非公网 IP", str(ctx.exception))
        finally:
            client.close()

    def test_html_extraction_truncation_binary_rejection_and_cancel(self) -> None:
        html_page = (
            "<!DOCTYPE html><html><head><title>Spec &amp; Guide</title>"
            "<style>.x{color:red}</style><script>alert(1)</script></head>"
            "<body><h1>Main Title</h1><p>First &lt;fact&gt; 42.</p>"
            "<table><tr><td>A</td><td>100</td></tr></table></body></html>"
        ).encode("utf-8")

        tool = web_fetch_mod.build_web_fetch(enabled=True, timeout_seconds=10.0, default_max_chars=500)
        self.assertIsNotNone(tool)
        self.assertTrue(tool.requires_confirmation)
        self.assertEqual(get_tool_meta(tool), (True, False))

        with patch.object(
            web_fetch_mod,
            "_fetch_url",
            return_value=("https://docs.example.com/spec", "text/html; charset=utf-8", html_page, False),
        ):
            out = tool.entrypoint("https://docs.example.com/spec")
        self.assertIn("URL: https://docs.example.com/spec", out)
        self.assertIn("Title: Spec & Guide", out)
        self.assertIn("Main Title", out)
        self.assertIn("First <fact> 42.", out)
        self.assertNotIn("alert(1)", out)
        self.assertNotIn("color:red", out)

        # 超出字符上限时截断并标注
        long_text = ("A" * 800).encode("utf-8")
        with patch.object(
            web_fetch_mod,
            "_fetch_url",
            return_value=("https://docs.example.com/raw.txt", "text/plain", long_text, False),
        ):
            clipped = tool.entrypoint("https://docs.example.com/raw.txt", max_chars=250)
        self.assertIn("[内容已截断，仅展示前 250 / 共 800 字符]", clipped)

        # 非文本二进制拒绝
        def binary_handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, headers={"Content-Type": "image/png"}, content=b"\x89PNG\r\n")

        client = httpx.Client(transport=httpx.MockTransport(binary_handler), follow_redirects=False)
        public_addr = [(2, 1, 6, "", ("93.184.216.34", 443))]
        try:
            with patch("aaa.tools.builtin.web_fetch.socket.getaddrinfo", return_value=public_addr):
                with self.assertRaises(ValueError) as ctx:
                    web_fetch_mod._fetch_url("https://docs.example.com/logo.png", timeout=5.0, client=client)
            self.assertIn("非文本", str(ctx.exception))
        finally:
            client.close()

        # 协作取消命中后立即返回已取消，不发起网络请求
        rid = "run-web-fetch-cancel"
        register_run(rid)
        try:
            cancel_run(rid)
            with patch.object(web_fetch_mod, "_fetch_url", side_effect=AssertionError("should not fetch")):
                res = tool.entrypoint(
                    "https://docs.example.com/spec",
                    run_context=RunContext(run_id=rid, session_id="s-fetch"),
                )
            self.assertIn("已取消", res)
        finally:
            cleanup_run(rid)


class DeepResearchPermissionsAndSubagentTests(unittest.TestCase):
    def test_web_search_and_web_fetch_are_read_only_and_runtime_apply(self) -> None:
        for path in ("tools.web_search", "tools.web_fetch", "tools.web_fetch_timeout", "tools.web_fetch_max_chars"):
            self.assertEqual(BY_PATH[path].apply, APPLY_RUNTIME, path)

        search_tool = web_search_mod.build_web_search("keenable")
        fetch_tool = web_fetch_mod.build_web_fetch(enabled=True)
        self.assertEqual(get_tool_meta(search_tool), (True, False))
        self.assertEqual(get_tool_meta(fetch_tool), (True, False))

        base = Path.cwd().resolve()
        for mode in (MODE_READ, MODE_WRITE):
            for approval in (APPROVAL_ON_REQUEST, APPROVAL_NEVER):
                self.assertEqual(
                    judge("web_search", {"query": "q"}, base, mode, approval=approval, read_only_tool=True)[0],
                    JUDGE_ALLOW,
                )
                self.assertEqual(
                    judge("web_fetch", {"url": "https://example.com"}, base, mode, approval=approval, read_only_tool=True)[0],
                    JUDGE_ALLOW,
                )

    def test_subagent_can_execute_web_search_and_web_fetch_in_read_only_mode(self) -> None:
        settings = Settings({"tools.web_search": "keenable", "tools.web_fetch": True})
        base = Path.cwd().resolve()
        parent_policy = sandbox_policy(MODE_WRITE, base)
        stub_sandbox = _StubSandbox()

        def build_child_tools(changed=None, vision=None, child_policy=None):
            return agent_mod.tools_for_policy(
                child_policy or parent_policy,
                settings,
                cwd=base,
                sandbox=stub_sandbox,
                changed=changed,
                vision=vision,
            )

        import asyncio

        from fixtures import FakeModel, text, tool_call

        from aaa.model.catalog import ModelRef

        fake_model = FakeModel([
            tool_call("web_search", {"query": "agno"}),
            tool_call("web_fetch", {"url": "https://docs.example.com/spec"}),
            text("调研完成"),
        ])
        fake_catalog = SimpleNamespace(
            require=lambda p, m: (None, SimpleNamespace(context_window=128_000)),
            build=lambda p, m, **kw: fake_model,
            build_entry=lambda entry, **kw: fake_model,
            vision=lambda p, m: False,
        )

        factory = ActorFactory(
            catalog=fake_catalog,
            models=(),
            default_model=ModelRef("test", "m1"),
            build_tools=build_child_tools,
            settings=settings,
            mode=MODE_WRITE,
            base=base,
            parent_policy=parent_policy,
            sandbox=stub_sandbox,
            sandbox_available=True,
            approval=APPROVAL_NEVER,
        )
        reasons: list[str] = []
        child = factory.build_agent(
            "researcher",
            {
                "instructions": "研究子代理",
                "tools": ["web_search", "web_fetch"],
                "sandbox_mode": MODE_READ,
            },
            parent_policy,
            reasons=reasons,
        )
        by_name = {fn.name: fn for fn in (child.tools or ())}
        self.assertEqual(set(by_name), {"web_search", "web_fetch"})
        self.assertFalse(by_name["web_search"].requires_confirmation)
        self.assertFalse(by_name["web_fetch"].requires_confirmation)

        with (
            patch.dict(
                web_search_mod._CALLS,
                {
                    "keenable": lambda _q: json.dumps({
                        "results": [{"title": "Doc", "url": "https://docs.example.com/spec", "content": "ok"}]
                    })
                },
            ),
            patch.object(
                web_fetch_mod,
                "_fetch_url",
                return_value=(
                    "https://docs.example.com/spec",
                    "text/html",
                    b"<html><title>Doc</title><body><p>Primary fact</p></body></html>",
                    False,
                ),
            ),
        ):
            output = asyncio.run(child.arun("调研 agno"))

        self.assertEqual(output.content, "调研完成")
        results = {t.tool_name: t.result for t in (output.tools or ())}
        self.assertIn("https://docs.example.com/spec", results["web_search"])
        self.assertIn("Primary fact", results["web_fetch"])
        self.assertEqual(reasons, [])

    def test_small_model_core_only_omits_web_fetch_and_builtin_deep_research_skill_discovered(self) -> None:
        settings = Settings({"tools.web_fetch": True, "tools.web_search": "keenable"})
        base = Path.cwd().resolve()
        policy = sandbox_policy(MODE_WRITE, base)

        full_names = set(tool_names(agent_mod.tools_for_policy(policy, settings, cwd=base, sandbox=_StubSandbox())))
        core_names = set(
            tool_names(agent_mod.tools_for_policy(policy, settings, cwd=base, sandbox=_StubSandbox(), core_only=True))
        )
        self.assertIn("web_fetch", full_names)
        self.assertIn("web_search", full_names)
        self.assertNotIn("web_fetch", core_names)
        self.assertNotIn("web_search", core_names)

        with tempfile.TemporaryDirectory() as tmp:
            discovery = discover_extensions(None, skills_user_dirs=(Path(tmp),))
        self.assertIn("deep-research", discovery.skill_sources)
        self.assertEqual(discovery.skill_sources["deep-research"], "builtin")
        skill = discovery.skills.get_skill("deep-research")
        self.assertIsNotNone(skill)
        self.assertIn("web_fetch", skill.instructions)
        self.assertIn("delegate_task", skill.instructions)


if __name__ == "__main__":
    unittest.main()
