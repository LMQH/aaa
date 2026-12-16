"""只发现外置引擎；发现不执行代码，启动只加载选中的插件。"""

import importlib.metadata
import importlib.util
import re
import sys
from inspect import Parameter, signature
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple

from ..config import paths
from . import service_config, service_plugins
from .engine_config import load_engine_root
from .protocol import HostModels, MemoryEngineError
from .service_client import ServiceClient
from .service_external import ThirdPartyServiceClient

ENTRY_GROUP = "aaa.memory_engines"
MEMORY_ENGINES_DIR = paths.MEMORY_ENGINES_DIR
NAME = re.compile(r"[a-z0-9][a-z0-9_-]*")
BUILTIN_MINIVIKING = "miniviking"


def _entry_points() -> Tuple:
    try:
        return tuple(importlib.metadata.entry_points(group=ENTRY_GROUP))
    except Exception:
        return ()


def _entry_map() -> Dict[str, object]:
    return {point.name: point for point in _entry_points()}


def engine_ids(extra_dir: Optional[Path] = None) -> Tuple[str, ...]:
    """可用外置标识；不加载插件代码。"""
    dirs = [d for d in (extra_dir, MEMORY_ENGINES_DIR) if d is not None]
    local = sorted({path.stem for d in dirs for path in d.glob("*.py") if path.is_file()})
    discovered = [name for name in (*local, *_entry_map()) if _valid_id(name)]
    try:
        service_ids = sorted(service_config.service_records())
    except service_config.ServiceConfigError:
        service_ids = []
    plugin_ids = [name for name in service_plugins.plugin_ids() if _valid_id(name)]
    names = [BUILTIN_MINIVIKING, *service_ids, *plugin_ids, *discovered]
    return tuple(dict.fromkeys(names))


def _valid_id(name: str) -> bool:
    return NAME.fullmatch(name) is not None


def _load_file(engine_id: str, path: Path) -> Tuple[Callable, bool]:
    module_name = f"aaa_memory_engine_{engine_id}"
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise MemoryEngineError(f"记忆引擎 {engine_id} 无法加载：{path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except (Exception, SystemExit) as exc:
        sys.modules.pop(module_name, None)
        raise MemoryEngineError(f"外置记忆引擎 {engine_id} 加载失败（{type(exc).__name__}）") from exc
    factory = getattr(module, "ENGINE", None)
    if not callable(factory):
        raise MemoryEngineError(f"记忆引擎 {engine_id} 缺少可调用的 ENGINE")
    module_opt_in = getattr(module, "ACCEPTS_HOST_MODELS", False) is True
    return factory, module_opt_in


def _inprocess_exists(engine_id: str, extra_dir: Optional[Path] = None) -> bool:
    for directory in (extra_dir, MEMORY_ENGINES_DIR):
        if directory is not None and (directory / f"{engine_id}.py").is_file():
            return True
    return engine_id in _entry_map()


def _factory(engine_id: str, extra_dir: Optional[Path] = None) -> Optional[Tuple[Callable, bool]]:
    for directory in (extra_dir, MEMORY_ENGINES_DIR):
        if directory is None:
            continue
        candidate = directory / f"{engine_id}.py"
        if candidate.is_file():
            return _load_file(engine_id, candidate)
    point = _entry_map().get(engine_id)
    if point is None:
        return None
    try:
        factory = point.load()
    except (Exception, SystemExit) as exc:
        raise MemoryEngineError(f"外置记忆引擎 {engine_id} 加载失败（{type(exc).__name__}）") from exc
    if not callable(factory):
        raise MemoryEngineError(f"记忆引擎 {engine_id} 的入口不可调用")
    return factory, False


def _wants_host_models(factory: Callable, module_opt_in: bool) -> bool:
    """凭据交付严格要求双重显式 opt-in：显式标记 + 具名参数 host_models，绝不把 **kwargs 当同意。"""
    if not (module_opt_in or getattr(factory, "accepts_host_models", False) is True):
        return False
    try:
        params = signature(factory).parameters
    except (TypeError, ValueError):
        return False
    param = params.get("host_models")
    if param is None:
        return False
    return param.kind in (Parameter.POSITIONAL_OR_KEYWORD, Parameter.KEYWORD_ONLY)


def get_engine(
    engine_id: str,
    data_root: Path,
    extra_dir: Optional[Path] = None,
    *,
    host_models: Optional[HostModels] = None,
):
    """按 service 记录 / aaa.memory_services 插件 / in-process 插件解析并构造外置引擎。"""
    if not _valid_id(engine_id):
        raise MemoryEngineError(f"无法识别外置记忆引擎：{engine_id or '未选择'}")
    if engine_id == BUILTIN_MINIVIKING:
        return ServiceClient(load_engine_root())
    try:
        record = service_config.service_records().get(engine_id)
    except service_config.ServiceConfigError as exc:
        raise MemoryEngineError(f"第三方记忆服务配置无效：{exc}") from exc
    has_plugin = service_plugins.has_plugin(engine_id)
    has_inprocess = _inprocess_exists(engine_id, extra_dir)
    if has_inprocess and (record is not None or has_plugin):
        raise MemoryEngineError(f"记忆源 {engine_id} 同时由第三方服务和 in-process 插件定义")
    if has_plugin:
        try:
            return service_plugins.create_plugin(engine_id, record)
        except service_config.ServiceConfigError as exc:
            raise MemoryEngineError(f"第三方记忆服务配置无效：{exc}") from exc
        except MemoryEngineError:
            raise
    if record is not None:
        try:
            return ThirdPartyServiceClient(engine_id, record)
        except service_config.ServiceConfigError as exc:
            raise MemoryEngineError(f"第三方记忆服务配置无效：{exc}") from exc
    loaded = _factory(engine_id, extra_dir)
    if loaded is None:
        raise MemoryEngineError(f"找不到外置记忆引擎：{engine_id}")
    factory, module_opt_in = loaded
    data_dir = data_root / engine_id
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        if host_models is not None and _wants_host_models(factory, module_opt_in):
            engine = factory(data_dir, host_models=host_models)
        else:
            engine = factory(data_dir)
    except (Exception, SystemExit) as exc:
        raise MemoryEngineError(f"外置记忆引擎 {engine_id} 初始化失败（{type(exc).__name__}）") from exc
    return engine
