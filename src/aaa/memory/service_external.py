"""第三方服务化记忆引擎的通用客户端：本机 IPC 与 HTTP(S) JSON-RPC。"""

from __future__ import annotations

import json
import ssl
import threading
import urllib.error
import urllib.request
from typing import Any, Dict, Mapping, Optional, Sequence
from urllib.parse import urlparse

from .local_ipc import IpcError, connect_endpoint
from .protocol import (
    MemoryEngineError,
    MemoryEntry,
    MemoryIdentity,
    MemoryTool,
    Observation,
    RecallQuery,
)
from .service_config import validate_service_record

PROTOCOL_NAME = "aaa-memory-service"
PROTOCOL_VERSION = 1
DEFAULT_TIMEOUT = 30.0
HANDSHAKE_TIMEOUT = 5.0
MAX_RESPONSE_BYTES = 32 * 1024 * 1024
CLIENT_CAPABILITIES = [
    "recall", "observe", "read", "tools", "call_tool", "prompt_block",
    "config_specs", "apply_config", "health", "status",
]


class ServiceProtocolError(MemoryEngineError):
    """服务返回的 JSON-RPC 错误。"""

    def __init__(self, code: int, message: str, data: Optional[dict] = None) -> None:
        super().__init__(message)
        self.code = int(code)
        self.message = str(message)
        self.data = data or {}

    @property
    def retryable(self) -> bool:
        return self.data.get("retryable") is True


class ServiceTransportError(MemoryEngineError):
    """连接、HTTP 或传输层失败。"""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _sanitize(message: str, token: str = "") -> str:
    text = str(message or "").replace("\x00", " ")
    if token:
        text = text.replace(token, "***")
    return text[:500]


def _client_version() -> str:
    try:
        from importlib.metadata import version
        return version("amaterasu-agno-agent")
    except Exception:
        return "unknown"


def _identity_dict(identity: MemoryIdentity, *, account_id: str) -> Dict[str, Any]:
    return {
        "account_id": account_id,
        "user_id": identity.user_id,
        "agent_id": identity.agent_id,
        "session_id": identity.session_id,
        "run_id": identity.run_id,
    }


def _entry_from_dict(item: Any) -> MemoryEntry:
    if not isinstance(item, dict):
        raise ServiceProtocolError(-32603, "服务返回的 MemoryEntry 不是对象", {"category": "internal"})
    topics = item.get("topics") or ()
    if not isinstance(topics, (list, tuple)):
        raise ServiceProtocolError(-32603, "服务返回的 topics 不是数组", {"category": "internal"})
    score = item.get("score")
    if score is not None and not isinstance(score, (int, float)):
        raise ServiceProtocolError(-32603, "服务返回的 score 不是数字", {"category": "internal"})
    return MemoryEntry(
        memory=str(item.get("memory") or ""),
        memory_id=str(item.get("memory_id") or ""),
        topics=tuple(str(x) for x in topics),
        updated_at=item.get("updated_at"),
        score=score,
    )


def _error_from_response(obj: Any, *, status: Optional[int] = None, token: str = "") -> ServiceProtocolError:
    if isinstance(obj, dict):
        err = obj.get("error")
        if isinstance(err, dict):
            code = err.get("code")
            data = err.get("data") if isinstance(err.get("data"), dict) else {}
            try:
                code_int = int(code)
            except (TypeError, ValueError):
                code_int = -32603
            return ServiceProtocolError(
                code_int, _sanitize(str(err.get("message") or "服务错误"), token), data,
            )
    status_map = {
        400: (-32600, "invalid_request"),
        401: (-32012, "auth"),
        403: (-32013, "permission"),
        413: (-32019, "validation"),
        429: (-32018, "rate_limit"),
        503: (-32016, "unavailable"),
    }
    code, category = status_map.get(status or 0, (-32603, "internal"))
    return ServiceProtocolError(code, f"服务请求失败（HTTP {status}）" if status else "服务返回非法响应", {
        "category": category, "retryable": code in (-32016, -32018),
    })


class ThirdPartyServiceClient:
    """实现现有 MemoryEngine 协议的第三方服务客户端。"""

    def __init__(
        self,
        service_id: str,
        record: Mapping[str, Any],
        *,
        timeout: float = DEFAULT_TIMEOUT,
        handshake_timeout: float = HANDSHAKE_TIMEOUT,
    ) -> None:
        self.service_id = service_id
        self.record = validate_service_record(service_id, record, require_endpoint=True)
        self.endpoint = str(self.record["endpoint"])
        self.scheme = urlparse(self.endpoint).scheme.lower()
        self.auth = str(self.record.get("auth") or "none")
        self.token = str(self.record.get("token") or "")
        self.account_id = str(self.record.get("account_id") or "default")
        self.insecure_http = bool(self.record.get("insecure_http", False))
        self.timeout = float(timeout)
        self.handshake_timeout = float(handshake_timeout)
        self._stream: Any = None
        self._lock = threading.RLock()
        self._next_id = 1
        self.capabilities: frozenset[str] = frozenset()
        self.server: Dict[str, Any] = {}
        self.limits: Dict[str, Any] = {}
        if self.scheme in ("unix", "npipe"):
            self._connect_local()
        try:
            self._handshake()
        except Exception:
            self.close()
            raise

    # ---- transport -------------------------------------------------------

    def _connect_local(self) -> None:
        try:
            self._stream = connect_endpoint(self.endpoint, timeout=min(self.handshake_timeout, 3.0))
        except IpcError as exc:
            raise ServiceTransportError(_sanitize(str(exc), self.token)) from exc

    def _local_rpc(self, method: str, params: Dict[str, Any]) -> Any:
        with self._lock:
            if self._stream is None:
                self._connect_local()
            req_id = self._next_id
            self._next_id += 1
            try:
                self._stream.write({
                    "jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {},
                })
                response = self._stream.read()
            except Exception as exc:
                self.close()
                raise ServiceTransportError(_sanitize(f"本地服务连接失败：{type(exc).__name__}", self.token)) from exc
            if not isinstance(response, dict) or not response:
                self.close()
                raise ServiceTransportError("本地服务连接已关闭")
            if isinstance(response.get("error"), dict):
                raise _error_from_response(response, token=self.token)
            return response.get("result")

    def _http_url(self) -> str:
        parsed = urlparse(self.endpoint)
        path = parsed.path.rstrip("/")
        if not path.endswith("/v1/rpc"):
            path = (path + "/v1/rpc") if path else "/v1/rpc"
        return parsed._replace(path=path, params="", query="", fragment="").geturl()

    def _http_rpc(self, method: str, params: Dict[str, Any], timeout: float) -> Any:
        req_id = self._next_id
        self._next_id += 1
        body = json.dumps(
            {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params or {}},
            ensure_ascii=False, separators=(",", ":"),
        ).encode("utf-8")
        headers = {
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
        }
        if self.auth == "bearer" and self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        request = urllib.request.Request(self._http_url(), data=body, headers=headers, method="POST")
        handlers: list[Any] = [urllib.request.HTTPHandler(), _NoRedirect()]
        if self.scheme == "https":
            handlers.append(urllib.request.HTTPSHandler(context=ssl.create_default_context()))
        opener = urllib.request.build_opener(*handlers)
        try:
            with opener.open(request, timeout=timeout) as response:
                status = getattr(response, "status", None) or response.getcode()
                raw = response.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as exc:
            status = exc.code
            try:
                raw = exc.read(MAX_RESPONSE_BYTES + 1)
            except Exception:
                raw = b""
            try:
                payload = json.loads(raw.decode("utf-8")) if raw else None
            except (UnicodeDecodeError, json.JSONDecodeError):
                payload = None
            raise _error_from_response(payload, status=status, token=self.token) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise ServiceTransportError(_sanitize(f"服务连接失败：{type(exc).__name__}", self.token)) from None
        if status in (301, 302, 303, 307, 308):
            raise ServiceTransportError("服务返回重定向，已拒绝跟随")
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ServiceProtocolError(-32019, "服务响应过大", {"category": "validation", "retryable": False})
        if status != 200:
            try:
                payload = json.loads(raw.decode("utf-8")) if raw else None
            except (UnicodeDecodeError, json.JSONDecodeError):
                payload = None
            raise _error_from_response(payload, status=status, token=self.token)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise ServiceProtocolError(-32700, "服务返回非法 JSON", {"category": "protocol"}) from None
        if not isinstance(payload, dict):
            raise ServiceProtocolError(-32600, "服务返回的 JSON-RPC 响应不是对象", {"category": "protocol"})
        if isinstance(payload.get("error"), dict):
            raise _error_from_response(payload, token=self.token)
        return payload.get("result")

    def _rpc(self, method: str, params: Optional[Dict[str, Any]] = None, *, retry: bool = False) -> Any:
        params = params or {}
        timeout = self.handshake_timeout if method == "handshake" else self.timeout
        last: Optional[Exception] = None
        attempts = 2 if retry else 1
        for attempt in range(attempts):
            try:
                if self.scheme in ("unix", "npipe"):
                    return self._local_rpc(method, params)
                return self._http_rpc(method, params, timeout)
            except ServiceProtocolError as exc:
                if attempt + 1 < attempts and exc.retryable:
                    last = exc
                    continue
                raise
            except ServiceTransportError as exc:
                if attempt + 1 < attempts:
                    last = exc
                    continue
                raise
        raise ServiceTransportError(_sanitize(str(last or "服务调用失败"), self.token))

    # ---- handshake -------------------------------------------------------

    def _shared_resources(self) -> Dict[str, Any]:
        if self.scheme not in ("unix", "npipe"):
            return {}
        try:
            from .engine_config import load_engine_root
            models = load_engine_root() / "models"
        except Exception:
            return {}
        return {"models_dir": str(models)}

    def _handshake(self) -> None:
        result = self._rpc("handshake", {
            "protocol": PROTOCOL_NAME,
            "protocol_version": PROTOCOL_VERSION,
            "client": {"name": "aaa", "version": _client_version()},
            "capabilities": list(CLIENT_CAPABILITIES),
            "shared_resources": self._shared_resources(),
        }, retry=True)
        if not isinstance(result, dict):
            raise MemoryEngineError("服务握手响应格式错误")
        if result.get("protocol") != PROTOCOL_NAME:
            raise MemoryEngineError("服务协议标识不兼容")
        if result.get("protocol_version") != PROTOCOL_VERSION:
            raise MemoryEngineError("服务协议版本不兼容")
        caps = result.get("capabilities")
        if not isinstance(caps, list) or not all(isinstance(x, str) for x in caps):
            raise MemoryEngineError("服务握手缺少 capabilities")
        capset = frozenset(caps)
        if "recall" not in capset:
            raise MemoryEngineError("服务未声明必需能力 recall")
        if "tools" in capset and "call_tool" not in capset:
            raise MemoryEngineError("服务声明 tools 但缺少 call_tool")
        if "apply_config" in capset and "config_specs" not in capset:
            raise MemoryEngineError("服务声明 apply_config 但缺少 config_specs")
        self.capabilities = capset
        server = result.get("server")
        self.server = dict(server) if isinstance(server, dict) else {}
        limits = result.get("limits")
        self.limits = dict(limits) if isinstance(limits, dict) else {}
        if isinstance(limits, dict) and isinstance(limits.get("max_request_bytes"), int):
            if limits["max_request_bytes"] <= 0:
                raise MemoryEngineError("服务握手返回非法 max_request_bytes")

    # ---- MemoryEngine protocol ------------------------------------------

    def recall(self, query: RecallQuery) -> Sequence[MemoryEntry]:
        result = self._rpc("recall", {
            "query": {
                "text": query.text,
                "identity": _identity_dict(query.identity, account_id=self.account_id),
                "limit": int(query.limit),
            },
        }, retry=True)
        if not isinstance(result, list):
            raise ServiceProtocolError(-32603, "recall 结果不是数组", {"category": "internal"})
        return tuple(_entry_from_dict(item) for item in result)

    def observe(self, observation: Observation) -> None:
        if "observe" not in self.capabilities:
            return
        obs: Dict[str, Any] = {
            "query": observation.query,
            "answer": observation.answer,
            "identity": _identity_dict(observation.identity, account_id=self.account_id),
        }
        if observation.identity.run_id:
            obs["idempotency_key"] = observation.identity.run_id
        self._rpc("observe", {"observation": obs}, retry=bool(observation.identity.run_id))

    def read(self, identity: MemoryIdentity, *, limit: int, page: int):
        if "read" not in self.capabilities:
            return None
        result = self._rpc("read", {
            "identity": _identity_dict(identity, account_id=self.account_id),
            "limit": int(limit),
            "page": int(page),
        }, retry=True)
        if result is None:
            return None
        if not isinstance(result, dict) or not isinstance(result.get("entries"), list):
            raise ServiceProtocolError(-32603, "read 结果格式错误", {"category": "internal"})
        entries = tuple(_entry_from_dict(item) for item in result["entries"])
        total = result.get("total", 0)
        if not isinstance(total, int) or total < 0:
            raise ServiceProtocolError(-32603, "read 结果 total 非法", {"category": "internal"})
        return entries, total

    def tools(self) -> Sequence[MemoryTool]:
        if "tools" not in self.capabilities:
            return ()
        result = self._rpc("tools", {})
        if not isinstance(result, list):
            raise ServiceProtocolError(-32603, "tools 结果不是数组", {"category": "internal"})
        tools: list[MemoryTool] = []
        for item in result:
            if not isinstance(item, dict):
                raise ServiceProtocolError(-32603, "工具声明不是对象", {"category": "internal"})
            parameters = item.get("parameters")
            tools.append(MemoryTool(
                name=str(item.get("name") or ""),
                description=str(item.get("description") or ""),
                parameters=parameters if isinstance(parameters, dict) else None,
                read_only=bool(item.get("read_only", False)),
                requires_confirmation=bool(item.get("requires_confirmation", False)),
            ))
        return tuple(tools)

    def call_tool(self, name: str, arguments: Optional[Dict[str, Any]], identity: MemoryIdentity) -> str:
        if "call_tool" not in self.capabilities:
            raise ServiceProtocolError(-32011, "服务不支持工具调用", {"category": "unsupported"})
        result = self._rpc("call_tool", {
            "name": name,
            "arguments": dict(arguments or {}),
            "identity": _identity_dict(identity, account_id=self.account_id),
        })
        return "" if result is None else str(result)

    def prompt_block(self) -> str:
        if "prompt_block" not in self.capabilities:
            return ""
        result = self._rpc("prompt_block", {})
        return "" if result is None else str(result)

    def config_specs(self) -> tuple:
        if "config_specs" not in self.capabilities:
            return ()
        result = self._rpc("config_specs", {})
        if not isinstance(result, list):
            raise ServiceProtocolError(-32603, "config_specs 结果不是数组", {"category": "internal"})
        return tuple(result)

    def apply_config(self, values: Dict[str, Any]) -> str:
        if "apply_config" not in self.capabilities:
            return "Error: 当前服务不支持配置修改"
        result = self._rpc("apply_config", {"values": dict(values)})
        return "" if result is None else str(result)

    def health(self) -> Optional[Dict[str, Any]]:
        if "health" not in self.capabilities:
            return None
        result = self._rpc("health", {}, retry=True)
        return result if isinstance(result, dict) else None

    def status(self) -> Optional[Dict[str, Any]]:
        if "status" not in self.capabilities:
            return None
        result = self._rpc("status", {}, retry=True)
        return result if isinstance(result, dict) else None

    def close(self) -> None:
        with self._lock:
            if self._stream is not None:
                try:
                    self._stream.close()
                except Exception:
                    pass
                self._stream = None
