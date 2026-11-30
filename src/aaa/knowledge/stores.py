"""知识库存储后端的发现：插件直接实现 Agno VectorDb。

内置 lancedb 始终可选；外置存储从 ~/.aaa/knowledge_stores/*.py 或
aaa.knowledge_stores 入口点发现。发现阶段不执行插件代码；构造时校验
返回值是 agno.vectordb.VectorDb，否则按启动失败处理。
"""

import importlib.metadata
import importlib.util
import re
import sys
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple

from agno.vectordb.base import VectorDb

from ..config.paths import KNOWLEDGE_STORES_DIR
from .protocol import KnowledgeEngineError

ENTRY_GROUP = "aaa.knowledge_stores"
NAME = re.compile(r"[a-z0-9][a-z0-9_-]*")
BUILTIN_ID = "lancedb"


def _entry_points() -> Tuple:
    try:
        return tuple(importlib.metadata.entry_points(group=ENTRY_GROUP))
    except Exception:
        return ()


def _entry_map() -> Dict[str, object]:
    return {point.name: point for point in _entry_points()}


def store_ids(extra_dir: Optional[Path] = None) -> Tuple[str, ...]:
    """可用存储标识：内置 lancedb、本地文件、入口点；不加载插件代码。"""
    dirs = [d for d in (extra_dir, KNOWLEDGE_STORES_DIR) if d is not None]
    local = sorted({path.stem for d in dirs for path in d.glob("*.py") if path.is_file()})
    return tuple(dict.fromkeys(
        name for name in (BUILTIN_ID, *local, *_entry_map()) if NAME.fullmatch(name)
    ))


def _load_file(store_id: str, path: Path) -> Callable:
    module_name = f"aaa_knowledge_store_{store_id}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise KnowledgeEngineError(f"知识库存储 {store_id} 无法加载：{path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except (Exception, SystemExit) as exc:
        sys.modules.pop(module_name, None)
        raise KnowledgeEngineError(f"知识库存储 {store_id} 加载失败（{type(exc).__name__}）") from exc
    factory = getattr(module, "STORE", None)
    if not callable(factory):
        raise KnowledgeEngineError(f"知识库存储 {store_id} 缺少可调用的 STORE")
    return factory


def _factory(store_id: str, extra_dir: Optional[Path] = None) -> Optional[Callable]:
    for directory in (extra_dir, KNOWLEDGE_STORES_DIR):
        if directory is None:
            continue
        candidate = directory / f"{store_id}.py"
        if candidate.is_file():
            return _load_file(store_id, candidate)
    point = _entry_map().get(store_id)
    if point is None:
        return None
    try:
        factory = point.load()
    except (Exception, SystemExit) as exc:
        raise KnowledgeEngineError(f"知识库存储 {store_id} 加载失败（{type(exc).__name__}）") from exc
    if not callable(factory):
        raise KnowledgeEngineError(f"知识库存储 {store_id} 的入口不可调用")
    return factory


def resolve_store(store_id: str, path: Path, embedder, extra_dir: Optional[Path] = None):
    """构造存储后端；插件按 `STORE(path, embedder) -> VectorDb` 实现。"""
    if not NAME.fullmatch(store_id or ""):
        raise KnowledgeEngineError(f"无法识别知识库存储：{store_id or '未选择'}")
    path = Path(path)
    path.mkdir(parents=True, exist_ok=True)
    if store_id == BUILTIN_ID:
        try:
            from agno.vectordb.lancedb import LanceDb
        except ImportError as exc:
            raise KnowledgeEngineError("向量存储 lancedb 未安装：uv sync --frozen") from exc
        return LanceDb(uri=str(path), table_name="knowledge", embedder=embedder)
    factory = _factory(store_id, extra_dir)
    if factory is None:
        raise KnowledgeEngineError(
            f"找不到知识库存储：{store_id}（可用：{'、'.join(store_ids(extra_dir))}）"
        )
    try:
        store = factory(path, embedder)
    except (Exception, SystemExit) as exc:
        raise KnowledgeEngineError(f"知识库存储 {store_id} 初始化失败（{type(exc).__name__}）") from exc
    if not isinstance(store, VectorDb):
        raise KnowledgeEngineError(
            f"知识库存储 {store_id} 必须返回 agno.vectordb.VectorDb 实例"
        )
    return store
