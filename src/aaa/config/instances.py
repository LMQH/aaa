"""Agent 管理：注册表、Main Agent 指针、标识规则、创建/编辑/删除与进程锁。

Agent 家目录在 `BASE_HOME_DIR/agent/agents/<标识>/`；共享注册表在
`BASE_HOME_DIR/agent/agents.json`，保存全部 Agent 元数据、编号计数和
`default`（当前 Main Agent）指针。所有 Agent 机制上平等，`main` 不再作为标识。
"""

from __future__ import annotations

import errno
import json
import os
import re
import shutil
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from functools import wraps
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Dict, Iterator, List, Optional

from . import paths

DEFAULT_AGENT_ID = "amaterasu"
DEFAULT_DISPLAY_NAME = "Amaterasu"
DEFAULT_ROLE_ID = "default"
RESERVED_IDS = frozenset({"main"})

_CUSTOM_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_NUMBER_ID = re.compile(r"^[1-9][0-9]*$")
_ANY_ID = re.compile(r"^(?:[a-z0-9][a-z0-9_-]{0,31}|[1-9][0-9]*)$")
_LOCK_NAME = ".agent.lock"


class InstanceError(ValueError):
    """Agent 管理错误，消息直接面向用户。"""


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


def agents_dir() -> Path:
    return Path(paths.AGENTS_DIR)


def registry_file() -> Path:
    return Path(paths.AGENTS_REGISTRY_FILE)


def current_instance_id() -> str:
    return str(paths.AGENT_ID)


def validate_custom_id(value: str) -> str:
    """校验用户自定义的 Agent 标识（英文小写；不能是 main、不能为纯数字）。"""
    text = str(value or "").strip()
    if not text:
        raise InstanceError("Agent 标识不能为空（留空可自动分配编号）")
    if text in RESERVED_IDS:
        raise InstanceError("main 不再作为 Agent 标识，请改用其他英文标识")
    if _NUMBER_ID.fullmatch(text):
        raise InstanceError("纯数字标识保留给系统自动编号，请换一个自定义标识")
    if not _CUSTOM_ID.fullmatch(text):
        raise InstanceError("Agent 标识只能使用小写字母、数字、连字符和下划线，以字母或数字开头，长度不超过 32")
    return text


def _validate_existing_id(agent_id: str) -> str:
    if not isinstance(agent_id, str) or not _ANY_ID.fullmatch(agent_id):
        if agent_id == "main":
            raise InstanceNotFoundError("main 不再作为 Agent 标识；请用不带参数的 aaa 打开当前 Main Agent")
        raise InstanceNotFoundError(f"Agent 标识无效：{agent_id!r}")
    return agent_id


def _initial_registry() -> Dict[str, Any]:
    return {
        "version": 1,
        "default": DEFAULT_AGENT_ID,
        "last_number": 0,
        "agents": {
            DEFAULT_AGENT_ID: {
                "display_name": DEFAULT_DISPLAY_NAME,
                "role": DEFAULT_ROLE_ID,
            }
        },
    }


def _load_registry() -> Optional[Dict[str, Any]]:
    path = registry_file()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or not isinstance(raw.get("agents"), dict):
        return None
    agents: Dict[str, Dict[str, str]] = {}
    for agent_id, meta in raw["agents"].items():
        if not isinstance(agent_id, str) or not _ANY_ID.fullmatch(agent_id) or not isinstance(meta, dict):
            continue
        display = str(meta.get("display_name") or "").strip()
        if not display:
            display = DEFAULT_DISPLAY_NAME if agent_id == DEFAULT_AGENT_ID else agent_id
        role = str(meta.get("role") or "").strip() or DEFAULT_ROLE_ID
        agents[agent_id] = {"display_name": display, "role": role}
    if not agents:
        return None
    default = raw.get("default")
    if not isinstance(default, str) or default not in agents:
        default = DEFAULT_AGENT_ID if DEFAULT_AGENT_ID in agents else sorted(agents)[0]
    try:
        last_number = max(0, int(raw.get("last_number") or 0))
    except (TypeError, ValueError):
        last_number = 0
    return {"version": 1, "default": default, "last_number": last_number, "agents": agents}


def _registry_write(func):
    @wraps(func)
    def locked_write(*args, **kwargs):
        with short_lock(registry_file().with_suffix(".lock")):
            return func(*args, **kwargs)
    return locked_write


def _write_registry(data: Dict[str, Any]) -> None:
    atomic_write(registry_file(), json.dumps(data, ensure_ascii=False, indent=2) + "\n")


@_registry_write
def ensure_default_agent() -> InstanceInfo:
    """确保注册表和初始默认 Agent `amaterasu` 存在；重复调用幂等。"""
    directory = agents_dir()
    data = _load_registry()
    if data is None:
        directory.mkdir(parents=True, exist_ok=True)
        (directory / DEFAULT_AGENT_ID).mkdir(parents=True, exist_ok=True)
        data = _initial_registry()
        _write_registry(data)
    else:
        (directory / data["default"]).mkdir(parents=True, exist_ok=True)
    return _info_for(data["default"], data)


def allocate_number(data: Dict[str, Any]) -> str:
    """分配下一个未被使用过的系统编号（删除不回收、不复用）。"""
    existing: List[int] = []
    for agent_id in data["agents"]:
        if _NUMBER_ID.fullmatch(agent_id):
            existing.append(int(agent_id))
    number = max([int(data.get("last_number") or 0), *existing], default=0) + 1
    data["last_number"] = number
    return str(number)


def _info_for(agent_id: str, data: Dict[str, Any]) -> InstanceInfo:
    meta = data["agents"].get(agent_id, {})
    display_name = str(meta.get("display_name") or "").strip()
    if not display_name:
        display_name = DEFAULT_DISPLAY_NAME if agent_id == DEFAULT_AGENT_ID else agent_id
    role = str(meta.get("role") or "").strip() or DEFAULT_ROLE_ID
    return InstanceInfo(
        agent_id,
        display_name,
        role,
        agents_dir() / agent_id,
        agent_id == data.get("default"),
    )


def default_agent_id() -> str:
    data = _load_registry()
    if data is not None:
        return str(data["default"])
    return DEFAULT_AGENT_ID


def list_instances() -> List[InstanceInfo]:
    data = _load_registry()
    if data is None:
        return [ensure_default_agent()]
    default = data["default"]
    names = [name for name in data["agents"] if name != default]
    names.sort(key=lambda name: (0, int(name)) if _NUMBER_ID.fullmatch(name) else (1, name))
    return [_info_for(name, data) for name in [default, *names]]


def get_instance(agent_id: str) -> InstanceInfo:
    agent_id = _validate_existing_id(agent_id)
    data = _load_registry()
    if data is None:
        if agent_id != DEFAULT_AGENT_ID:
            raise InstanceNotFoundError(f"Agent 不存在：{agent_id}")
        data = _initial_registry()
    if agent_id not in data["agents"]:
        raise InstanceNotFoundError(f"Agent 不存在：{agent_id}")
    return _info_for(agent_id, data)


@_registry_write
def create_instance(identifier: Optional[str], display_name: str, role: str = DEFAULT_ROLE_ID) -> InstanceInfo:
    display = str(display_name or "").strip()
    if not display:
        raise InstanceError("显示名不能为空")
    data = _load_registry()
    if data is None:
        data = _initial_registry()
        agents_dir().mkdir(parents=True, exist_ok=True)
        (agents_dir() / DEFAULT_AGENT_ID).mkdir(parents=True, exist_ok=True)
    raw = str(identifier or "").strip()
    if not raw:
        agent_id = allocate_number(data)
    else:
        agent_id = validate_custom_id(raw)
        if agent_id in data["agents"] or (agents_dir() / agent_id).exists():
            raise InstanceError(f"Agent 标识已存在：{agent_id}")
    role_id = str(role or "").strip() or DEFAULT_ROLE_ID
    root = agents_dir() / agent_id
    try:
        root.mkdir(parents=True, exist_ok=False)
    except FileExistsError as exc:
        raise InstanceError(f"Agent 标识已存在：{agent_id}") from exc
    data["agents"][agent_id] = {"display_name": display, "role": role_id}
    try:
        _write_registry(data)
    except Exception:
        shutil.rmtree(root, ignore_errors=True)
        raise
    return _info_for(agent_id, data)


@_registry_write
def update_instance(agent_id: str, *, display_name: Optional[str] = None,
                    role: Optional[str] = None) -> InstanceInfo:
    data = _load_registry()
    if data is None:
        data = _initial_registry()
        _write_registry(data)
    info = get_instance(agent_id)
    meta = data["agents"][info.id]
    if display_name is not None:
        display = str(display_name).strip()
        if not display:
            raise InstanceError("显示名不能为空")
        meta["display_name"] = display
    if role is not None:
        role_id = str(role).strip()
        if not role_id:
            raise InstanceError("身份角色不能为空")
        meta["role"] = role_id
    _write_registry(data)
    return _info_for(info.id, data)


@_registry_write
def set_default_agent(agent_id: str) -> InstanceInfo:
    """切换 Main Agent（默认入口）指针；仅影响下一次启动。"""
    data = _load_registry()
    if data is None:
        data = _initial_registry()
        _write_registry(data)
    info = get_instance(agent_id)
    data["default"] = info.id
    _write_registry(data)
    return _info_for(info.id, data)


@_registry_write
def delete_instance(agent_id: str) -> None:
    data = _load_registry()
    if data is None:
        data = _initial_registry()
        _write_registry(data)
    info = get_instance(agent_id)
    if info.id == data["default"]:
        raise InstanceError("当前 Main Agent 不能删除，请先把 Main Agent 切换到其他 Agent。")
    if info.id == current_instance_id():
        raise InstanceError("当前正在使用的 Agent 不能删除，请先退出后再操作。")
    if is_running(info.id):
        raise InstanceRunningError("该 Agent 正在运行，请先退出后再操作。")
    if info.root.exists():
        shutil.rmtree(info.root)
    del data["agents"][info.id]
    _write_registry(data)


# ---------------------------------------------------------------- 进程锁

try:  # pragma: no cover - 平台分支
    import fcntl as _fcntl
except ImportError:  # pragma: no cover
    _fcntl = None

try:  # pragma: no cover
    import msvcrt as _msvcrt
except ImportError:  # pragma: no cover
    _msvcrt = None


def _lock_path(agent_id: str) -> Path:
    return agents_dir() / agent_id / _LOCK_NAME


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


def acquire_lock(agent_id: str):
    """获取 Agent 独占进程锁；返回句柄，调用方负责 release_lock。"""
    info = get_instance(agent_id)
    info.root.mkdir(parents=True, exist_ok=True)
    path = _lock_path(agent_id)
    handle = open(path, "a+")
    try:
        _try_lock(handle, blocking=False)
    except OSError as exc:
        handle.close()
        raise InstanceRunningError("该 Agent 正在运行，请先退出后再操作。") from exc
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
def locked(agent_id: str) -> Iterator[object]:
    handle = acquire_lock(agent_id)
    try:
        yield handle
    finally:
        release_lock(handle)


def is_running(agent_id: str) -> bool:
    try:
        get_instance(agent_id)
    except InstanceError:
        return False
    directory = _session_lock_dir(agents_dir() / agent_id)
    return any(_is_locked(path) for path in (_lock_path(agent_id), *directory.glob("*.writer")))


def _is_locked(path: Path) -> bool:
    try:
        with path.open("r+") as handle:
            try:
                _try_lock(handle, blocking=False)
            except OSError:
                return True
            _unlock(handle)
            return False
    except FileNotFoundError:
        return False


_active_short_locks = threading.local()


@contextmanager
def short_lock(path: Path) -> Iterator[None]:
    """跨进程短事务锁。同一线程可重入，锁文件保持稳定。"""
    path = path.resolve()
    held = getattr(_active_short_locks, "paths", None)
    if held is None:
        held = _active_short_locks.paths = set()
    if path in held:
        yield
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+")
    try:
        _try_lock(handle, blocking=True)
    except BaseException:
        handle.close()
        raise
    held.add(path)
    try:
        yield
    finally:
        held.remove(path)
        release_lock(handle)


def atomic_write(path: Path, text: str, *, private: bool = False) -> None:
    """同目录独立暂存文件，关闭后再原子替换。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False)
    pending = Path(stream.name)
    try:
        with stream:
            stream.write(text)
        if private:
            os.chmod(pending, 0o600)
        elif path.exists():
            os.chmod(pending, path.stat().st_mode & 0o777)
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)


def _session_lock_dir(agent_home: Path) -> Path:
    db_path = (Path(agent_home) / "data" / "sessions.db").resolve()
    return db_path.with_name(db_path.name + ".writers")


def session_admission(agent_home: Path):
    return short_lock(_session_lock_dir(agent_home) / "admission.lock")


class SessionBusyError(InstanceError):
    pass


SESSION_BUSY_MESSAGE = "此对话正在另一个终端使用。请新建对话，或关闭另一终端后再试。"


def acquire_session_writer(agent_home: Path, full_session_id: str):
    """按真实数据路径与完整会话 ID 独占写入，竞争时返回 None。"""
    lock_name = sha256(full_session_id.encode("utf-8")).hexdigest() + ".writer"
    directory = _session_lock_dir(agent_home)
    with session_admission(agent_home):
        handle = (directory / lock_name).open("a+")
        try:
            _try_lock(handle, blocking=False)
        except OSError as exc:
            handle.close()
            if isinstance(exc, BlockingIOError) or exc.errno in (errno.EACCES, errno.EAGAIN):
                return None
            raise
    return handle


def acquire_initial_writer(agent_id: str, session_id: str):
    """与 Agent 删除互斥地取首个会话锁。后续切换始终至少持有一把。"""
    with short_lock(registry_file().with_suffix(".lock")):
        info = get_instance(agent_id)
        handle = acquire_session_writer(info.root, session_id)
    if handle is None:
        raise SessionBusyError(SESSION_BUSY_MESSAGE)
    return handle
