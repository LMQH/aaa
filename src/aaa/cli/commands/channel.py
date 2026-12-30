"""`/provide` 渠道编辑器：选择平台或自定义，探查模型，写回 secret.yaml。

全部列表单选、模型多选、文本与遮蔽密钥输入均统一走内置选择器（`cli.picker`）。
"""

import copy
import os
import re
from typing import Dict, List, Optional

from ...config.loader import (
    CONFIG_VERSION,
    SECRET_FILE,
    ModelProbeError,
    is_local_base_url,
    probe_models,
    save_config,
)
from ...model.provider import (
    API_CLASSES,
    DEFAULT_API,
    MODEL_KIND_EMBEDDING,
    MODEL_KIND_LLM,
    PRESETS,
    ProviderPreset,
)
from .. import picker

# 渠道 id：用作 `/model <id>/<model>` 的前缀，只允许小写字母、数字与连字符。
CHANNEL_ID_PATTERN = re.compile(r"[a-z0-9][a-z0-9-]*")
NEW_CHANNEL = "＋ 新增渠道"

API_LABELS = {
    "deepseek": "DeepSeek 原生",
    "openai-completions": "OpenAI 兼容（通用端点）",
    "moonshot": "Moonshot 原生（Kimi）",
    "dashscope": "DashScope 原生（Qwen）",
    "minimax": "MiniMax 原生",
    "openrouter": "OpenRouter 聚合",
    "siliconflow": "SiliconFlow 聚合",
    "glm": "GLM 原生（Z.AI，aaa 适配）",
}

ENV_KEYS = {
    "openai": ("OPENAI_API_KEY",),
    "anthropic": ("ANTHROPIC_API_KEY",),
    "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
    "deepseek": ("DEEPSEEK_API_KEY",),
}

CUSTOM_PLATFORM = "custom"  # 「平台」菜单的自定义哨兵；None 表示取消。


_EMBED_NAME_HINTS = ("embed", "bge-", "bge_", "m3e", "text-embedding")


def _looks_like_embedding(model_id: str) -> bool:
    lowered = (model_id or "").lower()
    return any(token in lowered for token in _EMBED_NAME_HINTS)


def configure(existing: Optional[Dict], settings, *, persist: bool = True) -> Optional[Dict]:
    """渠道编辑器：选择、编辑或删除一个渠道。

    启动与 /provide 均可暂存本次选择，试装配通过后由调用方保存。
    """
    base = copy.deepcopy(existing) if existing else {}
    providers: Dict[str, Dict] = base.get("providers") or {}
    first_setup = existing is None
    simple = False
    theme = str(settings.get("ui.theme"))
    print("\n渠道配置\n")

    provider_id = _choose_channel(providers, theme)
    if provider_id is None:
        return None
    raw = providers.get(provider_id) or {}
    preset: Optional[ProviderPreset] = None
    if provider_id == NEW_CHANNEL:
        picked = _choose_preset(theme, first_setup=True) if first_setup else _choose_preset(theme)
        if picked is None:
            return None
        env_name = None
        if isinstance(picked, tuple):
            preset, env_name = picked
        elif isinstance(picked, ProviderPreset):
            preset = picked
        simple = first_setup and preset is not None and not preset.local
        provider_id = preset.id if simple else _ask_channel_id(
            providers, default=preset.id if preset is not None else None, theme=theme,
        )
        if not provider_id:
            return None
        raw = {}
        channel = _edit_channel(
            provider_id, raw, settings, preset=preset, theme=theme,
            simple=simple, env_name=env_name,
        )
        if channel is None:
            return None
        providers[provider_id] = channel
    else:
        action = _choose_existing_action(provider_id, len(providers) > 1, theme)
        if action is None:
            return None
        if action == "delete":
            providers.pop(provider_id, None)
        elif action == "kinds":
            updated_models = _edit_model_kinds(raw.get("models") or [], theme)
            if updated_models is None:
                return None
            raw["models"] = updated_models
            providers[provider_id] = raw
        else:
            channel = _edit_channel(provider_id, raw, settings, preset=None, theme=theme)
            if channel is None:
                return None
            providers[provider_id] = channel

    default = _default_choice(providers, base.get("default"), theme, first=simple)
    if default is None:
        print("没有可用的 LLM 模型，配置未保存。")
        return None

    config = {
        "version": CONFIG_VERSION,
        "default": default,
        "enabled_models": [item for item in (base.get("enabled_models") or []) if isinstance(item, str)],
        "providers": providers,
    }
    if persist:
        save_config(config)
        print(f"已保存 {SECRET_FILE}")
    return config


def _choose_existing_action(provider_id: str, can_delete: bool, theme: str) -> Optional[str]:
    items = [
        picker.Item("edit", "编辑渠道连接与模型列表"),
        picker.Item("kinds", "设置模型种类与维度（LLM / embedding）"),
    ]
    if can_delete:
        items.append(picker.Item("delete", f"删除渠道 {provider_id}"))
    picked = picker.choose(f"操作渠道 {provider_id}", items, theme=theme)
    return None if _picked(picked) else str(picked)


def _edit_model_kinds(models: List[Dict], theme: str) -> Optional[List[Dict]]:
    updated = [dict(item) for item in models]
    while True:
        items = []
        for idx, item in enumerate(updated):
            kind = item.get("kind") or MODEL_KIND_LLM
            dim = f" dim={item['dimensions']}" if kind == MODEL_KIND_EMBEDDING and item.get("dimensions") else ""
            items.append(picker.Item(idx, f"{item['id']}  [{kind}{dim}]"))
        items.append(picker.Item("done", "完成并保存"))
        picked = picker.choose("设置模型种类与维度", items, subtitle="Enter 修改 · Esc 取消", theme=theme)
        if _picked(picked):
            return None
        if picked == "done":
            return updated
        idx = int(picked)
        entry = updated[idx]
        cur_kind = entry.get("kind") or MODEL_KIND_LLM
        new_kind = picker.choose(
            f"{entry['id']} 的模型种类",
            [
                picker.Item(MODEL_KIND_LLM, "LLM（对话模型）"),
                picker.Item(MODEL_KIND_EMBEDDING, "embedding（向量嵌入模型）"),
            ],
            default=cur_kind,
            theme=theme,
        )
        if _picked(new_kind):
            continue
        if new_kind == MODEL_KIND_EMBEDDING:
            dim_raw = picker.ask_text(
                f"{entry['id']} 的嵌入维度（正整数，如 512 / 1024 / 1536）",
                default=str(entry.get("dimensions") or ""),
                theme=theme,
            )
            if _picked(dim_raw):
                continue
            dim_text = (dim_raw or "").strip()
            if dim_text:
                if not dim_text.isdigit() or int(dim_text) <= 0:
                    print("维度必须是正整数。")
                    continue
                entry["dimensions"] = int(dim_text)
            else:
                entry.pop("dimensions", None)
            entry["kind"] = MODEL_KIND_EMBEDDING
        else:
            entry.pop("kind", None)
            entry.pop("dimensions", None)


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


def _choose_preset(theme: str, *, first_setup: bool = False):
    """「平台」菜单：按「厂商直连 / 聚合平台 / 本地服务」分组标题展示。

    返回 ProviderPreset、CUSTOM_PLATFORM；取消返回 None。
    """
    items: List[picker.Item] = []
    if first_setup:
        for preset in PRESETS:
            for name in ENV_KEYS.get(preset.id, ()):
                if os.environ.get(name, "").strip():
                    items.append(picker.Item((preset, name), f"使用已检测到的密钥 · {preset.label}（{name}）"))
        if items:
            items.append(picker.Item(None, "手动配置其他平台", header=True))
    current = None
    for preset in PRESETS:
        if preset.group != current:
            current = preset.group
            items.append(picker.Item(None, current, header=True))
        items.append(picker.Item(preset, preset.label if first_setup else f"{preset.label}  {preset.base_url}"))
    items.append(picker.Item(CUSTOM_PLATFORM, "自定义平台（OpenAI 兼容）"))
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
    *, simple: bool = False, env_name: Optional[str] = None,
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
    hint = "平台密钥（已保存，留空沿用）" if old_key else "平台密钥"
    if preset is not None and preset.local:
        hint = "平台密钥（留空使用 local；Unsloth 填其生成的密钥）"
        old_key = "local"
    api_key = os.environ.get(env_name, "").strip() if env_name else ""

    previous = {item["id"]: item for item in raw.get("models") or []}
    while True:
        if not api_key:
            key = picker.ask_text(hint, theme=theme, secret=True, hint="Enter 确认 · Esc 取消")
            if _picked(key):
                return None
            api_key = key.strip() or old_key
            if not api_key:
                print("请填写平台密钥。")
                continue
        print("正在查找可用模型…")
        try:
            discovered, detected = probe_models(base_url, api_key, api=api)
        except ModelProbeError as exc:
            print(exc)
            discovered, detected = [], {}
        if simple:
            discovered = [model for model in discovered if not _looks_like_embedding(model)]
        if discovered:
            chosen = picker.choose_many(
                "选择模型",
                [picker.Item(model, model) for model in discovered],
                checked=[model for model in discovered if model in previous],
                subtitle="空格勾选多项 · 直接回车选当前项",
                theme=theme, select_current_if_empty=True,
            )
            if chosen in (picker.BACK, picker.ABORT):
                return None
            break

        recovery = picker.choose(
            "未找到可选模型",
            [
                picker.Item("retry", "用当前密钥重试"),
                picker.Item("manual", "手动填写模型名称"),
                picker.Item("back", "返回填写密钥"),
            ],
            theme=theme,
        )
        if recovery == "retry":
            continue
        if recovery in ("back", picker.BACK):
            api_key = ""
            continue
        if recovery != "manual":
            return None
        manual = picker.ask_text("输入模型名称（多个用逗号分隔）", theme=theme)
        if _picked(manual):
            return None
        chosen = list(dict.fromkeys(item.strip() for item in manual.split(",") if item.strip()))
        break
    if not chosen:
        print("未选择模型，配置未保存。")
        return None

    models: List[Dict] = []
    for model in chosen:
        old = previous.get(model) or {}
        entry = dict(old)
        entry["id"] = model
        is_embed = not simple and (
            old.get("kind") == MODEL_KIND_EMBEDDING or _looks_like_embedding(model)
        )
        if is_embed:
            picked_kind = picker.choose(
                f"{model} 的模型种类",
                [
                    picker.Item(MODEL_KIND_EMBEDDING, "embedding（向量嵌入模型）"),
                    picker.Item(MODEL_KIND_LLM, "LLM（对话模型）"),
                ],
                default=MODEL_KIND_EMBEDDING,
                theme=theme,
            )
            if _picked(picked_kind):
                return None
            if picked_kind == MODEL_KIND_EMBEDDING:
                dim_raw = picker.ask_text(
                    f"{model} 的嵌入维度（正整数，如 512 / 1024 / 1536）",
                    default=str(old.get("dimensions") or ""),
                    theme=theme,
                )
                if _picked(dim_raw):
                    return None
                entry["kind"] = MODEL_KIND_EMBEDDING
                entry["context_window"] = 0
                dim_text = (dim_raw or "").strip()
                if dim_text.isdigit() and int(dim_text) > 0:
                    entry["dimensions"] = int(dim_text)
                else:
                    entry.pop("dimensions", None)
                models.append(entry)
                continue
        entry.pop("kind", None)
        entry.pop("dimensions", None)
        known_window = old.get("context_window") or detected.get(model)
        if simple:
            if known_window:
                entry["context_window"] = known_window
        else:
            default = str(known_window or "")
            title = f"{model} 的上下文窗口（留空自动选择）"
            if is_local_base_url(base_url) and not known_window:
                title = f"{model} 的上下文窗口（可填本机实际加载窗口，如 32768）"
            answer = picker.ask_text(title, default=default, theme=theme)
            if _picked(answer):
                return None
            answer = answer.strip()
            if answer:
                if not answer.isdecimal() or int(answer) <= 0:
                    print("上下文窗口须为正整数，配置未保存。")
                    return None
                entry["context_window"] = int(answer)
            else:
                entry.pop("context_window", None)
        models.append(entry)

    return {
        "name": preset.label if preset is not None else raw.get("name") or provider_id,
        "api": api,
        "base_url": base_url.rstrip("/"),
        "api_key": api_key,
        "models": models,
    }


def _default_choice(providers: Dict[str, Dict], current, theme: str, *, first: bool = False) -> Optional[Dict]:
    references = [
        f"{pid}/{item['id']}"
        for pid, raw in providers.items()
        for item in raw.get("models") or []
        if (item.get("kind") or MODEL_KIND_LLM) == MODEL_KIND_LLM
    ]
    if not references:
        return None
    keep = None
    if isinstance(current, dict):
        keep = f"{current.get('provider')}/{current.get('model')}"
    picked = keep if keep in references else None
    if picked is None and (first or len(references) == 1):
        picked = references[0]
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
