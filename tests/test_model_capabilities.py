"""能力字典、读图分支与图片预算：只测会改变行为的分支。"""

import gzip
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from aaa.cli.commands import models as models_cmd
from aaa.config.settings import Settings
from aaa.model import capabilities
from aaa.model.catalog import from_config, max_images_of, vision_of, window_of


def catalog(models=None, directory=None, provider="deepseek"):
    config = {
        "providers": {
            provider: {
                "name": provider,
                "api": "deepseek",
                "base_url": "https://example.invalid",
                "api_key": "k",
                "models": models or [{"id": "deepseek-flash"}],
            }
        }
    }
    return from_config(config, Settings(), directory)


class SnapshotTests(unittest.TestCase):
    def test_snapshot_covers_known_models(self):
        directory = capabilities.snapshot()
        self.assertGreater(len(directory["providers"]), 100)
        entry = capabilities.lookup("deepseek", "deepseek-flash")
        self.assertIsNotNone(entry)
        self.assertTrue(entry.vision)
        self.assertGreater(entry.context, 0)
        self.assertIsNotNone(entry.price)

    def test_unknown_names_are_unknown(self):
        self.assertIsNone(capabilities.lookup("no-such-provider", "any"))
        # 目录里没有 ollama：不许按最像的猜。
        self.assertIsNone(capabilities.lookup("ollama", "llama3"))

    def test_channel_alias_reaches_catalog_provider(self):
        models = capabilities.snapshot()["providers"]["zhipuai-coding-plan"]
        model_id = next(iter(models))
        self.assertIsNotNone(capabilities.lookup("zhipu-coding-plan", model_id))

    def test_useless_attachment_flag_does_not_mean_vision(self):
        payload = {"p": {"models": {"m1": {
            "attachment": True,
            "modalities": {"input": ["text"]},
            "limit": {"context": 100, "output": 10},
            "cost": {"input": 1, "output": 2},
        }}}}
        directory = capabilities.compact(payload)
        self.assertFalse(directory["providers"]["p"]["m1"]["v"])

    def test_refreshed_cache_wins_over_snapshot(self):
        cache = {"schema": 1, "providers": {"deepseek": {"deepseek-flash": {"v": False, "c": 1, "o": 2, "p": None}}}}
        entry = capabilities.lookup("deepseek", "deepseek-flash", cache=cache)
        self.assertFalse(entry.vision)
        self.assertEqual(entry.context, 1)

    def test_corrupt_cache_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "catalog.json.gz"
            path.write_bytes(b"not gzip")
            self.assertIsNone(capabilities.load_cache(path))

    def test_diff_reports_vision_and_window_changes(self):
        old = {"schema": 1, "providers": {"p": {"m": {"v": True, "c": 10}}}}
        new = {"schema": 1, "providers": {"p": {"m": {"v": False, "c": 10},
                                                "n": {"v": True, "c": 20}}}}
        vision_changed, window_changed, samples = capabilities.diff(old, new)
        self.assertEqual((vision_changed, window_changed), (1, 0))
        self.assertIn("p/m", samples[0])


class CatalogResolutionTests(unittest.TestCase):
    def test_vision_comes_from_dictionary_when_not_declared(self):
        self.assertTrue(catalog().vision("deepseek", "deepseek-flash"))

    def test_declared_vision_wins(self):
        self.assertFalse(catalog([{"id": "deepseek-flash", "vision": False}]).vision("deepseek", "deepseek-flash"))

    def test_unknown_vision_stays_unknown(self):
        self.assertIsNone(catalog([{"id": "mystery-model"}]).vision("deepseek", "mystery-model"))

    def test_window_prefers_declaration_then_dictionary_then_default(self):
        declared = catalog([{"id": "deepseek-flash", "context_window": 4242}])
        self.assertEqual(declared.window("deepseek", "deepseek-flash"), 4242)
        from_dict = catalog().window("deepseek", "deepseek-flash")
        self.assertEqual(from_dict, capabilities.lookup("deepseek", "deepseek-flash").context)
        fallback = catalog([{"id": "mystery-model"}]).window("deepseek", "mystery-model")
        self.assertEqual(fallback, int(Settings().get("model.default_context_window")))

    def test_cost_comes_from_dictionary_when_not_declared(self):
        price = catalog().cost("deepseek", "deepseek-flash")
        self.assertIsNotNone(price)
        self.assertGreater(price.input, 0)
        declared = catalog([{"id": "deepseek-flash",
                             "cost": {"input": 1, "output": 2}}]).cost("deepseek", "deepseek-flash")
        self.assertEqual(declared.input, 1.0)

    def test_max_tokens_falls_back_to_dictionary_output(self):
        self.assertEqual(catalog().max_tokens("deepseek", "deepseek-flash"),
                         capabilities.lookup("deepseek", "deepseek-flash").output)

    def test_max_images_prefers_model_then_settings(self):
        self.assertEqual(catalog([{"id": "deepseek-flash", "max_images": 2}])
                         .max_images("deepseek", "deepseek-flash"), 2)
        self.assertEqual(catalog().max_images("deepseek", "deepseek-flash"), 5)
        settings = Settings()
        settings.set("images.max_per_request", 9)
        self.assertEqual(from_config(
            {"providers": {"deepseek": {"name": "d", "api": "deepseek",
                                        "base_url": "https://example.invalid", "api_key": "k",
                                        "models": [{"id": "deepseek-flash"}]}}},
            settings).max_images("deepseek", "deepseek-flash"), 9)

    def test_helpers_tolerate_catalogs_without_capability_support(self):
        class Bare:
            def require(self, provider, model_id):
                return None, mock.Mock(context_window=1234)

        bare = Bare()
        self.assertIsNone(vision_of(bare, "p", "m"))
        self.assertEqual(window_of(bare, "p", "m", bare.require("p", "m")[1]), 1234)
        self.assertEqual(max_images_of(bare, "p", "m", Settings()), 5)


class ModelsCommandTests(unittest.TestCase):
    def _state(self):
        state = mock.Mock()
        state.provider = "deepseek"
        state.model_id = "deepseek-flash"
        state.catalog = catalog()
        state.reload_catalog = mock.Mock()
        return state

    def test_refresh_writes_cache_and_reloads(self):
        state = self._state()
        payload = {"p": {"models": {"m": {"modalities": {"input": ["text", "image"]},
                                         "limit": {"context": 1000, "output": 100},
                                         "cost": {"input": 1, "output": 2}}}}}
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "catalog.json.gz"
            with mock.patch.object(models_cmd, "MODEL_CATALOG_CACHE", cache), \
                 mock.patch.object(capabilities, "fetch", return_value=payload), \
                 mock.patch("builtins.print"):
                models_cmd._models_command(state, "refresh")
            self.assertTrue(cache.exists())
            stored = json.loads(gzip.decompress(cache.read_bytes()))
            self.assertEqual(stored["providers"]["p"]["m"]["v"], True)
        state.reload_catalog.assert_called_once()

    def test_refresh_failure_keeps_previous_dictionary(self):
        state = self._state()
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp) / "catalog.json.gz"
            with mock.patch.object(models_cmd, "MODEL_CATALOG_CACHE", cache), \
                 mock.patch.object(capabilities, "fetch", side_effect=OSError("offline")), \
                 mock.patch("builtins.print") as printed:
                models_cmd._models_command(state, "refresh")
            self.assertFalse(cache.exists())
        state.reload_catalog.assert_not_called()
        self.assertTrue(any("刷新失败" in str(call) for call in printed.call_args_list))

    def test_unknown_argument_prints_usage(self):
        with mock.patch("builtins.print") as printed:
            models_cmd._models_command(self._state(), "whatever")
        self.assertIn("/models refresh", str(printed.call_args_list[0]))


if __name__ == "__main__":
    unittest.main()
