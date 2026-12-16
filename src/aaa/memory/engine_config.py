"""共享 miniviking 引擎的接入配置（engine-client.toml）。"""

from __future__ import annotations

import tomllib
from pathlib import Path

from ..config import paths


def load_engine_root() -> Path:
    """读取全局 engine-client.toml 的 [engine].root，缺省为 ~/.aaa/engine。"""
    file = Path(paths.ENGINE_CLIENT_FILE)
    try:
        data = tomllib.loads(file.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        data = {}
    engine = data.get("engine") if isinstance(data, dict) else None
    raw = engine.get("root") if isinstance(engine, dict) else None
    if isinstance(raw, str) and raw.strip():
        return Path(raw).expanduser()
    return Path(paths.ENGINE_ROOT_DIR)
