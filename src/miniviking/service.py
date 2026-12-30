"""miniviking 本地共享服务：JSON-RPC 2.0 over UDS / named pipe。"""

from __future__ import annotations

import logging
import signal
import socket
import threading
import time
from pathlib import Path
from typing import Any, Optional

from aaa.memory.local_ipc import EngineLock, IpcError, LocalServer
from aaa.memory.protocol import (
    MemoryEntry,
    MemoryIdentity,
    MemoryTool,
    Observation,
    RecallQuery,
)

from .engine import Engine

logger = logging.getLogger("aaa.memory.miniviking")

PROTOCOL = "miniviking-jsonrpc-v1"
PROTOCOL_VERSION = 1
CAPABILITIES = (
    "recall", "observe", "read", "tools", "call_tool", "prompt_block",
    "config_specs", "apply_config", "status", "remember_user", "delete_agent",
    "access_get", "access_set", "cognition_list", "cognition_delete",
    "cognition_update", "cognition_resolve", "cognition_export",
    "cognition_import", "promote", "block_list", "block_add", "block_remove",
    "shutdown",
)


class EngineAlreadyRunning(IpcError):
    pass


def _identity_dict(identity: MemoryIdentity) -> dict:
    return {
        "user_id": identity.user_id,
        "agent_id": identity.agent_id,
        "session_id": identity.session_id,
        "run_id": identity.run_id,
        "account_id": getattr(identity, "account_id", "default"),
    }


def _identity(data: Optional[dict]) -> MemoryIdentity:
    data = data or {}
    return MemoryIdentity(
        user_id=str(data.get("user_id") or "default"),
        agent_id=str(data.get("agent_id") or "aaa-main"),
        session_id=data.get("session_id"),
        run_id=data.get("run_id"),
        account_id=str(data.get("account_id") or "default"),
    )


def _entry_dict(entry: MemoryEntry) -> dict:
    return {
        "memory": entry.memory,
        "memory_id": entry.memory_id,
        "topics": list(entry.topics or ()),
        "updated_at": entry.updated_at,
        "score": entry.score,
    }


def _entry(data: dict) -> MemoryEntry:
    return MemoryEntry(
        memory=str(data.get("memory") or ""),
        memory_id=str(data.get("memory_id") or ""),
        topics=tuple(data.get("topics") or ()),
        updated_at=data.get("updated_at"),
        score=data.get("score"),
    )


def _tool_dict(tool: MemoryTool) -> dict:
    return {
        "name": tool.name,
        "description": tool.description,
        "parameters": tool.parameters,
        "read_only": tool.read_only,
        "requires_confirmation": tool.requires_confirmation,
    }


def _tool(data: dict) -> MemoryTool:
    return MemoryTool(
        name=str(data.get("name") or ""),
        description=str(data.get("description") or ""),
        parameters=data.get("parameters"),
        read_only=bool(data.get("read_only", False)),
        requires_confirmation=bool(data.get("requires_confirmation", False)),
    )


class EngineService:
    """持有一个 Engine 的共享服务实例。"""

    def __init__(self, root: Path, *, idle_timeout: float = 300.0) -> None:
        self.root = Path(root).expanduser().resolve()
        self.idle_timeout = max(float(idle_timeout), 0.0)
        self._lock = EngineLock(self.root)
        if not self._lock.acquire():
            raise EngineAlreadyRunning("该 engine root 已有活跃的 miniviking 实例")
        try:
            self.engine = Engine(self.root)
        except Exception:
            self._lock.release()
            raise
        try:
            self.server = LocalServer(self.root)
        except Exception:
            try:
                self.engine.close()
            finally:
                self._lock.release()
            raise
        self._rpc_lock = threading.RLock()
        self._stop = threading.Event()
        self._active = 0
        self._active_lock = threading.Lock()
        self._streams: set = set()
        self._last_activity = time.monotonic()

    def close(self) -> None:
        self._stop.set()
        try:
            self.server.close()
        except Exception:
            pass
        with self._active_lock:
            streams = list(self._streams)
        for stream in streams:
            try:
                stream.close()
            except Exception:
                pass
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            with self._active_lock:
                if not self._active:
                    break
            time.sleep(0.02)
        try:
            self.engine.close()
        finally:
            self._lock.release()

    def _dispatch(self, method: str, params: dict) -> Any:
        with self._rpc_lock:
            self._last_activity = time.monotonic()
            if method == "handshake":
                return {
                    "protocol": PROTOCOL,
                    "version": PROTOCOL_VERSION,
                    "capabilities": list(CAPABILITIES),
                    "engine_root": str(self.root),
                }
            if method == "status":
                info = {
                    "protocol": PROTOCOL,
                    "version": PROTOCOL_VERSION,
                    "engine_root": str(self.root),
                    "pid": __import__("os").getpid(),
                }
                status_fn = getattr(self.engine, "status", None)
                if callable(status_fn):
                    detail = status_fn()
                    if isinstance(detail, dict):
                        info.update(detail)
                return info
            if method == "recall":
                raw = params.get("query") or {}
                query = RecallQuery(
                    text=str(raw.get("text") or ""),
                    identity=_identity(raw.get("identity")),
                    limit=int(raw.get("limit") or 5),
                )
                return [_entry_dict(item) for item in self.engine.recall(query)]
            if method == "observe":
                obs = params.get("observation") or {}
                self.engine.observe(Observation(
                    query=str(obs.get("query") or ""),
                    answer=str(obs.get("answer") or ""),
                    identity=_identity(obs.get("identity")),
                ))
                return None
            if method == "read":
                result = self.engine.read(
                    _identity(params.get("identity")),
                    limit=int(params.get("limit") or 10),
                    page=int(params.get("page") or 1),
                )
                if result is None:
                    return None
                entries, total = result
                return {"entries": [_entry_dict(item) for item in entries], "total": int(total)}
            if method == "tools":
                return [_tool_dict(item) for item in (self.engine.tools() or ())]
            if method == "call_tool":
                return self.engine.call_tool(
                    str(params.get("name") or ""),
                    dict(params.get("arguments") or {}),
                    _identity(params.get("identity")),
                )
            if method == "prompt_block":
                return self.engine.prompt_block()
            if method == "config_specs":
                return list(self.engine.config_specs() or ())
            if method == "apply_config":
                self.engine.apply_config(dict(params.get("values") or {}))
                return None
            if method == "remember_user":
                return self.engine.remember_user(
                    _identity(params.get("identity")),
                    title=str(params.get("title") or ""),
                    content=str(params.get("content") or ""),
                    tags=tuple(params.get("tags") or ()),
                    keywords=tuple(params.get("keywords") or ()),
                    importance=float(params.get("importance") or 0.5),
                    source_type=str(params.get("source_type") or "user_statement"),
                    scope=str(params.get("scope") or "global"),
                    memory_type=str(params.get("memory_type") or "preference"),
                )
            if method == "delete_agent":
                return self.engine.delete_agent(_identity(params.get("identity")))
            if method == "access_get":
                return self.engine.user_cognition_access(
                    str(params.get("account") or "default"),
                    str(params.get("user") or "default"),
                    str(params.get("agent") or ""),
                )
            if method == "access_set":
                return self.engine.set_user_cognition_access(
                    str(params.get("account") or "default"),
                    str(params.get("user") or "default"),
                    str(params.get("agent") or ""),
                    read=params.get("read"),
                    contribute=params.get("contribute"),
                )
            if method == "cognition_list":
                return self.engine.list_user_cognition(
                    str(params.get("account") or "default"),
                    str(params.get("user") or "default"),
                )
            if method == "cognition_delete":
                return self.engine.delete_user_cognition(
                    str(params.get("account") or "default"),
                    str(params.get("user") or "default"),
                    str(params.get("uri") or ""),
                )
            if method == "cognition_update":
                return self.engine.update_user_cognition(
                    str(params.get("account") or "default"),
                    str(params.get("user") or "default"),
                    str(params.get("uri") or ""),
                    str(params.get("content") or ""),
                )
            if method == "cognition_resolve":
                return self.engine.resolve_user_cognition(
                    str(params.get("account") or "default"),
                    str(params.get("user") or "default"),
                    str(params.get("uri") or ""),
                    str(params.get("action") or ""),
                )
            if method == "cognition_export":
                return self.engine.export_user_cognition(
                    str(params.get("account") or "default"),
                    str(params.get("user") or "default"),
                    str(params.get("path") or ""),
                )
            if method == "cognition_import":
                return self.engine.import_user_cognition(
                    str(params.get("account") or "default"),
                    str(params.get("user") or "default"),
                    str(params.get("path") or ""),
                )
            if method == "promote":
                return self.engine.promote_to_user_cognition(
                    _identity(params.get("identity")), str(params.get("uri") or ""),
                )
            if method == "block_list":
                return self.engine.block_list()
            if method == "block_add":
                return self.engine.block_add(str(params.get("term") or ""))
            if method == "block_remove":
                return self.engine.block_remove(str(params.get("term") or ""))
            if method == "shutdown":
                return None
            raise ValueError(f"未知方法：{method}")

    def _handle_connection(self, stream) -> None:
        try:
            while not self._stop.is_set():
                try:
                    message = stream.read()
                except Exception:
                    return
                if not message:
                    return
                req_id = message.get("id")
                method = str(message.get("method") or "")
                params = message.get("params") if isinstance(message.get("params"), dict) else {}
                try:
                    result = self._dispatch(method, params)
                    response = {"jsonrpc": "2.0", "id": req_id, "result": result}
                except Exception as exc:
                    logger.warning("miniviking RPC 失败（%s）：%s", method, type(exc).__name__)
                    response = {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "error": {"code": -32000, "message": f"{type(exc).__name__}: {exc}"},
                    }
                try:
                    stream.write(response)
                except Exception:
                    return
                if method == "shutdown":
                    self._stop.set()
                    return
        finally:
            try:
                stream.close()
            except Exception:
                pass
            with self._active_lock:
                self._streams.discard(stream)
                self._active = max(self._active - 1, 0)

    def serve_forever(self) -> None:
        try:
            while not self._stop.is_set():
                try:
                    stream = self.server.accept()
                except (socket.timeout, TimeoutError):
                    self._maybe_idle_exit()
                    continue
                except OSError:
                    if self._stop.is_set():
                        break
                    raise
                with self._active_lock:
                    self._active += 1
                    self._streams.add(stream)
                thread = threading.Thread(
                    target=self._handle_connection, args=(stream,),
                    name="miniviking-rpc", daemon=True,
                )
                thread.start()
                self._maybe_idle_exit()
        finally:
            self.close()

    def _maybe_idle_exit(self) -> None:
        if self.idle_timeout <= 0 or self._stop.is_set():
            return
        with self._active_lock:
            active = self._active
        if active:
            return
        if time.monotonic() - self._last_activity < self.idle_timeout:
            return
        if not self.engine.tasks.is_idle():
            return
        self._stop.set()


def run_server(root: Path, *, idle_timeout: float = 300.0) -> int:
    service = EngineService(root, idle_timeout=idle_timeout)

    def _stop(_signum, _frame):
        service._stop.set()

    try:
        signal.signal(signal.SIGTERM, _stop)
        signal.signal(signal.SIGINT, _stop)
    except (ValueError, OSError):
        pass
    service.serve_forever()
    return 0
