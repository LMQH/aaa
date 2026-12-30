import io
import os
import stat
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

import httpx
from prompt_toolkit.application import create_app_session
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import DummyOutput

from aaa.cli import picker
from aaa.cli.commands import channel
from aaa.config import loader
from aaa.config.settings import Settings
from aaa.model.catalog import from_config
from aaa.model.provider import preset_for


class NativeProbeTest(unittest.TestCase):
    def probe(self, api, pages):
        requests = []

        def respond(request):
            requests.append(request)
            return httpx.Response(200, json=pages[len(requests) - 1])

        client = httpx.Client
        with mock.patch.object(
            loader.httpx, "Client", side_effect=lambda **kw: client(transport=httpx.MockTransport(respond), **kw),
        ):
            result = loader.probe_models(preset_for(api).base_url, "dummy-key", api=api)
        return result, requests

    def test_anthropic_native_headers_pagination_and_windows(self):
        result, requests = self.probe("anthropic", [
            {"data": [{"id": "a", "max_input_tokens": 200_000}], "has_more": True, "last_id": "a"},
            {"data": [{"id": "b", "max_input_tokens": True}], "has_more": False},
        ])
        self.assertEqual(result, (["a", "b"], {"a": 200_000}))
        self.assertEqual(requests[0].url.path, "/v1/models")
        self.assertEqual(requests[0].headers["x-api-key"], "dummy-key")
        self.assertEqual(requests[0].headers["anthropic-version"], "2023-06-01")
        self.assertEqual(requests[1].url.params["after_id"], "a")
        self.assertNotIn("authorization", requests[0].headers)

    def test_gemini_native_headers_and_generation_filter(self):
        result, requests = self.probe("gemini", [
            {"models": [{"name": "models/embed", "supportedGenerationMethods": ["embedContent"]}],
             "nextPageToken": "next"},
            {"models": [{"name": "models/gemini", "supportedGenerationMethods": ["generateContent"],
                         "inputTokenLimit": 32_768}]},
        ])
        self.assertEqual(result, (["gemini"], {"gemini": 32_768}))
        self.assertEqual(requests[0].url.path, "/v1beta/models")
        self.assertEqual(requests[0].headers["x-goog-api-key"], "dummy-key")
        self.assertEqual(dict(requests[1].url.params), {"pageToken": "next"})

    def test_auth_error_does_not_return_response_or_key(self):
        transport = httpx.MockTransport(lambda request: httpx.Response(401, text="dummy-key"))
        client = httpx.Client(transport=transport)
        with mock.patch.object(loader.httpx, "Client", return_value=client):
            with self.assertRaisesRegex(loader.ModelProbeError, "未接受密钥") as raised:
                loader.probe_models("https://test.invalid", "dummy-key")
        self.assertNotIn("dummy-key", str(raised.exception))


class FirstSetupTest(unittest.TestCase):
    def test_cloud_preset_three_steps_and_unknown_window_omitted(self):
        preset = preset_for("deepseek")
        with mock.patch.dict(os.environ, {}, clear=True), (
            mock.patch.object(channel.picker, "choose", return_value=preset)
        ) as platform, mock.patch.object(channel.picker, "ask_text", return_value="dummy-key") as key, (
            mock.patch.object(channel.picker, "choose_many", return_value=["deepseek-chat", "unknown"])
        ) as models, mock.patch.object(
            channel, "probe_models", return_value=(["deepseek-chat", "unknown"], {"deepseek-chat": 32_768}),
        ) as probe, mock.patch.object(channel, "save_config") as save:
            config = channel.configure(None, Settings(), persist=False)
        platform.assert_called_once()
        key.assert_called_once()
        self.assertTrue(key.call_args.kwargs["secret"])
        models.assert_called_once()
        probe.assert_called_once_with(preset.base_url, "dummy-key", api=preset.api)
        save.assert_not_called()
        self.assertEqual(config["default"], {"provider": "deepseek", "model": "deepseek-chat"})
        self.assertEqual(config["providers"]["deepseek"]["models"], [
            {"id": "deepseek-chat", "context_window": 32_768}, {"id": "unknown"},
        ])

    def test_environment_offers_multiple_candidates_and_persists_privately(self):
        with tempfile.TemporaryDirectory() as directory:
            secret = Path(directory) / "secret.yaml"
            output = io.StringIO()

            def select(title, items, **kwargs):
                candidates = [item for item in items if isinstance(item.value, tuple)]
                self.assertEqual([item.value[1] for item in candidates], ["OPENAI_API_KEY", "GOOGLE_API_KEY"])
                self.assertNotIn("dummy-google", repr(items))
                return candidates[1].value

            with mock.patch.dict(os.environ, {
                "OPENAI_API_KEY": "dummy-openai", "GOOGLE_API_KEY": "dummy-google",
                "GEMINI_API_KEY": " ",
            }, clear=True), mock.patch.object(
                channel.picker, "choose", side_effect=select,
            ), mock.patch.object(channel.picker, "ask_text") as text, mock.patch.object(
                channel.picker, "choose_many", return_value=["gemini"],
            ), mock.patch.object(
                channel, "probe_models", return_value=(["gemini"], {}),
            ) as probe, mock.patch.object(loader, "SECRET_FILE", secret), mock.patch.object(
                loader, "HOME_DIR", secret.parent,
            ), mock.patch.object(channel, "SECRET_FILE", secret), redirect_stdout(output):
                config = channel.configure(None, Settings())
                self.assertEqual(loader.load_config(Settings()), config)
            text.assert_not_called()
            probe.assert_called_once_with(preset_for("gemini").base_url, "dummy-google", api="gemini")
            self.assertNotIn("dummy-google", output.getvalue())
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(secret.stat().st_mode), 0o600)

    def test_retry_preserves_key_and_cancel_does_not_save(self):
        preset = preset_for("anthropic")
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
            channel.picker, "choose", side_effect=[preset, "retry"],
        ), mock.patch.object(channel.picker, "ask_text", return_value="dummy-key") as key, (
            mock.patch.object(channel.picker, "choose_many", return_value=picker.ABORT)
        ), mock.patch.object(
            channel, "probe_models", side_effect=[
                loader.ModelProbeError("连接平台超时"), (["a"], {}),
            ],
        ) as probe, mock.patch.object(channel, "save_config") as save:
            self.assertIsNone(channel.configure(None, Settings()))
        key.assert_called_once()
        request = mock.call(preset.base_url, "dummy-key", api="anthropic")
        self.assertEqual(probe.call_args_list, [request, request])
        save.assert_not_called()

    def test_probe_failure_allows_correcting_key_without_restarting(self):
        preset = preset_for("deepseek")
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
            channel.picker, "choose", side_effect=[preset, "back"],
        ), mock.patch.object(
            channel.picker, "ask_text", side_effect=["first-fixture-key", "second-fixture-key"],
        ), mock.patch.object(
            channel.picker, "choose_many", return_value=["model"],
        ), mock.patch.object(
            channel, "probe_models", side_effect=[loader.ModelProbeError("平台未接受密钥"), (["model"], {})],
        ) as probe:
            accepted = channel.configure(None, Settings(), persist=False)
        self.assertEqual([call.args[1] for call in probe.call_args_list], ["first-fixture-key", "second-fixture-key"])
        self.assertEqual(accepted["providers"]["deepseek"]["api_key"], "second-fixture-key")

    def test_enter_without_checks_selects_highlighted_item(self):
        with create_pipe_input() as source, create_app_session(input=source, output=DummyOutput()):
            source.send_bytes(b"\x1b[B\r")
            selected = picker.choose_many(
                "模型", [picker.Item("a", "A"), picker.Item("b", "B")],
                select_current_if_empty=True,
            )
        self.assertEqual(selected, ["b"])

    def test_legacy_and_current_missing_window_use_catalog_and_explicit_override_survives(self):
        base = {"base_url": "https://api.anthropic.com", "api_key": "dummy-key", "api": "anthropic"}
        model = "claude-haiku-4-5-20251001"
        for raw in (
            {"providers": [{**base, "models": [model]}]},
            {"providers": {"anthropic": {**base, "models": [{"id": model}]}}},
        ):
            with self.subTest(raw=raw):
                config = loader.normalize_config(raw, Settings())
                self.assertEqual(config["providers"]["anthropic"]["models"], [{"id": model}])
                self.assertEqual(from_config(config, Settings()).window("anthropic", model), 200_000)
        raw = {"providers": {"anthropic": {**base, "models": [{"id": model, "context_window": 1_000_000}]}}}
        config = loader.normalize_config(raw, Settings())
        self.assertEqual(from_config(config, Settings()).window("anthropic", model), 1_000_000)
