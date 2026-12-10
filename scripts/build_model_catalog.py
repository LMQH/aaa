#!/usr/bin/env python3
"""生成随包内置的模型能力快照（`src/aaa/model/catalog_data.json.gz`）。

快照承载 aaa 消费的五个字段：能否看图、上下文窗口、最大输出、单价、智能指数。
能力与价格来自 models.dev；智能指数来自 Artificial Analysis 的免费目录，只在
构建时抓取一次，运行时刷新 models.dev 会把旧值原样带过。

key 按「环境变量 `AA_API_KEY` → `~/.secrets/aaa/aa.key`」读取；都没有就跳过
智能指数，保留上一份快照里的值，构建照常完成。

用法：
    python scripts/build_model_catalog.py                 # 联网拉取
    python scripts/build_model_catalog.py path/to/api.json  # 用本地副本
"""

import gzip
import json
import os
import sys
import urllib.request
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from aaa.model import capabilities  # noqa: E402

SOURCE_URL = "https://models.dev/api.json"
AA_URL = "https://artificialanalysis.ai/api/v2/language/models/free"
AA_KEY_ENV = "AA_API_KEY"
AA_KEY_FILES = (
    Path.home() / ".secrets" / "aaa" / "aa.key",
    Path.home() / ".secrets" / "aaa" / "aa.txt",
)
ALIASES_FILE = ROOT / "src" / "aaa" / "model" / "aa_aliases.json"
OUT = ROOT / "src" / "aaa" / "model" / "catalog_data.json.gz"


def fetch(url: str, headers: dict | None = None) -> dict:
    request = urllib.request.Request(
        url,
        headers={
            "Accept-Encoding": "gzip",
            "Accept": "application/json",
            "User-Agent": "aaa-terminal-agent",
            **(headers or {}),
        },
    )
    with urllib.request.urlopen(request, timeout=120) as response:
        raw = response.read()
        if (response.headers.get("Content-Encoding") or "").lower() == "gzip":
            raw = gzip.decompress(raw)
    return json.loads(raw.decode("utf-8"))


def api_key() -> str | None:
    value = os.environ.get(AA_KEY_ENV)
    if value and value.strip():
        return value.strip()
    for path in AA_KEY_FILES:
        try:
            value = path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if value:
            return value
    return None


def fetch_intelligence(key: str) -> tuple[list, int | None]:
    """拉 Artificial Analysis 免费目录的全部页；返回记录与指数版本。"""
    records: list = []
    version = None
    page = 1
    while True:
        payload = fetch(f"{AA_URL}?page={page}", headers={"x-api-key": key})
        records.extend(payload.get("data") or [])
        version = payload.get("intelligence_index_version", version)
        if not (payload.get("pagination") or {}).get("has_more"):
            break
        page += 1
    return records, version


def load_previous() -> dict:
    try:
        with gzip.open(OUT, "rb") as handle:
            payload = json.loads(handle.read())
    except (OSError, ValueError, EOFError):
        return {}
    return payload if isinstance(payload, dict) else {}


def write_snapshot(snapshot: dict) -> None:
    data = json.dumps(snapshot, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    with open(OUT, "wb") as handle:
        with gzip.GzipFile(fileobj=handle, mode="wb", compresslevel=9, mtime=0) as gz:
            gz.write(data)


def main(argv: list[str]) -> int:
    payload = json.loads(Path(argv[1]).read_text(encoding="utf-8")) if len(argv) > 1 else fetch(SOURCE_URL)
    previous = load_previous()

    key = api_key()
    table: dict = {}
    version = None
    if key:
        records, version = fetch_intelligence(key)
        table = capabilities.intelligence_index(records)
    else:
        print("未找到 AA_API_KEY 或 ~/.secrets/aaa/aa.key，跳过智能指数，保留上一份快照里的值。")

    aliases = None
    if ALIASES_FILE.exists():
        aliases = json.loads(ALIASES_FILE.read_text(encoding="utf-8"))

    snapshot = capabilities.compact(payload, intelligence=table or None, aliases=aliases)
    if table:
        snapshot["intel"] = {
            "version": version,
            "fetched": date.today().isoformat(),
            "source": "artificialanalysis.ai",
        }
    else:
        capabilities.carry_intelligence(previous, snapshot)

    write_snapshot(snapshot)

    total = sum(len(models) for models in snapshot["providers"].values())
    matched = sum(
        1 for models in snapshot["providers"].values()
        for entry in models.values() if entry.get("i") is not None
    )
    print(f"{OUT.relative_to(ROOT)}: {len(snapshot['providers'])} providers, "
          f"{total} models, {OUT.stat().st_size / 1024:.0f} KB")
    if table:
        print(f"智能指数：{matched}/{total} 个模型命中（Artificial Analysis v{version}）")
    elif matched:
        print(f"智能指数：沿用上一份快照，{matched}/{total} 个模型有值")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
