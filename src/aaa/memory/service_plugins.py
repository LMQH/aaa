"""`aaa.memory_services` 插件发现与加载：发现不执行代码，选中后才加载。"""

from __future__ import annotations

import importlib.metadata
import importlib.util
import sys
import tomllib
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

from ..config import paths
from .protocol import MemoryEngineError
from .service_config import RESERVED_SERVICE_IDS, SERVICE_ID_RE, validate_service_record

ENTRY_GROUP = "aaa.memory_services"


def _services_dir() -> Path:
    return Path(paths.MEMORY_SERVICES_DIR)


def _valid_plugin_id(name: str) -> bool:
    return bool(name) and SERVICE_ID_RE.fullmatch(name) is not None and name not in RESERVED_SERVICE_IDS


def _entry_points() -> Tuple:
    try:
        return tuple(importlib.metadata.entry_points(group=ENTRY_GROUP))
    except Exception:
        return ()


def _entry_map() -> Dict[str, Any]:
    return {point.name: point for point in _entry_points() if _valid_plugin_id(point.name)}


def _local_files() -> Dict[str, Path]:
    directory = _services_dir()
    if not directory.is_dir():
        return {}
    result: Dict[str, Path] = {}
    for path in sorted(directory.glob("*.py")):
        if path.is_file() and _valid_plugin_id(path.stem):
            result[path.stem] = path
    return result


def _parse_sidecar(plugin_id: str, path: Path) -> Dict[str, Any]:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise MemoryEngineError(f"记忆服务插件 {plugin_id} 的侧车元数据无法解析") from exc
    if not isinstance(data, dict):
        raise MemoryEngineError(f"记忆服务插件 {plugin_id} 的侧车元数据必须是表")
    if "id" in data and data["id"] != plugin_id:
        raise MemoryEngineError(f"记忆服务插件 {plugin_id} 的侧车 id 与文件名不一致")
    for field in ("name", "version", "description"):
        if field in data and not isinstance(data[field], str):
            raise MemoryEngineError(f"记忆服务插件 {plugin_id} 的侧车 {field} 必须是字符串")
    return data


def discover() -> Tuple[Dict[str, Any], ...]:
    """列出所有插件静态元数据；不导入模块、不执行插件代码。"""
    entries: list[Dict[str, Any]] = []
    local = _local_files()
    for plugin_id, path in local.items():
        meta: Dict[str, Any] = {"id": plugin_id, "source": "file", "path": str(path)}
        sidecar = path.with_suffix(".toml")
        if sidecar.is_file():
            try:
                static = _parse_sidecar(plugin_id, sidecar)
                for field in ("name", "version", "description"):
                    if field in static:
                        meta[field] = static[field]
            except MemoryEngineError as exc:
                meta["error"] = str(exc)
        entries.append(meta)
    for plugin_id, point in _entry_map().items():
        if plugin_id in local:
            continue
        meta = {"id": plugin_id, "source": "entry_point"}
        try:
            dist = getattr(point, "dist", None)
            if dist is not None:
                meta["name"] = str(dist.metadata.get("Name") or plugin_id)
                meta["version"] = str(dist.version or "")
                summary = dist.metadata.get("Summary")
                if summary:
                    meta["description"] = str(summary)
        except Exception:
            pass
        entries.append(meta)
    return tuple(entries)


def plugin_ids() -> Tuple[str, ...]:
    return tuple(item["id"] for item in discover())


def _sidecar(plugin_id: str, file: Path) -> None:
    sidecar = file.with_suffix(".toml")
    if sidecar.is_file():
        _parse_sidecar(plugin_id, sidecar)


def _load_local(plugin_id: str, path: Path) -> Callable:
    _sidecar(plugin_id, path)
    module_name = f"aaa_memory_service_{plugin_id}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise MemoryEngineError(f"记忆服务插件 {plugin_id} 无法加载：{path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except (Exception, SystemExit) as exc:
        sys.modules.pop(module_name, None)
        raise MemoryEngineError(f"记忆服务插件 {plugin_id} 加载失败（{type(exc).__name__}）") from exc
    factory = getattr(module, "SERVICE", None)
    if not callable(factory):
        raise MemoryEngineError(f"记忆服务插件 {plugin_id} 缺少可调用的 SERVICE")
    return factory


def _load_entry(plugin_id: str, point: Any) -> Callable:
    try:
        factory = point.load()
    except (Exception, SystemExit) as exc:
        raise MemoryEngineError(f"记忆服务插件 {plugin_id} 加载失败（{type(exc).__name__}）") from exc
    if not callable(factory):
        raise MemoryEngineError(f"记忆服务插件 {plugin_id} 的入口不可调用")
    return factory


def has_plugin(plugin_id: str) -> bool:
    if not _valid_plugin_id(plugin_id):
        return False
    return plugin_id in _local_files() or plugin_id in _entry_map()


def source_of(plugin_id: str) -> Optional[str]:
    if not _valid_plugin_id(plugin_id):
        return None
    if plugin_id in _local_files():
        return "file"
    if plugin_id in _entry_map():
        return "entry_point"
    return None


def load_factory(plugin_id: str) -> Callable:
    if not _valid_plugin_id(plugin_id):
        raise MemoryEngineError(f"无法识别记忆服务插件：{plugin_id}")
    local = _local_files()
    if plugin_id in local:
        return _load_local(plugin_id, local[plugin_id])
    point = _entry_map().get(plugin_id)
    if point is not None:
        return _load_entry(plugin_id, point)
    raise MemoryEngineError(f"找不到记忆服务插件：{plugin_id}")


def create_plugin(plugin_id: str, record: Optional[Mapping[str, Any]] = None):
    """加载插件并构造引擎对象；只传入服务记录与 id，不传 HostModels。"""
    factory = load_factory(plugin_id)
    config: Dict[str, Any] = {"id": plugin_id}
    if record is not None:
        normalized = validate_service_record(plugin_id, record, require_endpoint=False)
        config.update(normalized)
    config["id"] = plugin_id
    try:
        engine = factory(dict(config))
    except (Exception, SystemExit) as exc:
        raise MemoryEngineError(f"记忆服务插件 {plugin_id} 初始化失败（{type(exc).__name__}）") from exc
    if not callable(getattr(engine, "recall", None)):
        raise MemoryEngineError(f"记忆服务插件 {plugin_id} 返回对象缺少 recall")
    return engine
