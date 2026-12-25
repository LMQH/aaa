"""备忘第 22 项（任务 1 + 任务 3）：压缩防锁死与残缺 tool_calls arguments 出站兜底。"""

from __future__ import annotations

import http.server
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Iterator
from unittest import mock

import httpx
from agno.db.sqlite import SqliteDb

from aaa.boundary.policy import DEFAULT_MODE
from aaa.config.settings import Settings
from aaa.model.catalog import Catalog
from aaa.model.provider import Channel, ChannelModel
from aaa.model.transport import (
    build_abortable_http_client,
    sanitize_chat_completion_request,
)
from aaa.runtime.agent import build_agent


class _StubSandbox:
    def probe(self):
        return type("Probe", (), {"available": True, "backend": "stub", "reason": "", "hint": ""})()

    def run(self, argv, *, cwd, policy, timeout, max_output_bytes, cancel_check=None):
        raise AssertionError("not expected to execute commands in assembly test")


class _UnbufferedStream(httpx.SyncByteStream):
    def __iter__(self) -> Iterator[bytes]:
        yield b'{"messages": []}'


class CompactionFoldRatioTests(unittest.TestCase):
    def test_build_agent_disables_enforce_min_fold_ratio(self) -> None:
        settings = Settings()
        channels = {
            "local": Channel(
                id="local",
                name="Local",
                api="openai-completions",
                base_url="http://127.0.0.1:1234/v1",
                api_key="local",
                models=(ChannelModel(id="m-32k", context_window=32_768),),
            ),
        }
        catalog = Catalog(channels, settings)
        with tempfile.TemporaryDirectory(prefix="aaa-compaction-test-") as tmp:
            tmp_path = Path(tmp)
            db = SqliteDb(db_file=str(tmp_path / "sessions.db"))
            with mock.patch("aaa.runtime.agent._session_db", return_value=db):
                agent = build_agent(
                    catalog,
                    "local",
                    "m-32k",
                    DEFAULT_MODE,
                    settings,
                    sandbox=_StubSandbox(),
                    cwd=tmp_path,
                )
            self.assertIsNotNone(agent.compaction)
            self.assertFalse(agent.compaction.enforce_min_fold_ratio)
            self.assertTrue(agent.compaction.on_context_overflow)
            self.assertTrue(agent.compaction.store_compacted_messages)
            self.assertTrue(agent.compaction.search_compacted_messages)


class SanitizeChatCompletionRequestTests(unittest.TestCase):
    def test_valid_chat_completion_request_returns_same_object_without_byte_change(self) -> None:
        # 刻意使用带空白与换行缩进的原始 JSON，验证合法请求不做重序列化（零字节改动）。
        raw_bytes = (
            b'{\n'
            b'  "model": "demo-model",\n'
            b'  "messages": [\n'
            b'    {"role": "user", "content": "hi"},\n'
            b'    {\n'
            b'      "role": "assistant",\n'
            b'      "content": null,\n'
            b'      "tool_calls": [\n'
            b'        {"id": "call_1", "type": "function", "function": {"name": "read_file", "arguments": "{\\"path\\": \\"README.md\\"}"}},\n'
            b'        {"id": "call_2", "type": "function", "function": {"name": "noop", "arguments": "{}"}}\n'
            b'      ]\n'
            b'    }\n'
            b'  ]\n'
            b'}\n'
        )
        request = httpx.Request(
            "POST",
            "https://api.example.com/v1/chat/completions",
            headers={"Content-Type": "application/json; charset=utf-8", "X-Test": "keep"},
            content=raw_bytes,
            extensions={"timeout": {"read": 300.0}},
        )

        result = sanitize_chat_completion_request(request)

        self.assertIs(result, request)
        self.assertEqual(result.content, raw_bytes)
        self.assertEqual(result.headers["content-length"], str(len(raw_bytes)))

    def test_non_target_requests_pass_through_unchanged(self) -> None:
        malformed_payload = {
            "model": "m",
            "messages": [
                {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "call_bad",
                            "type": "function",
                            "function": {"name": "write_file", "arguments": '{"path": "a.py"'},
                        }
                    ],
                }
            ],
        }
        cases = [
            httpx.Request("POST", "https://api.example.com/v1/responses", json=malformed_payload),
            httpx.Request("POST", "https://api.example.com/v1/messages", json=malformed_payload),
            httpx.Request(
                "POST",
                "https://api.example.com/v1/chat/completions/extra",
                json=malformed_payload,
            ),
            httpx.Request("GET", "https://api.example.com/v1/chat/completions"),
            httpx.Request(
                "POST",
                "https://api.example.com/v1/chat/completions",
                headers={"Content-Type": "text/plain"},
                content=json.dumps(malformed_payload).encode("utf-8"),
            ),
            httpx.Request(
                "POST",
                "https://api.example.com/v1/chat/completions",
                headers={"Content-Type": "application/json"},
                content=b"{not-valid-json",
            ),
            httpx.Request(
                "POST",
                "https://api.example.com/v1/chat/completions",
                headers={"Content-Type": "application/json"},
                content=b"",
            ),
            httpx.Request(
                "POST",
                "https://api.example.com/v1/chat/completions",
                headers={"Content-Type": "application/json"},
                content=b"\xff\xfe\xfd",
            ),
            httpx.Request(
                "POST",
                "https://api.example.com/v1/chat/completions",
                headers={"Content-Type": "application/json"},
                stream=_UnbufferedStream(),
            ),
        ]

        for req in cases:
            with self.subTest(method=req.method, path=req.url.path, ct=req.headers.get("content-type")):
                self.assertIs(sanitize_chat_completion_request(req), req)

    def test_malformed_and_empty_tool_call_arguments_are_wrapped_and_content_length_updated(self) -> None:
        truncated_arg = '{"path": "src/demo.py", "content": "未闭合的字符串截断'
        empty_arg = ""
        whitespace_arg = "   \t\n  "
        valid_arg = '{"path": "ok.py"}'
        user_arg = '{"not": "assistant'

        payload = {
            "model": "demo-model",
            "messages": [
                {
                    "role": "user",
                    "content": "go",
                    "tool_calls": [
                        {"id": "u1", "type": "function", "function": {"name": "x", "arguments": user_arg}}
                    ],
                },
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {"id": "c_ok", "type": "function", "function": {"name": "read_file", "arguments": valid_arg}},
                        {"id": "c_trunc", "type": "function", "function": {"name": "write_file", "arguments": truncated_arg}},
                        {"id": "c_empty", "type": "function", "function": {"name": "noop", "arguments": empty_arg}},
                        {"id": "c_ws", "type": "function", "function": {"name": "noop2", "arguments": whitespace_arg}},
                    ],
                },
            ],
        }
        request = httpx.Request(
            "POST",
            "https://api.example.com/v1/chat/completions?api-version=2025-01",
            headers={
                "Authorization": "Bearer secret-token",
                "Content-Type": "application/json",
                "X-Trace-Id": "trace-42",
            },
            json=payload,
            extensions={"timeout": {"connect": 15.0, "read": 600.0}},
        )

        with self.assertLogs("aaa.model.transport", level="WARNING") as logs:
            sanitized = sanitize_chat_completion_request(request)

        self.assertIsNot(sanitized, request)
        self.assertEqual(sanitized.method, "POST")
        self.assertEqual(str(sanitized.url), str(request.url))
        self.assertEqual(sanitized.headers["authorization"], "Bearer secret-token")
        self.assertEqual(sanitized.headers["x-trace-id"], "trace-42")
        self.assertEqual(sanitized.headers["content-type"], "application/json")
        self.assertEqual(sanitized.extensions, request.extensions)
        self.assertEqual(int(sanitized.headers["content-length"]), len(sanitized.content))
        self.assertTrue(any("3" in entry for entry in logs.output))

        parsed = json.loads(sanitized.content.decode("utf-8"))
        # 非 assistant 消息不修改
        self.assertEqual(parsed["messages"][0]["tool_calls"][0]["function"]["arguments"], user_arg)

        repaired_calls = parsed["messages"][1]["tool_calls"]
        self.assertEqual(repaired_calls[0]["function"]["arguments"], valid_arg)
        self.assertEqual(
            json.loads(repaired_calls[1]["function"]["arguments"]),
            {"_malformed_arguments": truncated_arg},
        )
        self.assertEqual(repaired_calls[2]["function"]["arguments"], "{}")
        self.assertEqual(repaired_calls[3]["function"]["arguments"], "{}")


class TransportSanitizeIntegrationTests(unittest.TestCase):
    def test_abortable_client_sanitizes_truncated_tool_call_arguments_end_to_end(self) -> None:
        received: list[dict] = []

        class _StrictGatewayHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                return

            def do_POST(self):
                if not self.path.endswith("/chat/completions"):
                    self.send_response(404)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                length = int(self.headers.get("Content-Length", "0"))
                raw_body = self.rfile.read(length)
                data = json.loads(raw_body.decode("utf-8"))

                for msg in data.get("messages", []):
                    if msg.get("role") != "assistant":
                        continue
                    for tc in msg.get("tool_calls") or []:
                        raw_args = (tc.get("function") or {}).get("arguments", "")
                        try:
                            if not isinstance(raw_args, str) or not raw_args.strip():
                                raise ValueError("empty arguments")
                            json.loads(raw_args)
                        except (ValueError, json.JSONDecodeError):
                            err_html = b"<html><body><h1>500 Internal Server Error</h1></body></html>"
                            self.send_response(500)
                            self.send_header("Content-Type", "text/html; charset=utf-8")
                            self.send_header("Content-Length", str(len(err_html)))
                            self.end_headers()
                            self.wfile.write(err_html)
                            return

                received.append(data)
                resp_body = json.dumps(
                    {
                        "id": "chatcmpl-test",
                        "object": "chat.completion",
                        "choices": [
                            {
                                "index": 0,
                                "message": {"role": "assistant", "content": "ok"},
                                "finish_reason": "stop",
                            }
                        ],
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp_body)))
                self.end_headers()
                self.wfile.write(resp_body)

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _StrictGatewayHandler)
        port = server.server_address[1]
        threading.Thread(target=server.serve_forever, daemon=True).start()

        truncated_arg = '{"path": "src/main.py", "content": "truncated...'
        valid_arg = '{"path": "README.md"}'
        payload = {
            "model": "local-model",
            "messages": [
                {"role": "user", "content": "edit file"},
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_valid",
                            "type": "function",
                            "function": {"name": "read_file", "arguments": valid_arg},
                        },
                        {
                            "id": "call_truncated",
                            "type": "function",
                            "function": {"name": "write_file", "arguments": truncated_arg},
                        },
                    ],
                },
                {"role": "tool", "tool_call_id": "call_valid", "content": "ok"},
                {"role": "tool", "tool_call_id": "call_truncated", "content": "tool error"},
                {"role": "user", "content": "continue"},
            ],
        }
        url = f"http://127.0.0.1:{port}/v1/chat/completions"

        env_patch = {"NO_PROXY": "127.0.0.1,localhost", "no_proxy": "127.0.0.1,localhost"}
        try:
            with mock.patch.dict(os.environ, env_patch):
                # 对照：未经兜底的普通客户端会被严格服务端返回 500 HTML。
                with httpx.Client(timeout=10.0) as raw_client:
                    raw_resp = raw_client.post(url, json=payload)
                    self.assertEqual(raw_resp.status_code, 500)
                    self.assertIn("text/html", raw_resp.headers.get("content-type", ""))

                # 经 build_abortable_http_client() 发送时自动出站修复并返回 200。
                client = build_abortable_http_client(timeout=10.0)
                try:
                    with self.assertLogs("aaa.model.transport", level="WARNING"):
                        resp = client.post(url, json=payload)
                finally:
                    client.close()

            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json()["choices"][0]["message"]["content"], "ok")
            self.assertEqual(len(received), 1)
            tool_calls = received[0]["messages"][1]["tool_calls"]
            self.assertEqual(tool_calls[0]["function"]["arguments"], valid_arg)
            self.assertEqual(
                json.loads(tool_calls[1]["function"]["arguments"]),
                {"_malformed_arguments": truncated_arg},
            )
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
