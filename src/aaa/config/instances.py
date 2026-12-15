"""Agent 实例管理：主实例 main + 分实例的发现、创建、编辑、删除与进程锁。

元数据落在各实例家目录的 `instance.json`（显示名、主身份角色）；分实例目录在
`BASE_HOME_DIR/instances/<标识>/`。主实例 `main` 直接使用全局根并承接既有数据。
系统分配的编号标识仅保留给自动分配，删除后不重排、不复用。
"""

from __future__ import annotations

import json
import re
import shutil
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, List, Optional

from . import paths

MAIN_ID = "main"
DEFAULT_DISPLAY_NAME = "Amaterasu"
DEFAULT_ROLE_ID = "default"

_CUSTOM_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_NUMBER_ID = re.compile(r"^[1-9][0-9]*$")
_ANY_ID = re.compile(r"^(?:main|[a-z0-9][a-z0-9_-]{0,31}|[1-9][0-9]*)$")
_META_NAME = "instance.json"
_COUNTER_NAME = ".number_counter"
_LOCK_NAME = ".instance.lock"


class InstanceError(ValueError):
    """实例管理错误，消息直接面向用户。"""


class InstanceNotFoundError(InstanceError):
    pass


class InstanceRunningError(InstanceError):
    pass


@dataclass(frozen=True)
class InstanceInfo:
    id: str
    display_name: str
    role: str
    root: Path
    is_main: bool = False


def base_home() -> Path:
    return Path(paths.BASE_HOME_DIR)


def instances_dir() -> Path:
    return Path(paths.INSTANCES_DIR)


def current_instance_id() -> str:
    return str(paths.AGENT_ID)


def _meta_path(instance_id: str) -> Path:
    if instance_id == MAIN_ID:
        return base_home() / _META_NAME
    return instances_dir() / instance_id / _META_NAME


def _read_meta(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_meta(path: Path, meta: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)


def validate_custom_id(value: str) -> str:
    """校验用户自定义的实例标识（不能是 main、不能为纯数字、不能重复由调用方再查）。"""
    text = str(value or "").strip()
    if not text:
        raise InstanceError("实例标识不能为空（留空可自动分配编号）")
    if text == MAIN_ID:
        raise InstanceError("main 保留给主实例，不能使用")
    if _NUMBER_ID.fullmatch(text):
        raise InstanceError("纯数字标识保留给系统自动编号，请换一个自定义标识")
    if not _CUSTOM_ID.fullmatch(text):
        raise InstanceError("实例标识只能使用小写字母、数字、连字符和下划线，以字母或数字开头，长度不超过 32")
    return text


def _validate_existing_id(instance_id: str) -> str:
    if not isinstance(instance_id, str) or not _ANY_ID.fullmatch(instance_id):
        raise InstanceNotFoundError(f"实例标识无效：{instance_id!r}")
    return instance_id


def _read_last_number() -> int:
    path = instances_dir() / _COUNTER_NAME
    try:
        return max(0, int(path.read_text(encoding="utf-8").strip() or "0"))
    except (OSError, ValueError):
        return 0


def _write_last_number(value: int) -> None:
    directory = instances_dir()
    directory.mkdir(parents=True, exist_ok=True)
    temp = directory / (_COUNTER_NAME + ".tmp")
    temp.write_text(f"{value}\n", encoding="utf-8")
    temp.replace(directory / _COUNTER_NAME)


def allocate_number() -> str:
    """分配下一个未被使用过的系统编号（删除不回收、不复用）。"""
    directory = instances_dir()
    existing: List[int] = []
    if directory.is_dir():
        for child in directory.iterdir():
            if child.is_dir() and _NUMBER_ID.fullmatch(child.name):
                existing.append(int(child.name))
    number = max([_read_last_number(), *existing], default=0) + 1
    _write_last_number(number)
    return str(number)


def _info_for(instance_id: str) -> InstanceInfo:
    is_main = instance_id == MAIN_ID
    root = base_home() if is_main else instances_dir() / instance_id
    meta = _read_meta(_meta_path(instance_id))
    display_name = str(meta.get("display_name") or "").strip()
    if not display_name:
        display_name = DEFAULT_DISPLAY_NAME if is_main else instance_id
    role = str(meta.get("role") or "").strip() or DEFAULT_ROLE_ID
    return InstanceInfo(instance_id, display_name, role, root, is_main)


def list_instances() -> List[InstanceInfo]:
    items: List[InstanceInfo] = [_info_for(MAIN_ID)]
    directory = instances_dir()
    if directory.is_dir():
        names: List[str] = []
        for child in directory.iterdir():
            if not child.is_dir() or not _ANY_ID.fullmatch(child.name) or child.name == MAIN_ID:
                continue
            names.append(child.name)
        names.sort(key=lambda name: (0, int(name)) if _NUMBER_ID.fullmatch(name) else (1, name))
        items.extend(_info_for(name) for name in names)
    return items


def get_instance(instance_id: str) -> InstanceInfo:
    instance_id = _validate_existing_id(instance_id)
    if instance_id == MAIN_ID:
        return _info_for(MAIN_ID)
    root = instances_dir() / instance_id
    if not root.is_dir():
        raise InstanceNotFoundError(f"实例不存在：{instance_id}")
    return _info_for(instance_id)


def create_instance(identifier: Optional[str], display_name: str, role: str = DEFAULT_ROLE_ID) -> InstanceInfo:
    display = str(display_name or "").strip()
    if not display:
        raise InstanceError("显示名不能为空")
    raw = str(identifier or "").strip()
    if not raw:
        instance_id = allocate_number()
    else:
        instance_id = validate_custom_id(raw)
        if instance_id == MAIN_ID:
            raise InstanceError("main 保留给主实例，不能新建")
        if (instances_dir() / instance_id).exists():
            raise InstanceError(f"实例标识已存在：{instance_id}")
    role_id = str(role or "").strip() or DEFAULT_ROLE_ID
    root = instances_dir() / instance_id
    try:
        root.mkdir(parents=True, exist_ok=False)
    except FileExistsError as exc:
        raise InstanceError(f"实例标识已存在：{instance_id}") from exc
    _write_meta(root / _META_NAME, {"display_name": display, "role": role_id})
    return InstanceInfo(instance_id, display, role_id, root, False)


def update_instance(instance_id: str, *, display_name: Optional[str] = None,
                    role: Optional[str] = None) -> InstanceInfo:
    current = get_instance(instance_id)
    meta = _read_meta(_meta_path(instance_id))
    if display_name is not None:
        display = str(display_name).strip()
        if not display:
            raise InstanceError("显示名不能为空")
        meta["display_name"] = display
    if role is not None:
        role_id = str(role).strip()
        if not role_id:
            raise InstanceError("主身份角色不能为空")
        meta["role"] = role_id
    _write_meta(_meta_path(instance_id), meta)
    return _info_for(current.id)


def delete_instance(instance_id: str) -> None:
    instance_id = _validate_existing_id(instance_id)
    if instance_id == MAIN_ID:
        raise InstanceError("main 是主实例，不能删除。")
    info = get_instance(instance_id)
    if is_running(instance_id):
        raise InstanceRunningError("该实例正在运行，请先退出后再操作。")
    shutil.rmtree(info.root)


# ---------------------------------------------------------------- 进程锁

try:  # pragma: no cover - 平台分支
    import fcntl as _fcntl
except ImportError:  # pragma: no cover
    _fcntl = None

try:  # pragma: no cover
    import msvcrt as _msvcrt
except ImportError:  # pragma: no cover
    _msvcrt = None


def _lock_path(instance_id: str) -> Path:
    root = base_home() if instance_id == MAIN_ID else instances_dir() / instance_id
    return root / _LOCK_NAME


def _try_lock(handle, *, blocking: bool) -> None:
    if _fcntl is not None:
        flags = _fcntl.LOCK_EX if blocking else (_fcntl.LOCK_EX | _fcntl.LOCK_NB)
        _fcntl.flock(handle.fileno(), flags)
        return
    if _msvcrt is not None:  # pragma: no cover - Windows
        handle.seek(0)
        if not handle.read(1):
            handle.write("0")
            handle.flush()
        handle.seek(0)
        mode = _msvcrt.LK_LOCK if blocking else _msvcrt.LK_NBLCK
        _msvcrt.locking(handle.fileno(), mode, 1)
        return
    # 没有平台锁时退化为独占创建（能拦住并发启动，异常退出需手动清理）。
    marker = Path(str(handle.name) + ".exclusive")
    try:
        marker.open("x").close()
    except FileExistsError as exc:
        raise OSError("lock busy") from exc


def _unlock(handle) -> None:
    if _fcntl is not None:
        try:
            _fcntl.flock(handle.fileno(), _fcntl.LOCK_UN)
        except OSError:
            pass
    elif _msvcrt is not None:  # pragma: no cover - Windows
        try:
            handle.seek(0)
            _msvcrt.locking(handle.fileno(), _msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
    else:
        marker = Path(str(handle.name) + ".exclusive")
        try:
            marker.unlink()
        except OSError:
            pass


def acquire_lock(instance_id: str):
    """获取实例独占进程锁；返回句柄，调用方负责 release_lock。"""
    info = get_instance(instance_id)
    info.root.mkdir(parents=True, exist_ok=True)
    path = _lock_path(instance_id)
    handle = open(path, "a+")
    try:
        _try_lock(handle, blocking=False)
    except OSError as exc:
        handle.close()
        raise InstanceRunningError("该实例正在运行，请先退出后再操作。") from exc
    return handle


def release_lock(handle) -> None:
    if handle is None:
        return
    _unlock(handle)
    try:
        handle.close()
    except OSError:
        pass


@contextmanager
def locked(instance_id: str) -> Iterator[object]:
    handle = acquire_lock(instance_id)
    try:
        yield handle
    finally:
        release_lock(handle)


def is_running(instance_id: str) -> bool:
    if instance_id != MAIN_ID:
        try:
            get_instance(instance_id)
        except InstanceError:
            return False
    path = _lock_path(instance_id)
    if not path.exists():
        return False
    try:
        handle = open(path, "r+")
    except OSError:
        return False
    try:
        _try_lock(handle, blocking=False)
    except OSError:
        handle.close()
        return True
    _unlock(handle)
    handle.close()
    return False
