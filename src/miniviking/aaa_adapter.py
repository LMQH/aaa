"""aaa 外置记忆引擎适配：入口点指向这里的 `ENGINE`。"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from aaa.memory.protocol import HostModels

from .engine import Engine


def ENGINE(data_dir: Path, *, host_models: Optional[HostModels] = None) -> Engine:
    """宿主传独立数据目录；显式 opt-in 接收宿主 `memory` / `memory_embed` 角色模型。"""
    return Engine(Path(data_dir), host_models=host_models)


ENGINE.accepts_host_models = True  # type: ignore[attr-defined]
