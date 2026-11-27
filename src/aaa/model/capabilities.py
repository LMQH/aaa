"""模型能力字典：随包快照、刷新缓存与「渠道 → 目录」的匹配。

字典只承载 aaa 真正消费的四个字段：能否看图、上下文窗口、最大输出、单价。
数据源是 models.dev 的公开目录；`/models refresh` 把最新一份写到用户缓存，
随包快照兜底，两者都是同一份格式，缓存优先。

匹配按「渠道 id → 目录 provider → 模型 id」三跳，对不上就是未知，不猜最像的：
未知在能力判断上等同「看不了」，在窗口与价格上退回声明的默认值。
"""

import gzip
import json
from functools import lru_cache
from pathlib import Path
from typing import Dict, Optional, Tuple

SCHEMA = 1
SNAPSHOT_FILE = Path(__file__).with_name("catalog_data.json.gz")
SOURCE_URL = "https://models.dev/api.json"

# aaa 的渠道 id → 目录 provider id。只登记对不上的那些，能直接命中就不必列。
PROVIDER_ALIASES: Dict[str, str] = {
    "zhipu": "zhipuai",
    "zhipu-coding-plan": "zhipuai-coding-plan",
    "moonshot": "moonshotai",
    "dashscope": "alibaba",
    "qwen": "alibaba",
    "gemini": "google",
}

# 目录里没有的平台：查询直接返回 None，落在「未知」。
PROVIDER_ABSENT = frozenset({"ollama", "unsloth"})


def _load(path: Path) -> Optional[dict]:
    try:
        with gzip.open(path, "rb") as handle:
            payload = json.loads(handle.read().decode("utf-8"))
    except (OSError, ValueError, EOFError):
        return None
    if not isinstance(payload, dict) or payload.get("schema") != SCHEMA:
        return None
    if not isinstance(payload.get("providers"), dict):
        return None
    return payload


@lru_cache(maxsize=1)
def snapshot() -> dict:
    """随包快照；缺失或损坏时返回空目录（全部按未知处理）。"""
    return _load(SNAPSHOT_FILE) or {"schema": SCHEMA, "providers": {}}


def load_cache(path: Path) -> Optional[dict]:
    """刷新后的缓存；不存在、损坏或版本不符时返回 None。"""
    return _load(path)


class Entry:
    """字典里一个模型的四个字段；字段各自可为 None（未知）。"""

    def __init__(self, raw: dict) -> None:
        self.vision: Optional[bool] = bool(raw["v"]) if "v" in raw else None
        self.context: Optional[int] = raw.get("c")
        self.output: Optional[int] = raw.get("o")
        price = raw.get("p")
        self.price: Optional[Tuple[float, float, float, float]] = None
        if isinstance(price, list) and len(price) == 4:
            self.price = (
                float(price[0]),
                float(price[1]),
                float(price[2] or 0.0),
                float(price[3] or 0.0),
            )


def _models_of(directory: dict, provider_id: str) -> Optional[dict]:
    providers = directory.get("providers") or {}
    candidate = provider_id if provider_id not in PROVIDER_ABSENT else None
    for name in (candidate, PROVIDER_ALIASES.get(provider_id)):
        if name and isinstance(providers.get(name), dict):
            return providers[name]
    return None


def _pick(models: dict, model_id: str) -> Optional[dict]:
    entry = models.get(model_id)
    if isinstance(entry, dict):
        return entry
    lowered = model_id.lower()
    for name, value in models.items():
        if name.lower() == lowered and isinstance(value, dict):
            return value
    # 聚合平台用 `vendor/name`：用户只写裸名时按唯一后缀认一次，多个同名即放弃。
    bare = lowered.split("/")[-1]
    matches = [value for name, value in models.items()
               if name.lower().split("/")[-1] == bare and isinstance(value, dict)]
    return matches[0] if len(matches) == 1 else None


def lookup(provider_id: str, model_id: str, *, cache: Optional[dict] = None) -> Optional[Entry]:
    """按「刷新缓存 → 随包快照」的顺序查一个模型；对不上返回 None。"""
    for directory in (cache, snapshot()):
        if not directory:
            continue
        models = _models_of(directory, provider_id)
        if not models:
            continue
        raw = _pick(models, model_id)
        if raw is not None:
            return Entry(raw)
    return None


def fetch(url: str = SOURCE_URL, timeout: float = 60.0) -> dict:
    """下载目录原文（带 gzip 协商）；失败直接抛异常，由调用方报给用户。"""
    import urllib.request

    request = urllib.request.Request(
        url,
        headers={
            "Accept-Encoding": "gzip",
            "Accept": "application/json",
            # 默认的 Python-urllib UA 会被 CDN 直接 403。
            "User-Agent": "aaa-terminal-agent",
        },
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read()
        if (response.headers.get("Content-Encoding") or "").lower() == "gzip":
            raw = gzip.decompress(raw)
    payload = json.loads(raw.decode("utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("目录格式不符：顶层不是对象")
    return payload


def compact(payload: dict) -> dict:
    """目录原文 → 快照格式。图片能力只看输入模态，`attachment` 还包含文件附件。"""
    providers: Dict[str, dict] = {}
    for provider_id, provider in payload.items():
        models: Dict[str, dict] = {}
        for model_id, model in (provider.get("models") or {}).items():
            modalities = (model.get("modalities") or {}).get("input") or []
            limit = model.get("limit") or {}
            cost = model.get("cost") or {}
            price = None
            if isinstance(cost.get("input"), (int, float)) and isinstance(cost.get("output"), (int, float)):
                price = [float(cost["input"]), float(cost["output"]),
                         cost.get("cache_read"), cost.get("cache_write")]
            models[model_id] = {
                "v": "image" in modalities,
                "c": limit.get("context") if isinstance(limit.get("context"), int) else None,
                "o": limit.get("output") if isinstance(limit.get("output"), int) else None,
                "p": price,
            }
        if models:
            providers[provider_id] = models
    return {"schema": SCHEMA, "source": "models.dev", "providers": providers}


def write_cache(path: Path, directory: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    with open(temp, "wb") as handle:
        with gzip.GzipFile(fileobj=handle, mode="wb", compresslevel=9, mtime=0) as gz:
            gz.write(json.dumps(directory, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    temp.replace(path)


def diff(old: dict, new: dict) -> Tuple[int, int, list]:
    """刷新前后的差异：返回 (能力变化数, 窗口变化数, 前几条示例)。"""
    vision_changed = 0
    window_changed = 0
    samples = []
    for provider_id, models in (new.get("providers") or {}).items():
        previous = ((old.get("providers") or {}).get(provider_id) or {})
        for model_id, entry in models.items():
            before = previous.get(model_id)
            if not isinstance(before, dict):
                continue
            if bool(before.get("v")) != bool(entry.get("v")):
                vision_changed += 1
                if len(samples) < 3:
                    samples.append(f"{provider_id}/{model_id}：图片 {before.get('v')} → {entry.get('v')}")
            elif before.get("c") != entry.get("c"):
                window_changed += 1
                if len(samples) < 3:
                    samples.append(f"{provider_id}/{model_id}：窗口 {before.get('c')} → {entry.get('c')}")
    return vision_changed, window_changed, samples
