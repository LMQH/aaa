"""secret.yaml 的读写、schema 归一与渠道探查。

secret.yaml 只存渠道（含 api_key）与默认模型；非密钥的可调设置在同目录的
config.toml（见 `settings.py`）。v1 的 `providers` 列表写法在内存里转成 v2
映射，启动时不改用户文件，下次保存才落新格式。
"""

import json
import logging
import re
import urllib.parse
import urllib.request
from time import monotonic
from typing import Dict, List, Optional

import httpx
import yaml

from ..model.provider import (
    DEFAULT_API,
    MODEL_KIND_EMBEDDING,
    MODEL_KIND_LLM,
    MODEL_KINDS,
    parse_cost,
)
from .instances import atomic_write
from .paths import SECRET_FILE
from .settings import Settings, configuration_lock

CONFIG_VERSION = 2

logger = logging.getLogger(__name__)


class ConfigError(Exception):
    """secret.yaml 存在但读不出有效配置；此时绝不进入向导，避免覆盖用户文件。"""


def load_config(settings: Settings) -> Optional[Dict]:
    """读取并归一 secret.yaml。

    文件不存在返回 None（首次启动）；存在但不可解析或没有有效渠道时抛
    `ConfigError`——调用方据此报错退出，不覆盖原文件。
    """
    try:
        contents = SECRET_FILE.read_bytes()
        settings.remember_file(SECRET_FILE, contents)
        data = yaml.safe_load(contents.decode("utf-8")) or {}
    except FileNotFoundError:
        settings.remember_file(SECRET_FILE, None)
        return None
    except (yaml.YAMLError, UnicodeError):
        raise ConfigError(f"{SECRET_FILE} 格式损坏，无法读取") from None
    except OSError:
        raise ConfigError(f"无法读取 {SECRET_FILE}，请检查文件权限") from None
    if not isinstance(data, dict):
        raise ConfigError(f"{SECRET_FILE} 顶层必须是映射")
    config = normalize_config(data, settings)
    if config is None:
        raise ConfigError(f"{SECRET_FILE} 里没有可用的渠道（需要 base_url、api_key 与 models）")
    return config


def save_config(config: Dict, *, settings: Optional[Settings] = None) -> None:
    """原子写入 secret.yaml，权限固定 0600。"""
    payload = yaml.safe_dump(config, allow_unicode=True, sort_keys=False)
    with configuration_lock(SECRET_FILE):
        if settings is not None:
            settings.check_files()
        atomic_write(SECRET_FILE, payload, private=True)
        if settings is not None:
            settings.remember_file(SECRET_FILE, SECRET_FILE.read_bytes())


def normalize_config(data: Dict, settings: Settings) -> Optional[Dict]:
    """把任意版本的配置归一成 v2：providers 映射 + default 两键 + enabled_models。"""
    providers = data.get("providers")
    if isinstance(providers, list):
        channels: Dict[str, Dict] = {}
        for index, item in enumerate(providers):
            if not isinstance(item, dict):
                continue
            provider_id = _legacy_id(item, index, channels)
            channel = _channel(provider_id, item)
            if channel:
                channels[provider_id] = channel
        default = None
    elif isinstance(providers, dict):
        channels = {}
        for provider_id, item in providers.items():
            if not isinstance(item, dict):
                continue
            channel = _channel(provider_id, item)
            if channel:
                channels[provider_id] = channel
        default = data.get("default")
    else:
        return None
    if not channels:
        return None

    provider, model = _default_pair(channels, default, data.get("default_model"))
    return {
        "version": CONFIG_VERSION,
        "default": {"provider": provider, "model": model},
        "enabled_models": [item for item in (data.get("enabled_models") or []) if isinstance(item, str)],
        "providers": channels,
    }


def _channel(provider_id: str, raw: Dict) -> Optional[Dict]:
    """单个渠道：地址、密钥、模型三者缺一不可。"""
    base_url = (raw.get("base_url") or "").rstrip("/")
    api_key = raw.get("api_key") or ""
    models = _models(provider_id, raw)
    if not base_url or not api_key or not models:
        return None
    channel = {
        "name": raw.get("name") or provider_id,
        "api": raw.get("api") or DEFAULT_API,
        "base_url": base_url,
        "api_key": api_key,
        "models": models,
    }
    return channel


def _models(provider_id: str, raw: Dict) -> List[Dict]:
    """模型条目：v1 是 id 列表 + context_windows 旁表，v2 是对象列表。

    `cost` 是可选的价目；形状不合法时丢弃该价目并告警，不让启动失败。
    """
    windows = raw.get("context_windows") or {}
    models: List[Dict] = []
    for item in raw.get("models") or []:
        if isinstance(item, str):
            entry = {"id": item, "context_window": windows.get(item)}
        elif isinstance(item, dict) and item.get("id"):
            entry = dict(item)
            raw_kind = entry.get("kind")
            if raw_kind is None or raw_kind == "":
                kind = MODEL_KIND_LLM
            elif isinstance(raw_kind, str) and raw_kind.strip() in MODEL_KINDS:
                kind = raw_kind.strip()
            else:
                raise ConfigError(
                    f"渠道 {provider_id} 模型 {entry.get('id')} 的 kind 非法：{raw_kind!r}（仅支持 llm / embedding）"
                )
            if kind == MODEL_KIND_EMBEDDING:
                entry["kind"] = MODEL_KIND_EMBEDDING
                entry["context_window"] = int(entry.get("context_window") or 0)
                raw_dim = entry.get("dimensions")
                if raw_dim is not None and raw_dim != "":
                    if isinstance(raw_dim, bool) or not isinstance(raw_dim, int) or raw_dim <= 0:
                        raise ConfigError(
                            f"渠道 {provider_id} 嵌入模型 {entry.get('id')} 的 dimensions 必须是正整数：{raw_dim!r}"
                        )
                    entry["dimensions"] = raw_dim
                else:
                    entry.pop("dimensions", None)
            else:
                entry.pop("kind", None)
                entry.pop("dimensions", None)
        else:
            continue
        if entry.get("kind") != MODEL_KIND_EMBEDDING:
            window = int(entry.get("context_window") or 0)
            if window > 0:
                entry["context_window"] = window
            else:
                entry.pop("context_window", None)
        if "cost" in entry:
            try:
                parse_cost(entry["cost"])
            except ValueError as exc:
                logger.warning("忽略 %s/%s 的价目：%s", provider_id, entry.get("id"), exc)
                entry.pop("cost", None)
        models.append({key: value for key, value in entry.items() if value is not None})
    return models


def _legacy_id(item: Dict, index: int, taken: Dict[str, Dict]) -> str:
    """v1 渠道没有 id：取主机名首段（api.deepseek.com -> deepseek），冲突时加序号。"""
    host = urllib.parse.urlparse(item.get("base_url") or "").hostname or item.get("name") or ""
    labels = [label for label in host.split(".") if label]
    if labels and labels[0] == "api":
        labels = labels[1:] or labels
    base = re.sub(r"[^a-z0-9-]", "-", (labels[0] if labels else "").lower()).strip("-")
    base = base or f"channel{index + 1}"
    provider_id, suffix = base, 2
    while provider_id in taken:
        provider_id = f"{base}-{suffix}"
        suffix += 1
    return provider_id


def _default_pair(channels: Dict[str, Dict], default, legacy_model) -> tuple:
    """默认模型：结构化配置优先，且优先选中 LLM 模型；失效时回落到首个可用 LLM 模型。"""
    if isinstance(default, dict):
        provider, model = default.get("provider"), default.get("model")
    else:
        provider, model = next(iter(channels)), legacy_model

    def llm_ids(channel_id: str) -> List[str]:
        return [
            item["id"]
            for item in channels[channel_id]["models"]
            if (item.get("kind") or MODEL_KIND_LLM) == MODEL_KIND_LLM
        ]

    if provider in channels:
        ids = llm_ids(provider)
        if model in ids:
            return provider, model
        if ids:
            return provider, ids[0]

    for channel_id in channels:
        ids = llm_ids(channel_id)
        if ids:
            return channel_id, ids[0]

    # 极端情况：所有渠道仅配了 embedding 模型，保留首项供后续明确报错
    first_provider = next(iter(channels))
    return first_provider, channels[first_provider]["models"][0]["id"]


_LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "0.0.0.0"})


def is_local_base_url(base_url: Optional[str]) -> bool:
    """判断端点地址是否指向本机服务（Ollama / LM Studio / Unsloth 等）。"""
    if not base_url:
        return False
    host = (urllib.parse.urlparse(base_url).hostname or "").strip().lower()
    return host in _LOCAL_HOSTS


def _origin_of(base_url: str) -> str:
    parsed = urllib.parse.urlparse(base_url)
    if parsed.scheme and parsed.netloc:
        return f"{parsed.scheme}://{parsed.netloc}"
    return base_url.rstrip("/")


def _probe_lmstudio_windows(base_url: str, api_key: str, deadline: float) -> Dict[str, int]:
    """LM Studio 补充探测 `/api/v0/models` 的已加载/最大上下文窗口；失败静默返回空。"""
    url = _origin_of(base_url) + "/api/v0/models"
    request = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=min(3, _remaining(deadline))) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except Exception:
        return {}
    out: Dict[str, int] = {}
    for item in payload.get("data", []) if isinstance(payload, dict) else []:
        if not isinstance(item, dict) or not item.get("id"):
            continue
        for key in ("loaded_context_length", "max_context_length", "context_length"):
            value = item.get(key)
            if type(value) is int and value > 0:
                out[item["id"]] = value
                break
    return out


def _ollama_context_from_show(payload: Dict) -> int:
    if not isinstance(payload, dict):
        return 0
    params_text = str(payload.get("parameters") or "")
    match = re.search(r"\bnum_ctx\s+(\d+)", params_text)
    if match:
        value = int(match.group(1))
        if value > 0:
            return value
    info = payload.get("model_info")
    if isinstance(info, dict):
        for key, value in info.items():
            if str(key).endswith(".context_length") and type(value) is int and value > 0:
                return value
    return 0


def _probe_ollama_windows(base_url: str, missing: List[str], deadline: float) -> Dict[str, int]:
    """Ollama `/v1/models` 不含上下文窗口；按需调同主机 `/api/show` 补全，最多查 20 个。"""
    if not missing:
        return {}
    url = _origin_of(base_url) + "/api/show"
    out: Dict[str, int] = {}
    for model_id in missing[:20]:
        body = json.dumps({"name": model_id}).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=min(3, _remaining(deadline))) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except Exception:
            # 首个就失败说明不是 Ollama 服务，直接停止后续探测。
            if not out:
                return {}
            continue
        window = _ollama_context_from_show(payload)
        if window > 0:
            out[model_id] = window
    return out


class ModelProbeError(Exception):
    """可直接呈现的探测错误，避免输出请求地址、响应原文或密钥。"""


def _remaining(deadline: float) -> float:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError
    return remaining


def probe_models(base_url: str, api_key: str, *, api: str = DEFAULT_API):
    """返回模型 id 列表与已探测到的正数窗口，沿用兼容端点作为默认协议。"""
    deadline = monotonic() + 15
    base_url = base_url.rstrip("/")
    headers = {"Accept": "application/json"}
    if api == "anthropic":
        url = base_url.removesuffix("/v1") + "/v1/models"
        headers.update({"x-api-key": api_key, "anthropic-version": "2023-06-01"})
        list_key, id_key, cursor_key = "data", "id", "after_id"
    elif api == "gemini":
        base_url = base_url.removesuffix("/v1beta").removesuffix("/v1")
        url = base_url + "/v1beta/models"
        headers["x-goog-api-key"] = api_key
        list_key, id_key, cursor_key = "models", "name", "pageToken"
    else:
        url = base_url + "/models"
        headers["Authorization"] = f"Bearer {api_key}"
        list_key, id_key, cursor_key = "data", "id", ""

    models: Dict[str, None] = {}
    windows: Dict[str, int] = {}
    cursors: set[str] = set()
    params = {}
    try:
        with httpx.Client(headers=headers, follow_redirects=not cursor_key) as client:
            while True:
                response = client.get(url, params=params, timeout=_remaining(deadline))
                response.raise_for_status()
                payload = response.json()
                for item in payload.get(list_key, []):
                    if not isinstance(item, dict):
                        continue
                    model_id = item.get(id_key)
                    if not isinstance(model_id, str) or not model_id or not model_id.isprintable():
                        continue
                    if api == "gemini":
                        if "generateContent" not in (item.get("supportedGenerationMethods") or []):
                            continue
                        model_id = model_id.removeprefix("models/")
                    if not model_id:
                        continue
                    models[model_id] = None
                    for key in (
                        "loaded_context_length", "context_length", "context_window",
                        "max_context_length", "max_input_tokens", "inputTokenLimit",
                    ):
                        value = item.get(key)
                        if type(value) is int and value > 0:
                            windows[model_id] = value
                            break
                if api == "anthropic":
                    cursor = payload.get("last_id") if payload.get("has_more") else None
                elif api == "gemini":
                    cursor = payload.get("nextPageToken")
                else:
                    cursor = None
                if not cursor:
                    break
                if not isinstance(cursor, str) or cursor in cursors:
                    raise ModelProbeError("平台返回了无效的模型分页。")
                cursors.add(cursor)
                params = {cursor_key: cursor}
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status in (401, 403) or (api == "gemini" and status == 400 and not params):
            raise ModelProbeError("平台未接受密钥，请检查密钥或访问权限。") from None
        raise ModelProbeError(f"平台无法提供模型列表（HTTP {status}）。") from None
    except (httpx.TimeoutException, TimeoutError):
        raise ModelProbeError("连接平台超时，请检查网络后重试。") from None
    except httpx.RequestError:
        raise ModelProbeError("无法连接平台，请检查网络后重试。") from None
    except (AttributeError, TypeError, ValueError):
        raise ModelProbeError("平台返回的模型列表无法读取。") from None

    if api not in ("anthropic", "gemini") and is_local_base_url(base_url):
        missing = [mid for mid in models if mid not in windows]
        if missing:
            local_windows = _probe_lmstudio_windows(base_url, api_key, deadline)
            windows.update({mid: local_windows[mid] for mid in missing if mid in local_windows})
            missing = [mid for mid in missing if mid not in windows]
            windows.update(_probe_ollama_windows(base_url, missing, deadline))

    return list(models), windows
