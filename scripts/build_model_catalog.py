#!/usr/bin/env python3
"""生成随包内置的模型能力快照（`src/aaa/model/catalog_data.json.gz`）。

快照只保留 aaa 消费的四个字段：能否看图、上下文窗口、最大输出、单价。
数据源是 models.dev 的公开目录；联网刷新由 `/models refresh` 在运行时完成，
本脚本只负责发版时把最新一份冻进包里。

用法：
    python scripts/build_model_catalog.py                 # 联网拉取
    python scripts/build_model_catalog.py path/to/api.json  # 用本地副本
"""

import gzip
import json
import sys
import urllib.request
from pathlib import Path

SOURCE_URL = "https://models.dev/api.json"
OUT = Path(__file__).resolve().parent.parent / "src" / "aaa" / "model" / "catalog_data.json.gz"
SCHEMA = 1


def fetch(url: str) -> dict:
    request = urllib.request.Request(url, headers={"Accept-Encoding": "gzip", "Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=120) as response:
        raw = response.read()
        if response.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
    return json.loads(raw.decode("utf-8"))


def compact(payload: dict) -> dict:
    """目录 → 快照。`attachment` 比图片宽（含文件附件），图片能力只看输入模态。"""
    providers = {}
    for provider_id, provider in payload.items():
        models = {}
        for model_id, model in (provider.get("models") or {}).items():
            modalities = (model.get("modalities") or {}).get("input") or []
            limit = model.get("limit") or {}
            cost = model.get("cost") or {}
            price = None
            if isinstance(cost.get("input"), (int, float)) and isinstance(cost.get("output"), (int, float)):
                price = [
                    float(cost["input"]),
                    float(cost["output"]),
                    cost.get("cache_read"),
                    cost.get("cache_write"),
                ]
            models[model_id] = {
                "v": "image" in modalities,
                "c": limit.get("context") if isinstance(limit.get("context"), int) else None,
                "o": limit.get("output") if isinstance(limit.get("output"), int) else None,
                "p": price,
            }
        if models:
            providers[provider_id] = models
    return {"schema": SCHEMA, "source": "models.dev", "providers": providers}


def main(argv: list[str]) -> int:
    payload = json.loads(Path(argv[1]).read_text(encoding="utf-8")) if len(argv) > 1 else fetch(SOURCE_URL)
    snapshot = compact(payload)
    data = json.dumps(snapshot, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    with open(OUT, "wb") as handle:
        with gzip.GzipFile(fileobj=handle, mode="wb", compresslevel=9, mtime=0) as gz:
            gz.write(data)
    total = sum(len(models) for models in snapshot["providers"].values())
    print(f"{OUT.relative_to(OUT.parent.parent.parent.parent)}: {len(snapshot['providers'])} providers, "
          f"{total} models, {OUT.stat().st_size / 1024:.0f} KB")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
