"""`/provide` 渠道编辑器：选择平台或自定义，探查模型，写回 secret.yaml。

列表单选统一走内置选择器（`cli.picker`，主题配色与输入筛选），文本输入用
内置单行输入；密码保持遮蔽输入不回显明文，模型多选保留勾选表单。
"""

import copy
import re
from typing import Dict, List, Optional

import questionary

from ...config.loader import CONFIG_VERSION, SECRET_FILE, probe_models, save_config
from ...model.provider import API_CLASSES, DEFAULT_API, PRESETS, ProviderPreset
from .. import picker
from ..ui import UI_STYLE
from .shared import _ask_menu

# 渠道 id：用作 `/model <id>/<model>` 的前缀，只允许小写字母、数字与连字符。
CHANNEL_ID_PATTERN = re.compile(r"[a-z0-9][a-z0-9-]*")
NEW_CHANNEL = "＋ 新增渠道"

API_LABELS = {
    "deepseek": "DeepSeek 原生（发 thinking 参数）",
    "openai-completions": "OpenAI 兼容（通用端点）",
    "moonshot": "Moonshot 原生（Kimi）",
    "dashscope": "DashScope 原生（Qwen）",
    "minimax": "MiniMax 原生",
    "openrouter": "OpenRouter 聚合",
    "siliconflow": "SiliconFlow 聚合",
    "glm": "GLM 原生（Z.AI，aaa 适配）",
}

CUSTOM_PLATFORM = "custom"  # 「平台」菜单的自定义哨兵；None 表示取消。


def configure(existing: Optional[Dict], settings) -> Optional[Dict]:
    """渠道编辑器：选择或新增一个渠道，改完写回 secret.yaml。

    返回新配置；用户中途取消时返回 None，不改动已有文件。
    """
    base = copy.deepcopy(existing) if existing else {}
    providers: Dict[str, Dict] = base.get("providers") or {}
    theme = str(settings.get("ui.theme"))
    print("\n渠道配置\n")

    provider_id = _choose_channel(providers, theme)
    if provider_id is None:
        return None
    raw = providers.get(provider_id) or {}
    preset: Optional[ProviderPreset] = None
    if provider_id == NEW_CHANNEL:
        picked = _choose_preset(theme)
        if picked is None:
            return None
        if isinstance(picked, ProviderPreset):
            preset = picked
        provider_id = _ask_channel_id(
            providers, default=preset.id if preset is not None else None, theme=theme,
        )
        if not provider_id:
            return None
        raw = {}

    channel = _edit_channel(provider_id, raw, settings, preset=preset, theme=theme)
    if channel is None:
        return None
    providers[provider_id] = channel

    default = _default_choice(providers, base.get("default"), theme)
    if default is None:
        return None

    config = {
        "version": CONFIG_VERSION,
        "default": default,
        "enabled_models": [item for item in (base.get("enabled_models") or []) if isinstance(item, str)],
        "providers": providers,
    }
    save_config(config)
    print(f"已保存 {SECRET_FILE}")
    return config


def _picked(value) -> bool:
    """picker 结果是否为取消（BACK/ABORT 或空）。"""
    return value is None or value in (picker.BACK, picker.ABORT)


def _choose_channel(providers: Dict[str, Dict], theme: str) -> Optional[str]:
    if not providers:
        return NEW_CHANNEL
    items = [
        picker.Item(pid, f"{pid}  ({raw.get('base_url')})")
        for pid, raw in providers.items()
    ]
    items.append(picker.Item(NEW_CHANNEL, NEW_CHANNEL))
    picked = picker.choose("编辑哪个渠道", items, theme=theme)
    return None if _picked(picked) else picked


def _choose_preset(theme: str):
    """「平台」菜单：按「厂商直连 / 聚合平台 / 本地服务」分组标题展示。

    返回 ProviderPreset、CUSTOM_PLATFORM；取消返回 None。
    """
    items: List[picker.Item] = []
    current = None
    for preset in PRESETS:
        if preset.group != current:
            current = preset.group
            items.append(picker.Item(None, current, header=True))
        items.append(picker.Item(preset, f"{preset.label}  {preset.base_url}"))
    items.append(picker.Item(CUSTOM_PLATFORM, "Custom（OpenAILike）"))
    picked = picker.choose(
        "平台", items, subtitle="Enter 选择 · 输入筛选 · Esc 取消", theme=theme,
    )
    return None if _picked(picked) else picked


def _ask_channel_id(providers: Dict[str, Dict], default: Optional[str] = None,
                    theme: str = "default") -> Optional[str]:
    value = picker.ask_text(
        "渠道 id（用作 /model 的前缀）", default=default or "", theme=theme,
        hint="Enter 确认 · Esc 取消",
    )
    if _picked(value):
        return None
    value = value.strip().lower()
    if not CHANNEL_ID_PATTERN.fullmatch(value):
        print("渠道 id 只能包含小写字母、数字与连字符。")
        return None
    if value in providers:
        print(f"渠道已存在：{value}")
        return None
    return value


def _edit_channel(
    provider_id: str, raw: Dict, settings,
    preset: Optional[ProviderPreset] = None, theme: str = "default",
) -> Optional[Dict]:
    if preset is not None:
        api = preset.api
        if preset.local:  # 本地服务：默认端点预填，可改
            base_url = picker.ask_text("Base URL", default=preset.base_url, theme=theme)
            if _picked(base_url):
                return None
        else:
            base_url = preset.base_url
    else:
        picked = picker.choose(
            "协议",
            [picker.Item(name, API_LABELS.get(name, name)) for name in API_CLASSES],
            default=raw.get("api") or DEFAULT_API, theme=theme,
        )
        if _picked(picked):
            return None
        api = picked

        default_url = raw.get("base_url") or (
            "https://api.deepseek.com" if api == DEFAULT_API else ""
        )
        base_url = picker.ask_text("Base URL", default=default_url, theme=theme)
        if _picked(base_url):
            return None
    if not base_url.strip():
        print("未提供 Base URL，配置未保存。")
        return None
    base_url = base_url.strip()


    old_key = raw.get("api_key") or ""
    if preset is not None and preset.local:
        api_key = _ask_menu(questionary.password(
            "API Key（留空使用 local；Unsloth 填其生成的密钥）", style=UI_STYLE,
        ))
        if api_key is None:
            return None
        api_key = api_key.strip() or "local"
    else:
        hint = "API Key（已保存，留空沿用）" if old_key else "API Key"
        api_key = _ask_menu(questionary.password(hint, style=UI_STYLE))
        if api_key is None:
            return None
        api_key = api_key.strip() or old_key
        if not api_key:
            print("未提供 API Key，配置未保存。")
            return None

    previous = {item["id"]: item for item in raw.get("models") or []}
    discovered: List[str] = []
    detected: Dict[str, int] = {}
    print("正在探查可用模型 ...")
    try:
        discovered, detected = probe_models(base_url, api_key)
    except Exception as exc:
        print(f"探查失败：{exc}")

    if discovered:
        chosen = _ask_menu(questionary.checkbox(
            "启用哪些模型（空格选择，回车确认）",
            choices=[
                questionary.Choice(model, value=model, checked=model in previous)
                for model in discovered
            ],
            style=UI_STYLE,
        ))
    else:
        manual = picker.ask_text("未探查到模型，请手动输入（逗号分隔）", theme=theme)
        if _picked(manual):
            return None
        chosen = [item.strip() for item in (manual or "").split(",") if item.strip()]
    if not chosen:
        print("未选择模型，配置未保存。")
        return None

    models: List[Dict] = []
    for model in chosen:
        old = previous.get(model) or {}
        default = str(
            old.get("context_window")
            or detected.get(model)
            or settings.get("model.default_context_window")
        )
        answer = picker.ask_text(
            f"{model} 的上下文窗口（tokens）", default=default, theme=theme,
        )
        if _picked(answer):
            return None
        entry = dict(old)
        entry["id"] = model
        entry["context_window"] = (
            int(answer) if answer and answer.isdigit() else int(default)
        )
        models.append(entry)

    return {
        "name": preset.label if preset is not None else raw.get("name") or provider_id,
        "api": api,
        "base_url": base_url.rstrip("/"),
        "api_key": api_key,
        "models": models,
    }


def _default_choice(providers: Dict[str, Dict], current, theme: str) -> Optional[Dict]:
    references = [
        f"{pid}/{item['id']}"
        for pid, raw in providers.items()
        for item in raw.get("models") or []
    ]
    if not references:
        return None
    keep = None
    if isinstance(current, dict):
        keep = f"{current.get('provider')}/{current.get('model')}"
    picked = keep if keep in references else None
    if picked is None:
        picked = picker.choose(
            "默认模型", [picker.Item(ref, ref) for ref in references], theme=theme,
        )
        if _picked(picked):
            return None
    if not picked:
        return None
    provider, model_id = picked.split("/", 1)
    return {"provider": provider, "model": model_id}
