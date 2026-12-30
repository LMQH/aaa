"""aaa 侧共享 miniviking 客户端：本地 IPC、JSON-RPC 与按需拉起。"""

from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional, Sequence

from .local_ipc import IpcError, connect, wait_for_engine
from .protocol import (
    MemoryEngineError,
    MemoryEntry,
    MemoryIdentity,
    MemoryTool,
    Observation,
    RecallQuery,
)


def _identity_dict(identity: MemoryIdentity) -> dict:
    return {
        "user_id": identity.user_id,
        "agent_id": identity.agent_id,
        "session_id": identity.session_id,
        "run_id": identity.run_id,
        "account_id": getattr(identity, "account_id", "default"),
    }


_CONTROL_RE = re.compile(
    r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))|[\x00-\x08\x0b-\x1f\x7f-\x9f]"
)
_BIDI_RE = re.compile(r"[\u202a-\u202e\u2066-\u2069]")


def _sanitize_reason(text: str) -> str:
    cleaned = re.sub(r"[\r\n\t]+", " ", str(text or ""))
    cleaned = _BIDI_RE.sub("", _CONTROL_RE.sub("", cleaned)).strip()
    cleaned = re.sub(r"(?i)(https?://)[^/\s@]+@", r"\1[REDACTED]@", cleaned)
    cleaned = re.sub(r"(?i)([?&](?:api[_-]?)?key=)[^&\s\"'#;]+", r"\1[REDACTED]", cleaned)
    cleaned = re.sub(
        r"(?i)\b(?:sk-[\w-]{6,}|AIza[\w-]{12,}|gh[pousr]_[\w-]+|xox[baprs]-[\w-]+)",
        "[REDACTED]",
        cleaned,
    )
    cleaned = re.sub(
        r"""(?ix)((?:bearer|basic)\s+|(?:[\w-]*(?:api[_-]?key|password|token|secret)|authorization)["']?\s*
            (?:[:=]\s*|\s+)(?:(?:bearer|basic)\s+)?["']?)[^\s"',;&}]+""",
        r"\1[REDACTED]",
        cleaned,
    )
    return cleaned


def parse_distill_status(raw: Any) -> tuple[str, str]:
    """解析引擎 status 返回的实际蒸馏状态：('已启用'|'机械摘要'|'未知', 脱敏原因)。"""
    if not isinstance(raw, dict):
        return "未知", ""
    code = ""
    reason = ""
    distill = raw.get("distill")
    if isinstance(distill, dict):
        code = str(distill.get("status") or "").strip().lower()
        reason = str(distill.get("reason") or "").strip()
    if not code:
        code = str(raw.get("distill_status") or "").strip().lower()
    if not reason:
        reason = str(raw.get("distill_reason") or "").strip()
    reason = _sanitize_reason(reason)
    if code in ("enabled", "llm", "active", "已启用"):
        return "已启用", reason
    if code in ("mechanical", "degraded", "fallback", "机械摘要"):
        return "机械摘要", reason
    return "未知", reason


def _entry_dict(entry: MemoryEntry) -> dict:
    return {
        "memory": entry.memory,
        "memory_id": entry.memory_id,
        "topics": list(entry.topics or ()),
        "updated_at": entry.updated_at,
        "score": entry.score,
    }


class ServiceClient:
    """实现 aaa 外置记忆引擎协议，通过本地共享服务访问 miniviking。"""

    def __init__(self, engine_root: Path, *, auto_start: bool = True) -> None:
        self.engine_root = Path(engine_root).expanduser().resolve()
        self.auto_start = auto_start
        self._lock = threading.RLock()
        self._stream: Any = None
        self._process: Optional[subprocess.Popen] = None

    def _spawn(self) -> None:
        cmd = [
            sys.executable, "-m", "miniviking", "serve",
            "--engine-root", str(self.engine_root),
        ]
        env = dict(os.environ)
        package_root = Path(__file__).resolve().parents[2]
        existing = [item for item in str(env.get("PYTHONPATH") or "").split(os.pathsep) if item]
        env["PYTHONPATH"] = os.pathsep.join(
            dict.fromkeys([str(package_root), *existing])
        )
        if self._process is not None:
            try:
                self._process.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
            self._process = None
        try:
            self._process = subprocess.Popen(
                cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL, start_new_session=True, env=env,
            )
        except OSError as exc:
            raise MemoryEngineError(f"无法启动 miniviking 引擎：{type(exc).__name__}") from exc

    def _connect(self) -> None:
        deadline = time.monotonic() + 5.0
        while True:
            try:
                stream = connect(self.engine_root, timeout=1.0)
            except IpcError:
                if not self.auto_start:
                    raise MemoryEngineError("miniviking 引擎未运行")
                self._spawn()
                try:
                    wait_for_engine(self.engine_root, timeout=15.0)
                except IpcError as exc:
                    raise MemoryEngineError(str(exc)) from exc
                try:
                    stream = connect(self.engine_root, timeout=1.0)
                except IpcError as exc:
                    raise MemoryEngineError("无法连接 miniviking 引擎") from exc
            try:
                stream.write({"jsonrpc": "2.0", "id": 0, "method": "handshake", "params": {}})
                response = stream.read()
            except IpcError:
                stream.close()
                if time.monotonic() < deadline:
                    time.sleep(0.05)
                    continue
                raise
            result = response.get("result") if isinstance(response, dict) else None
            if isinstance(result, dict) and result.get("protocol"):
                self._stream = stream
                return
            stream.close()
            error = response.get("error") if isinstance(response, dict) else None
            if time.monotonic() < deadline:
                time.sleep(0.05)
                continue
            raise IpcError(f"miniviking 握手失败：{error or '无结果'}")

    def _call(self, method: str, params: Optional[dict] = None) -> Any:
        with self._lock:
            last: Optional[Exception] = None
            for attempt in range(2):
                try:
                    if self._stream is None:
                        self._connect()
                    self._stream.write({
                        "jsonrpc": "2.0", "id": 1, "method": method, "params": params or {},
                    })
                    response = self._stream.read()
                    if not response:
                        raise IpcError("miniviking 连接已关闭")
                    if isinstance(response.get("error"), dict):
                        raise MemoryEngineError(str(response["error"].get("message") or "RPC 失败"))
                    return response.get("result")
                except (IpcError, OSError) as exc:
                    last = exc
                    self._disconnect()
                    if attempt == 0:
                        continue
                    raise MemoryEngineError(f"miniviking IPC 失败：{exc}") from exc
                except MemoryEngineError:
                    raise
            raise MemoryEngineError(f"miniviking IPC 失败：{last}")

    def _disconnect(self) -> None:
        if self._stream is not None:
            try:
                self._stream.close()
            except Exception:
                pass
            self._stream = None

    # ---- MemoryEngine 协议 ----------------------------------------------

    def recall(self, query: RecallQuery) -> Sequence[MemoryEntry]:
        result = self._call("recall", {
            "query": {
                "text": query.text,
                "identity": _identity_dict(query.identity),
                "limit": query.limit,
            },
        })
        return tuple(
            MemoryEntry(
                memory=str(item.get("memory") or ""),
                memory_id=str(item.get("memory_id") or ""),
                topics=tuple(item.get("topics") or ()),
                updated_at=item.get("updated_at"),
                score=item.get("score"),
            )
            for item in (result or ())
        )

    def observe(self, observation: Observation) -> None:
        self._call("observe", {
            "observation": {
                "query": observation.query,
                "answer": observation.answer,
                "identity": _identity_dict(observation.identity),
            },
        })

    def read(self, identity: MemoryIdentity, *, limit: int, page: int):
        result = self._call("read", {
            "identity": _identity_dict(identity), "limit": limit, "page": page,
        })
        if result is None:
            return None
        entries = tuple(
            MemoryEntry(
                memory=str(item.get("memory") or ""),
                memory_id=str(item.get("memory_id") or ""),
                topics=tuple(item.get("topics") or ()),
                updated_at=item.get("updated_at"),
                score=item.get("score"),
            )
            for item in (result.get("entries") or ())
        )
        return entries, int(result.get("total") or 0)

    def tools(self) -> Sequence[MemoryTool]:
        result = self._call("tools")
        return tuple(
            MemoryTool(
                name=str(item.get("name") or ""),
                description=str(item.get("description") or ""),
                parameters=item.get("parameters"),
                read_only=bool(item.get("read_only", False)),
                requires_confirmation=bool(item.get("requires_confirmation", False)),
            )
            for item in (result or ())
        )

    def call_tool(
        self, name: str, arguments: Optional[dict], identity: MemoryIdentity,
    ) -> str:
        result = self._call("call_tool", {
            "name": name, "arguments": dict(arguments or {}),
            "identity": _identity_dict(identity),
        })
        return "" if result is None else str(result)

    def prompt_block(self) -> str:
        result = self._call("prompt_block")
        return str(result or "")

    def config_specs(self) -> tuple:
        result = self._call("config_specs")
        return tuple(result or ())

    def apply_config(self, values: dict) -> str:
        result = self._call("apply_config", {"values": dict(values)})
        return "" if result is None else str(result)

    def remember_user(
        self, identity: MemoryIdentity, *, title: str, content: str,
        tags: Sequence[str] = (), keywords: Sequence[str] = (), importance: float = 0.5,
        source_type: str = "user_statement", scope: str = "global",
        memory_type: str = "preference",
    ) -> str:
        return str(self._call("remember_user", {
            "identity": _identity_dict(identity),
            "title": title, "content": content,
            "tags": list(tags), "keywords": list(keywords), "importance": importance,
            "source_type": source_type, "scope": scope, "memory_type": memory_type,
        }) or "")

    def delete_agent(self, identity: MemoryIdentity) -> str:
        return str(self._call("delete_agent", {"identity": _identity_dict(identity)}) or "")

    def access_get(self, account: str, user: str, agent: str) -> dict:
        return dict(self._call("access_get", {"account": account, "user": user, "agent": agent}) or {})

    def access_set(
        self, account: str, user: str, agent: str, *,
        read: Optional[bool] = None, contribute: Optional[bool] = None,
    ) -> dict:
        return dict(self._call("access_set", {
            "account": account, "user": user, "agent": agent,
            "read": read, "contribute": contribute,
        }) or {})

    def status(self) -> dict:
        return dict(self._call("status") or {})

    def cognition_list(self, account: str, user: str) -> list[dict]:
        return list(self._call("cognition_list", {"account": account, "user": user}) or ())

    def cognition_delete(self, account: str, user: str, uri: str) -> str:
        return str(self._call("cognition_delete", {
            "account": account, "user": user, "uri": uri,
        }) or "")

    def cognition_update(self, account: str, user: str, uri: str, content: str) -> str:
        return str(self._call("cognition_update", {
            "account": account, "user": user, "uri": uri, "content": content,
        }) or "")

    def cognition_resolve(self, account: str, user: str, uri: str, action: str) -> str:
        return str(self._call("cognition_resolve", {
            "account": account, "user": user, "uri": uri, "action": action,
        }) or "")

    def cognition_export(self, account: str, user: str, path: str) -> str:
        return str(self._call("cognition_export", {
            "account": account, "user": user, "path": path,
        }) or "")

    def cognition_import(self, account: str, user: str, path: str) -> str:
        return str(self._call("cognition_import", {
            "account": account, "user": user, "path": path,
        }) or "")

    def promote(self, identity: MemoryIdentity, uri: str) -> str:
        return str(self._call("promote", {
            "identity": _identity_dict(identity), "uri": uri,
        }) or "")

    def block_list(self) -> list[str]:
        return list(self._call("block_list") or ())

    def block_add(self, term: str) -> list[str]:
        return list(self._call("block_add", {"term": term}) or ())

    def block_remove(self, term: str) -> list[str]:
        return list(self._call("block_remove", {"term": term}) or ())

    def shutdown(self) -> None:
        with self._lock:
            self._call("shutdown")
            self._disconnect()
            proc, self._process = self._process, None
            if proc is not None:
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    try:
                        proc.terminate()
                    except OSError:
                        pass

    def close(self) -> None:
        """只断开本客户端连接，不停止共享引擎。"""
        with self._lock:
            self._disconnect()
