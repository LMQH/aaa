"""模型能力字典：随包快照、刷新缓存与「渠道 → 目录」的匹配。

字典承载 aaa 消费的五个字段：能否看图、上下文窗口、最大输出、单价、智能指数。
前四个来自 models.dev 的公开目录，随包快照与 `/models refresh` 的缓存是同一份格式；
智能指数来自 Artificial Analysis 的公开指数，只在发版构建时抓取，随快照固定在
`i` 字段上，运行时刷新 models.dev 会把旧值原样带过，不联网更新。

匹配按「渠道 id → 目录 provider → 模型 id」三跳，对不上就是未知，不猜最像的：
未知在能力判断上等同「看不了」，在窗口与价格上退回声明的默认值。
"""

import gzip
import json
import re
from functools import lru_cache
from pathlib import Path
from typing import Dict, Optional, Tuple

from .governance import THINKING_LEVELS

SCHEMA = 2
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
    """字典里一个模型的七个字段；字段各自可为 None（未知）。"""

    def __init__(self, raw: dict) -> None:
        self.vision: Optional[bool] = bool(raw["v"]) if "v" in raw else None
        self.context: Optional[int] = raw.get("c")
        self.output: Optional[int] = raw.get("o")
        score = raw.get("i")
        self.intelligence: Optional[float] = float(score) if isinstance(score, (int, float)) else None
        speed = raw.get("t")
        self.throughput: Optional[float] = float(speed) if isinstance(speed, (int, float)) else None
        latency = raw.get("l")
        self.first_answer: Optional[float] = float(latency) if isinstance(latency, (int, float)) else None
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


_EFFORT_SUFFIX_WORDS = tuple(
    sorted(
        (level for level in THINKING_LEVELS if level not in ("default", "off", "on")),
        key=len,
        reverse=True,
    )
)
_INDEX_SUFFIX = re.compile(
    r"\((?:" + "|".join(re.escape(level) for level in _EFFORT_SUFFIX_WORDS) + r"|non[\s-]?reasoning)[^)]*\)",
    re.IGNORECASE,
)


def index_slug(value: object) -> str:
    """把模型名或 slug 归一到 `deepseek-v4-1-flash-1017` 这一种写法。"""
    text = _INDEX_SUFFIX.sub("", str(value or "")).strip().lower()
    return re.sub(r"[^a-z0-9]+", "-", text).strip("-")


def intelligence_index(records: list) -> Dict[str, dict]:
    """Artificial Analysis 免费目录 → `{slug: {score, released, tps, latency}}`。

    目录按 effort 变体逐条返回（`(Max)`、`(High)` 各一条），这里只留最高分那一档；
    速度与首答延迟取同一条记录的 `performance_v3`，旧 `performance` 字段已弃用。
    """
    table: Dict[str, dict] = {}
    for item in records:
        if not isinstance(item, dict):
            continue
        score = (item.get("evaluations") or {}).get("artificial_analysis_intelligence_index")
        if not isinstance(score, (int, float)):
            continue
        slug = index_slug(item.get("slug"))
        if not slug:
            continue
        current = table.get(slug)
        if current is None or float(score) > current["score"]:
            performance = item.get("performance_v3") or {}
            table[slug] = {
                "score": float(score),
                "released": str(item.get("release_date") or ""),
                "tps": performance.get("mean_output_tokens_per_second"),
                "latency": performance.get("mean_time_to_first_answer_token_seconds"),
            }
    return table


def match_intelligence(
    model_id: str,
    canonical: Optional[str],
    table: Dict[str, dict],
    aliases: Optional[Dict[str, str]] = None,
) -> Optional[str]:
    """按「别名 → canonical → 归一 id → 同厂商最新」找 slug；仍不唯一就放弃。

    canonical 是 models.dev 的权威映射，能区分 `deepseek-v4.1-flash` 与
    `deepseek-v4.1-flash-1017` 这类真实不同版本；模糊层只在 canonical 缺失时兜底，
    且要求同一厂商前缀与名称全包含，多个最新版本并列时放弃。
    """
    if not table:
        return None
    alias = (aliases or {}).get(model_id)
    if alias:
        slug = index_slug(alias)
        return slug if slug in table else None
    if canonical:
        slug = index_slug(str(canonical).split("/")[-1])
        if slug in table:
            return slug
    slug = index_slug(str(model_id).split("/")[-1])
    if not slug:
        return None
    if slug in table:
        return slug
    tokens = set(slug.split("-"))
    if not tokens:
        return None
    head = slug.split("-")[0]
    candidates = [
        name for name in table
        if tokens <= set(name.split("-")) and name.split("-")[0] == head
    ]
    if not candidates:
        return None
    latest = max(table[name]["released"] for name in candidates)
    newest = [name for name in candidates if table[name]["released"] == latest]
    return newest[0] if len(newest) == 1 else None


def carry_index(previous: dict, directory: dict) -> None:
    """刷新 models.dev 时把上一份字典的指数与速度带过来；AA 数据不随这次更新变化。"""
    providers = previous.get("providers") or {}
    for provider_id, models in (directory.get("providers") or {}).items():
        old_models = providers.get(provider_id) or {}
        for model_id, entry in models.items():
            old = old_models.get(model_id)
            if not isinstance(old, dict):
                continue
            for key in ("i", "t", "l"):
                value = old.get(key)
                if isinstance(value, (int, float)):
                    entry[key] = value
    if isinstance(previous.get("intel"), dict):
        directory["intel"] = previous["intel"]


def meta(directory: Optional[dict] = None) -> dict:
    """智能指数的元数据（版本、抓取日期、来源）；没有就返回空字典。"""
    payload = snapshot() if directory is None else directory
    value = (payload or {}).get("intel")
    return value if isinstance(value, dict) else {}


def unique_models(directory: Optional[dict] = None) -> Dict[str, dict]:
    """按裸模型 id 汇总指数与速度，供跨渠道兜底；任一字段出现不同值就整条放弃。"""
    payload = directory if directory else snapshot()
    seen: Dict[str, set] = {}
    for models in (payload.get("providers") or {}).values():
        if not isinstance(models, dict):
            continue
        for name, raw in models.items():
            if not isinstance(raw, dict):
                continue
            values = tuple(raw.get(key) for key in ("i", "t", "l"))
            if all(value is None for value in values):
                continue
            seen.setdefault(name.lower().split("/")[-1], set()).add(values)
    return {
        name: dict(zip(("i", "t", "l"), next(iter(values))))
        for name, values in seen.items() if len(values) == 1
    }


def compact(
    payload: dict,
    *,
    intelligence: Optional[Dict[str, dict]] = None,
    aliases: Optional[Dict[str, str]] = None,
) -> dict:
    """目录原文 → 快照格式。图片能力只看输入模态，`attachment` 还包含文件附件。

    `intelligence` 是 Artificial Analysis 的模型表；给了才写 `i`，没给留空，
    由刷新流程从上一份字典里原样带过。
    """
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
            entry = {
                "v": "image" in modalities,
                "c": limit.get("context") if isinstance(limit.get("context"), int) else None,
                "o": limit.get("output") if isinstance(limit.get("output"), int) else None,
                "p": price,
            }
            if intelligence:
                slug = match_intelligence(
                    model_id, model.get("canonical_model_id"), intelligence, aliases
                )
                info = intelligence[slug] if slug else None
                entry["i"] = info["score"] if info else None
                if info and isinstance(info.get("tps"), (int, float)):
                    entry["t"] = float(info["tps"])
                if info and isinstance(info.get("latency"), (int, float)):
                    entry["l"] = float(info["latency"])
            models[model_id] = entry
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
