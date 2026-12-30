"""渠道预置：预置表不变量、协议查表、向导预置路径跳过协议与地址两步。"""

import re
import unittest
from unittest import mock

from agno.models.base import Model
from agno.models.openai.like import OpenAILike

from aaa.cli.commands import channel as channel_mod
from aaa.model.provider import (
    API_CLASSES,
    GLM,
    GROUP_AGGREGATOR,
    GROUP_DIRECT,
    GROUP_LOCAL,
    PRESETS,
    Channel,
    ChannelModel,
    ProviderPreset,
    build_model,
    preset_for,
)

SETTINGS_VALUES = {
    "model.timeout": 30,
    "model.retries": 2,
    "model.retry_delay": 1,
    "model.default_context_window": 128_000,
}


class _Settings:
    def get(self, path):
        return SETTINGS_VALUES[path]


class PresetTableTest(unittest.TestCase):
    def test_fourteen_presets_with_unique_legal_ids(self):
        self.assertEqual(len(PRESETS), 14)
        ids = [preset.id for preset in PRESETS]
        self.assertEqual(len(set(ids)), 14)
        pattern = re.compile(r"[a-z0-9][a-z0-9-]*")
        for pid in ids:
            self.assertTrue(pattern.fullmatch(pid), pid)

    def test_every_preset_api_is_registered(self):
        for preset in PRESETS:
            self.assertIn(preset.api, API_CLASSES, preset.id)
        for api, load in API_CLASSES.items():
            with self.subTest(api=api):
                try:
                    cls = load()
                except RuntimeError:
                    continue  # 官方 SDK 未安装，行为由 test_missing_sdk 单独覆盖
                self.assertTrue(issubclass(cls, Model), api)

    def test_base_urls_are_wellformed(self):
        for preset in PRESETS:
            if preset.local:
                self.assertTrue(preset.base_url.startswith("http://localhost"), preset.id)
            else:
                self.assertTrue(preset.base_url.startswith("https://"), preset.id)
            self.assertFalse(preset.base_url.endswith("/"), preset.id)

    def test_local_server_presets(self):
        for pid, port in (("ollama", 11434), ("lmstudio", 1234), ("unsloth", 8888)):
            with self.subTest(preset=pid):
                preset = preset_for(pid)
                self.assertTrue(preset.local, pid)
                self.assertEqual(preset.api, "openai-completions", pid)
                self.assertEqual(preset.base_url, f"http://localhost:{port}/v1", pid)

    def test_labels_have_no_region_suffix(self):
        # owner 规则：展示名一律品牌/产品名；确需区分国内/国际时用 id 后缀，当前都不加。
        for preset in PRESETS:
            self.assertNotIn("(", preset.label, preset.id)

    def test_zhipu_coding_plan_naming(self):
        coding = preset_for("zhipu-coding-plan")
        self.assertIsNone(preset_for("glm-coding-plan"))  # 旧名不保留
        self.assertEqual(coding.label, "Zhipu Coding Plan")
        self.assertEqual(preset_for("glm").label, "Zhipu")

    def test_overseas_channels(self):
        self.assertEqual(preset_for("openai").base_url, "https://api.openai.com/v1")
        self.assertEqual(preset_for("anthropic").base_url, "https://api.anthropic.com")
        self.assertEqual(
            preset_for("gemini").base_url, "https://generativelanguage.googleapis.com"
        )

    def test_deepseek_preset(self):
        preset = preset_for("deepseek")
        self.assertEqual(preset.label, "DeepSeek")
        self.assertEqual(preset.api, "deepseek")
        self.assertEqual(preset.base_url, "https://api.deepseek.com")
        self.assertFalse(preset.local)

    def test_missing_sdk_yields_actionable_error(self):
        load = API_CLASSES["anthropic"]
        try:
            load()
        except RuntimeError as exc:
            self.assertIn("anthropic", str(exc))
            self.assertIn("安装", str(exc))
            return
        self.assertTrue(issubclass(load(), Model))  # SDK 已装时直接可用

    def test_preset_for_resolves_and_misses(self):
        self.assertEqual(preset_for("kimi").id, "kimi")
        self.assertEqual(preset_for("openai").id, "openai")
        self.assertIsNone(preset_for("nope"))

    def test_glm_preset_maps_to_aaa_adapter(self):
        self.assertIs(API_CLASSES["glm"](), GLM)
        self.assertTrue(issubclass(GLM, OpenAILike))

    def test_glm_api_and_coding_plan_are_separate_endpoints(self):
        payg = preset_for("glm")
        coding = preset_for("zhipu-coding-plan")
        self.assertEqual(payg.base_url, "https://open.bigmodel.cn/api/paas/v4")
        self.assertEqual(coding.base_url, "https://open.bigmodel.cn/api/coding/paas/v4")
        self.assertEqual(payg.api, coding.api)  # 同一协议类，只差端点与密钥池


class BuildModelTest(unittest.TestCase):
    def test_each_preset_builds_its_protocol_class(self):
        settings = _Settings()
        for preset in PRESETS:
            with self.subTest(preset=preset.id):
                channel = Channel(
                    id=preset.id, api=preset.api, base_url=preset.base_url,
                    api_key="k", models=(ChannelModel(id="m1", context_window=8192),),
                )
                try:
                    model = build_model(channel, channel.models[0], settings)
                except RuntimeError as exc:
                    self.assertIn("安装", str(exc))  # 缺官方 SDK 时的可操作提示
                    continue
                self.assertIs(type(model), API_CLASSES[preset.api](), preset.id)

    def test_glm_is_openai_like_without_extra_defaults(self):
        settings = _Settings()
        preset = preset_for("glm")
        channel = Channel(
            id=preset.id, api=preset.api, base_url=preset.base_url,
            api_key="k", models=(ChannelModel(id="glm-5.3", context_window=200_000),),
        )
        model = build_model(channel, channel.models[0], settings)
        self.assertIsInstance(model, GLM)
        self.assertIsInstance(model, OpenAILike)
        self.assertEqual(model.id, "glm-5.3")
        self.assertEqual(model.base_url, preset.base_url)


class WizardPresetTest(unittest.TestCase):
    """向导预置路径：跳过「协议」与「Base URL」两步，产出字段来自预置；列表选择走内置选择器。"""

    def _run_edit(self, preset):
        with mock.patch.object(channel_mod, "probe_models", return_value=([], {})), \
                mock.patch.object(channel_mod.picker, "choose", return_value="manual"), \
                mock.patch.object(channel_mod.picker, "ask_text", side_effect=[
                    "sk-test",           # API Key（遮蔽输入）
                    "moonshot-v1-8k",    # 探查失败，手动输入模型
                    "8192",              # 上下文窗口
                ]) as ask_mock:
            result = channel_mod._edit_channel("kimi", {}, _Settings(), preset=preset)
        return result, ask_mock

    def test_preset_skips_protocol_and_url_steps(self):
        preset = preset_for("kimi")
        result, ask_mock = self._run_edit(preset)
        self.assertEqual(result, {
            "name": "Kimi",
            "api": "moonshot",
            "base_url": preset.base_url,
            "api_key": "sk-test",
            "models": [{"id": "moonshot-v1-8k", "context_window": 8192}],
        })
        # 预置路径不再询问协议与地址；三问为 API Key（遮蔽）、手动模型与上下文窗口。
        self.assertEqual(len(ask_mock.call_args_list), 3)
        self.assertTrue(ask_mock.call_args_list[0].kwargs.get("secret"))

    def test_local_preset_prefills_url_and_key(self):
        preset = preset_for("ollama")
        with mock.patch.object(channel_mod, "probe_models", return_value=(["qwen3:8b"], {"qwen3:8b": 40960})), \
                mock.patch.object(channel_mod.picker, "choose_many", return_value=["qwen3:8b"]) as many_mock, \
                mock.patch.object(channel_mod.picker, "ask_text", side_effect=[
                    "http://localhost:11434/v1",  # Base URL 默认预填
                    "",                           # 密码留空采用 local
                    "40960",                      # 上下文窗口
                ]) as ask_mock:
            result = channel_mod._edit_channel("ollama", {}, _Settings(), preset=preset)
        self.assertEqual(result, {
            "name": "Ollama",
            "api": "openai-completions",
            "base_url": "http://localhost:11434/v1",
            "api_key": "local",
            "models": [{"id": "qwen3:8b", "context_window": 40960}],
        })
        many_mock.assert_called_once()
        defaults = [call.kwargs.get("default") for call in ask_mock.call_args_list]
        self.assertEqual(defaults, [preset.base_url, None, "40960"])
        self.assertTrue(ask_mock.call_args_list[1].kwargs.get("secret"))

    def test_empty_url_does_not_probe_or_save(self):
        for preset in (None, preset_for("ollama")):
            with self.subTest(preset=preset), \
                    mock.patch.object(channel_mod.picker, "choose", return_value="deepseek"), \
                    mock.patch.object(channel_mod.picker, "ask_text", return_value="  "), \
                    mock.patch.object(channel_mod, "probe_models") as probe:
                self.assertIsNone(channel_mod._edit_channel("test", {}, _Settings(), preset=preset))
                probe.assert_not_called()

    def test_custom_path_still_asks_protocol_and_url(self):
        with mock.patch.object(channel_mod, "probe_models", return_value=([], {})), \
                mock.patch.object(channel_mod.picker, "choose", side_effect=["deepseek", "manual"]) as choose_mock, \
                mock.patch.object(channel_mod.picker, "ask_text", side_effect=[
                    "https://api.deepseek.com",  # Base URL
                    "sk-x",                      # API Key
                    "manual-model",              # 手动模型
                    "4096",                      # 上下文窗口
                ]):
            result = channel_mod._edit_channel("dsofficial", {}, _Settings())
        self.assertEqual([call.args[0] for call in choose_mock.call_args_list],
                         ["协议", "未找到可选模型"])
        self.assertEqual(result["name"], "dsofficial")
        self.assertEqual(result["api"], "deepseek")
        self.assertEqual(result["base_url"], "https://api.deepseek.com")

    def test_choose_preset_groups_menu_by_category(self):
        picked = mock.Mock(name="picked")
        with mock.patch.object(channel_mod.picker, "choose", return_value=picked) as choose_mock:
            result = channel_mod._choose_preset("default")
        self.assertIs(result, picked)
        items = choose_mock.call_args.args[1]
        headers = [item for item in items if item.header]
        presets = [item.value for item in items if isinstance(item.value, ProviderPreset)]
        self.assertEqual(len(headers), 3)  # 厂商直连 / 聚合平台 / 本地服务
        for name, header in zip((GROUP_DIRECT, GROUP_AGGREGATOR, GROUP_LOCAL), headers):
            self.assertIn(name, header.label)
        self.assertEqual([preset.id for preset in presets][:2], ["openai", "anthropic"])
        self.assertEqual(presets[-1].id, "unsloth")
        self.assertEqual(len(presets), len(PRESETS))
        selectable = [item for item in items if not item.header]
        self.assertEqual(selectable[-1].value, channel_mod.CUSTOM_PLATFORM)
        self.assertEqual(selectable[-1].label, "自定义平台（OpenAI 兼容）")

    def test_ask_channel_id_prefills_default(self):
        with mock.patch.object(channel_mod.picker, "ask_text", return_value="kimi") as ask_mock:
            value = channel_mod._ask_channel_id({}, default="kimi")
        self.assertEqual(value, "kimi")
        self.assertEqual(ask_mock.call_args.kwargs["default"], "kimi")


if __name__ == "__main__":
    unittest.main()
