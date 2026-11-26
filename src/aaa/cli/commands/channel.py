"""`/provide` 渠道编辑器：选择平台或自定义，探查模型，写回 secret.yaml。"""

import copy
import re
from typing import Dict, List, Optional

import questionary

from ...config.loader import CONFIG_VERSION, SECRET_FILE, probe_models, save_config
from ...model.provider import API_CLASSES, DEFAULT_API, PRESETS, ProviderPreset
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
    print("\n渠道配置\n")

    provider_id = _choose_channel(providers)
    if provider_id is None:
        return None
    raw = providers.get(provider_id) or {}
    preset: Optional[ProviderPreset] = None
    if provider_id == NEW_CHANNEL:
        picked = _choose_preset()
        if picked is None:
            return None
        if isinstance(picked, ProviderPreset):
            preset = picked
        provider_id = _ask_channel_id(
            providers, default=preset.id if preset is not None else None
        )
        if not provider_id:
            return None
        raw = {}

    channel = _edit_channel(provider_id, raw, settings, preset=preset)
    if channel is None:
        return None
    providers[provider_id] = channel

    default = _default_choice(providers, base.get("default"))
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


def _choose_channel(providers: Dict[str, Dict]) -> Optional[str]:
    if not providers:
        return NEW_CHANNEL
    choices = [
        questionary.Choice(f"{pid}  ({raw.get('base_url')})", value=pid)
        for pid, raw in providers.items()
    ]
    choices.append(questionary.Choice(NEW_CHANNEL, value=NEW_CHANNEL))
    return _ask_menu(questionary.select("编辑哪个渠道", choices=choices, style=UI_STYLE))


def _choose_preset():
    """「平台」菜单：按「厂商直连 / 聚合平台 / 本地服务」分节展示，节名小节头。

    返回 ProviderPreset、CUSTOM_PLATFORM；取消返回 None。
    """
    choices = []
    current = None
    for preset in PRESETS:
        if preset.group != current:
            current = preset.group
            choices.append(questionary.Separator(f"  {current}"))
        choices.append(questionary.Choice(f"{preset.label}  {preset.base_url}", value=preset))
    choices.append(questionary.Separator(" "))
    choices.append(questionary.Choice("Custom（OpenAILike）", value=CUSTOM_PLATFORM))
    return _ask_menu(questionary.select("平台", choices=choices, style=UI_STYLE))


def _ask_channel_id(providers: Dict[str, Dict], default: Optional[str] = None) -> Optional[str]:
    value = _ask_menu(questionary.text(
        "渠道 id（用作 /model 的前缀）", default=default or "", style=UI_STYLE
    ))
    value = (value or "").strip().lower()
    if not CHANNEL_ID_PATTERN.fullmatch(value):
        print("渠道 id 只能包含小写字母、数字与连字符。")
        return None
    if value in providers:
        print(f"渠道已存在：{value}")
        return None
    return value


def _edit_channel(
    provider_id: str, raw: Dict, settings,
    preset: Optional[ProviderPreset] = None,
) -> Optional[Dict]:
    if preset is not None:
        api = preset.api
        if preset.local:  # 本地服务：默认端点预填，可改
            base_url = _ask_menu(
                questionary.text("Base URL", default=preset.base_url, style=UI_STYLE)
            )
            if not base_url:
                return None
        else:
            base_url = preset.base_url
    else:
        api = _ask_menu(questionary.select(
            "协议",
            choices=[
                questionary.Choice(API_LABELS.get(name, name), value=name)
                for name in API_CLASSES
            ],
            default=raw.get("api") or DEFAULT_API,
            style=UI_STYLE,
        ))
        if not api:
            return None

        default_url = raw.get("base_url") or (
            "https://api.deepseek.com" if api == DEFAULT_API else ""
        )
        base_url = _ask_menu(questionary.text("Base URL", default=default_url, style=UI_STYLE))
        if not base_url:
            return None

    old_key = raw.get("api_key") or ""
    if preset is not None and preset.local:
        api_key = _ask_menu(questionary.text(
            "API Key（本地服务无鉴权，默认占位即可；Unsloth 填其生成的 sk-unsloth-…）",
            default="local",
            style=UI_STYLE,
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
        manual = _ask_menu(questionary.text(
            "未探查到模型，请手动输入（逗号分隔）", style=UI_STYLE
        ))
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
        answer = _ask_menu(questionary.text(
            f"{model} 的上下文窗口（tokens）",
            default=default,
            style=UI_STYLE,
        ))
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


def _default_choice(providers: Dict[str, Dict], current) -> Optional[Dict]:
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
        picked = _ask_menu(questionary.select(
            "默认模型", choices=references, style=UI_STYLE
        ))
    if not picked:
        return None
    provider, model_id = picked.split("/", 1)
    return {"provider": provider, "model": model_id}
