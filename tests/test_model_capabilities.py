"""能力字典、读图分支与图片预算：只测会改变行为的分支。"""

import gzip
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from aaa.cli.commands import model as model_cmd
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
        self.assertIn("/model refresh", str(printed.call_args_list[0]))


class IntelligenceTests(unittest.TestCase):
    TABLE = {
        "deepseek-v4-1-flash": {"score": 30.0, "released": "2026-09-01",
                                "tps": 50.0, "latency": 100.0},
        "deepseek-v4-1-flash-1017": {"score": 32.4, "released": "2026-10-17",
                                     "tps": 59.0, "latency": 125.0},
    }

    def test_index_keeps_highest_effort_and_drops_missing_scores(self):
        records = [
            {"slug": "claude-sonnet-5-5", "release_date": "2026-09-28",
             "evaluations": {"artificial_analysis_intelligence_index": 41}},
            {"slug": "claude-sonnet-5-5", "release_date": "2026-09-28",
             "evaluations": {"artificial_analysis_intelligence_index": 55}},
            {"slug": "unscored", "evaluations": {"artificial_analysis_intelligence_index": None}},
        ]
        table = capabilities.intelligence_index(records)
        self.assertEqual(table["claude-sonnet-5-5"]["score"], 55.0)
        self.assertNotIn("unscored", table)

    def test_canonical_distinguishes_real_versions(self):
        slug = capabilities.match_intelligence(
            "deepseek-flash", "deepseek/deepseek-v4.1-flash-1017", self.TABLE)
        self.assertEqual(slug, "deepseek-v4-1-flash-1017")

    def test_loose_match_takes_latest_release(self):
        self.assertEqual(capabilities.match_intelligence("deepseek-flash", None, self.TABLE),
                         "deepseek-v4-1-flash-1017")

    def test_loose_match_drops_a_tie(self):
        table = {
            "deepseek-v4-1-flash": {"score": 30.0, "released": "2026-10-17"},
            "deepseek-v4-1-flash-1017": {"score": 32.4, "released": "2026-10-17"},
        }
        self.assertIsNone(capabilities.match_intelligence("deepseek-flash", None, table))

    def test_unknown_model_stays_unknown(self):
        self.assertIsNone(capabilities.match_intelligence("mystery-model", None, self.TABLE))

    def test_compact_records_score(self):
        payload = {"deepseek": {"models": {"deepseek-flash": {
            "canonical_model_id": "deepseek/deepseek-v4.1-flash-1017",
            "modalities": {"input": ["text"]},
            "limit": {"context": 1000, "output": 100},
            "cost": {"input": 1, "output": 2},
        }}}}
        directory = capabilities.compact(payload, intelligence=self.TABLE)
        raw = directory["providers"]["deepseek"]["deepseek-flash"]
        self.assertEqual((raw["i"], raw["t"], raw["l"]), (32.4, 59.0, 125.0))
        entry = capabilities.lookup("deepseek", "deepseek-flash", cache=directory)
        self.assertEqual((entry.intelligence, entry.throughput, entry.first_answer), (32.4, 59.0, 125.0))

    def test_refresh_carries_scores_over(self):
        previous = {"schema": 2, "intel": {"version": 5, "fetched": "2026-12-10"},
                    "providers": {"deepseek": {"deepseek-flash": {
                        "v": True, "i": 32.4, "t": 59.0, "l": 125.0}}}}
        fresh = {"schema": 2, "providers": {"deepseek": {"deepseek-flash": {"v": True}}}}
        capabilities.carry_index(previous, fresh)
        carried = fresh["providers"]["deepseek"]["deepseek-flash"]
        self.assertEqual((carried["i"], carried["t"], carried["l"]), (32.4, 59.0, 125.0))
        self.assertEqual(fresh["intel"]["version"], 5)

    def test_previous_schema_is_discarded(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "catalog.json.gz"
            with gzip.open(path, "wb") as handle:
                handle.write(json.dumps({"schema": 1, "providers": {}}).encode())
            self.assertIsNone(capabilities.load_cache(path))


class CrossProviderScoreTests(unittest.TestCase):
    def test_aggregate_channel_falls_back_to_unique_score(self):
        directory = {"schema": 2, "providers": {
            "deepseek": {"deepseek-flash": {"v": True, "i": 32.0}}}}
        cat = catalog(provider="tokenhub", directory=directory)
        self.assertEqual(cat.intelligence("tokenhub", "deepseek-flash"), 32.0)

    def test_aggregate_channel_falls_back_to_speed(self):
        directory = {"schema": 2, "providers": {
            "deepseek": {"deepseek-flash": {"i": 32.0, "t": 59.0, "l": 125.0}}}}
        cat = catalog(provider="tokenhub", directory=directory)
        self.assertEqual((cat.throughput("tokenhub", "deepseek-flash"),
                          cat.first_answer("tokenhub", "deepseek-flash")), (59.0, 125.0))

    def test_conflicting_scores_stay_unknown(self):
        directory = {"schema": 2, "providers": {
            "a": {"m": {"i": 30.0}}, "b": {"m": {"i": 32.0}}}}
        cat = catalog(provider="tokenhub", directory=directory)
        self.assertIsNone(cat.intelligence("tokenhub", "m"))


class IntelligenceDisplayTests(unittest.TestCase):
    def _state(self, directory):
        state = mock.Mock()
        state.provider = "deepseek"
        state.model_id = "deepseek-flash"
        state.catalog = catalog(directory=directory)
        return state

    def test_info_rows_show_rounded_score_and_source(self):
        directory = {
            "schema": 2,
            "intel": {"version": 5, "fetched": "2026-12-10"},
            "providers": {"deepseek": {"deepseek-flash": {
                "v": True, "c": 1000, "o": 100, "p": [1, 2, 0, 0],
                "i": 32.4, "t": 59.0, "l": 125.0}}},
        }
        rows = {name: (value, source) for name, value, source in models_cmd._rows(self._state(directory))}
        self.assertEqual(rows["智能指数"], ("32", "Artificial Analysis v5"))
        self.assertEqual(rows["输出速度"], ("59 tok/s", "Artificial Analysis"))
        self.assertEqual(rows["首答延迟"], ("125 s", "Artificial Analysis · 含思考"))

    def test_info_rows_report_unknown_without_score(self):
        directory = {"schema": 2, "providers": {"deepseek": {"deepseek-flash": {
            "v": True, "c": 1000, "o": 100, "p": [1, 2, 0, 0]}}}}
        rows = {name: value for name, value, _ in models_cmd._rows(self._state(directory))}
        self.assertEqual(rows["智能指数"], "未知")

    def test_score_suffix_lists_iq_and_throughput(self):
        state = mock.Mock()
        state.catalog.intelligence.side_effect = lambda provider, model: (
            32.4 if model == "deepseek-flash" else None)
        state.catalog.throughput.side_effect = lambda provider, model: (
            59.0 if model == "deepseek-flash" else None)
        self.assertEqual(model_cmd._score_suffix(state, "deepseek", "deepseek-flash"),
                         "IQ 32 · 59t/s")
        self.assertEqual(model_cmd._score_suffix(state, "deepseek", "mystery-model"), "")


if __name__ == "__main__":
    unittest.main()
