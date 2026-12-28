"""可中止的同步 HTTP 传输层：按运行作用域安全中断在途模型请求。

设计要点：
- 通过 `contextvars` 将 `CancelScope` 绑定到当前运行线程，不同会话/并发任务互不干扰。
- 通过 `httpcore.NetworkBackend` / `NetworkStream` 公开抽象，在每次 `read`/`write`/`start_tls`
  期间动态登记与摘除当前阻塞的底层 socket，天然兼容 HTTP keep-alive 连接复用与 TLS/代理隧道。
- 严格遵守跨线程 FD 安全不变量：`CancelScope.abort()` 仅对活跃 socket 调用
  `shutdown(SHUT_RDWR)` 唤醒阻塞 I/O，绝不跨线程 `close()`，FD 释放由原 worker 线程自行完成。
- 先按默认方式构造 `httpx.Client` 再对 `_transport` 与 `_mounts` 逐个安装包装，完整保留
  `HTTP_PROXY` / `HTTPS_PROXY` / `NO_PROXY` 与证书环境变量。
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import logging
import os
import select
import socket
import threading
import time
from typing import Any, Iterator, Optional

import httpcore
import httpx

logger = logging.getLogger(__name__)

_CURRENT_SCOPE: contextvars.ContextVar[Optional["CancelScope"]] = contextvars.ContextVar(
    "aaa_model_cancel_scope",
    default=None,
)


class CancelScope:
    """单次运行的模型请求取消作用域。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._aborted = False
        self._sockets: set[Any] = set()

    @property
    def aborted(self) -> bool:
        return self._aborted

    def register(self, sock: Any) -> None:
        """登记当前正在阻塞读写的 socket；若已取消则立即 shutdown 唤醒。"""
        if sock is None:
            return
        with self._lock:
            if self._aborted:
                _shutdown_socket(sock)
                return
            self._sockets.add(sock)

    def unregister(self, sock: Any) -> None:
        if sock is None:
            return
        with self._lock:
            self._sockets.discard(sock)

    def abort(self) -> None:
        """标记取消并对全部活跃 socket 执行 shutdown(SHUT_RDWR)（不 close FD）。"""
        with self._lock:
            self._aborted = True
            sockets = list(self._sockets)
        for sock in sockets:
            _shutdown_socket(sock)


def _shutdown_socket(sock: Any) -> None:
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def current_cancel_scope() -> Optional[CancelScope]:
    return _CURRENT_SCOPE.get()


def set_cancel_scope(scope: Optional[CancelScope]) -> contextvars.Token:
    return _CURRENT_SCOPE.set(scope)


def reset_cancel_scope(token: contextvars.Token) -> None:
    _CURRENT_SCOPE.reset(token)


@contextlib.contextmanager
def use_cancel_scope(scope: Optional[CancelScope]) -> Iterator[Optional[CancelScope]]:
    if scope is None:
        yield None
        return
    token = set_cancel_scope(scope)
    try:
        yield scope
    finally:
        reset_cancel_scope(token)


class _TrackedSyncStream(httpcore.NetworkStream):
    """在每次阻塞 I/O 前后动态登记/摘除底层 socket 的 NetworkStream 包装。"""

    def __init__(self, inner: httpcore.NetworkStream) -> None:
        self._inner = inner

    def _raw_socket(self) -> Any:
        try:
            return self._inner.get_extra_info("socket")
        except Exception:
            return None

    def _wait_readable_with_cancel(
        self,
        sock: Any,
        scope: CancelScope,
        timeout: Optional[float],
    ) -> None:
        """Windows Winsock 上跨线程 shutdown 不一定立刻唤醒阻塞 recv；用短切片 select 协作等待。"""
        if sock is None or timeout == 0:
            return
        pending = getattr(sock, "pending", None)
        if callable(pending):
            try:
                if pending() > 0:
                    return
            except OSError:
                return
        deadline = None if timeout is None else (time.monotonic() + float(timeout))
        while True:
            if scope.aborted:
                raise httpcore.ReadError("cancelled")
            step = 0.05
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise httpcore.ReadTimeout("timed out")
                step = min(step, remaining)
            try:
                readable, _, _ = select.select([sock], [], [], step)
            except OSError as exc:
                if scope.aborted:
                    raise httpcore.ReadError("cancelled") from exc
                return
            if readable:
                return

    def read(self, max_bytes: int, timeout: Optional[float] = None) -> bytes:
        scope = _CURRENT_SCOPE.get()
        if scope is not None and scope.aborted:
            raise httpcore.ReadError("cancelled")
        sock = self._raw_socket()
        if scope is not None:
            scope.register(sock)
        try:
            if scope is not None and os.name == "nt":
                self._wait_readable_with_cancel(sock, scope, timeout)
            return self._inner.read(max_bytes, timeout=timeout)
        finally:
            if scope is not None:
                scope.unregister(sock)

    def write(self, buffer: bytes, timeout: Optional[float] = None) -> None:
        scope = _CURRENT_SCOPE.get()
        if scope is not None and scope.aborted:
            raise httpcore.WriteError("cancelled")
        sock = self._raw_socket()
        if scope is not None:
            scope.register(sock)
        try:
            self._inner.write(buffer, timeout=timeout)
        finally:
            if scope is not None:
                scope.unregister(sock)

    def close(self) -> None:
        self._inner.close()

    def start_tls(
        self,
        ssl_context: Any,
        server_hostname: Optional[str] = None,
        timeout: Optional[float] = None,
    ) -> httpcore.NetworkStream:
        scope = _CURRENT_SCOPE.get()
        if scope is not None and scope.aborted:
            raise httpcore.ConnectError("cancelled")
        sock = self._raw_socket()
        if scope is not None:
            scope.register(sock)
        try:
            upgraded = self._inner.start_tls(
                ssl_context,
                server_hostname=server_hostname,
                timeout=timeout,
            )
            return _TrackedSyncStream(upgraded)
        finally:
            if scope is not None:
                scope.unregister(sock)

    def get_extra_info(self, info: str) -> Any:
        return self._inner.get_extra_info(info)


class _TrackedSyncBackend(httpcore.NetworkBackend):
    """把新建连接包装为 `_TrackedSyncStream` 的 NetworkBackend。"""

    def __init__(self, inner: httpcore.NetworkBackend) -> None:
        self._inner = inner

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: Optional[float] = None,
        local_address: Optional[str] = None,
        socket_options: Any = None,
    ) -> httpcore.NetworkStream:
        scope = _CURRENT_SCOPE.get()
        if scope is not None and scope.aborted:
            raise httpcore.ConnectError("cancelled")
        stream = self._inner.connect_tcp(
            host,
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )
        return _TrackedSyncStream(stream)

    def connect_unix_socket(
        self,
        path: str,
        timeout: Optional[float] = None,
        socket_options: Any = None,
    ) -> httpcore.NetworkStream:
        scope = _CURRENT_SCOPE.get()
        if scope is not None and scope.aborted:
            raise httpcore.ConnectError("cancelled")
        stream = self._inner.connect_unix_socket(
            path,
            timeout=timeout,
            socket_options=socket_options,
        )
        return _TrackedSyncStream(stream)

    def sleep(self, seconds: float) -> None:
        self._inner.sleep(seconds)


class _AbortableByteStream(httpx.SyncByteStream):
    """在流式读取期间感知取消作用域的 SyncByteStream 包装。"""

    def __init__(self, inner: httpx.SyncByteStream, scope: Optional[CancelScope]) -> None:
        self._inner = inner
        self._scope = scope

    def __iter__(self) -> Iterator[bytes]:
        scope = self._scope
        try:
            for chunk in self._inner:
                if scope is not None and scope.aborted:
                    raise KeyboardInterrupt("model stream cancelled")
                yield chunk
        except httpx.HTTPError:
            if scope is not None and scope.aborted:
                raise KeyboardInterrupt("model stream cancelled")
            raise

    def close(self) -> None:
        self._inner.close()


def _is_valid_tool_arguments(arguments: str) -> bool:
    if not arguments.strip():
        return False
    try:
        json.loads(arguments)
    except json.JSONDecodeError:
        return False
    return True


def sanitize_chat_completion_request(request: httpx.Request) -> httpx.Request:
    """出站兜底修复 /chat/completions 历史消息中残缺的 tool_calls.function.arguments。

    当模型输出因截断留下未闭合或空白 JSON 字符串时，后续回传历史可能被严格服务端
    （如本地推理引擎或代理网关）拒绝。仅在确实发现非法参数时才重建请求体；正常请求
    或任意解析异常一律原样返回原 request 对象，不重序列化字节，避免破坏 prompt cache。
    """
    try:
        if request.method.upper() != "POST":
            return request
        if not request.url.path.endswith("/chat/completions"):
            return request
        content_type = request.headers.get("content-type", "")
        if "application/json" not in content_type.lower():
            return request
        raw = request.content
        if not raw:
            return request
        payload = json.loads(raw.decode("utf-8"))
    except Exception:
        return request

    if not isinstance(payload, dict):
        return request
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return request

    repaired = 0
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        tool_calls = message.get("tool_calls")
        if not isinstance(tool_calls, list):
            continue
        for tc in tool_calls:
            if not isinstance(tc, dict):
                continue
            func = tc.get("function")
            if not isinstance(func, dict):
                continue
            arguments = func.get("arguments")
            if not isinstance(arguments, str):
                continue
            if _is_valid_tool_arguments(arguments):
                continue
            if not arguments.strip():
                func["arguments"] = "{}"
            else:
                func["arguments"] = json.dumps({"_malformed_arguments": arguments}, ensure_ascii=False)
            repaired += 1

    if repaired == 0:
        return request

    try:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = [
            (key, value)
            for key, value in request.headers.multi_items()
            if key.lower() != "content-length"
        ]
        rebuilt = httpx.Request(
            method=request.method,
            url=request.url,
            headers=headers,
            content=body,
            extensions=dict(request.extensions),
        )
    except Exception:
        return request

    logger.warning(
        "出站修复 %d 处残缺的 tool_calls.function.arguments（已包装为合法 JSON）",
        repaired,
    )
    return rebuilt


class _AbortableTransportWrapper(httpx.BaseTransport):
    """拦截已取消的请求与流异常，触发 Agno 原生 KeyboardInterrupt 取消收尾。"""

    def __init__(self, inner: httpx.BaseTransport) -> None:
        self._inner = inner
        _install_tracked_backend(inner)

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        scope = _CURRENT_SCOPE.get()
        if scope is not None and scope.aborted:
            raise KeyboardInterrupt("model request cancelled before send")
        request = sanitize_chat_completion_request(request)
        try:
            response = self._inner.handle_request(request)
        except httpx.HTTPError:
            if scope is not None and scope.aborted:
                raise KeyboardInterrupt("model request cancelled in flight")
            raise
        if scope is None:
            return response
        if scope.aborted:
            response.close()
            raise KeyboardInterrupt("model request cancelled after headers")
        return httpx.Response(
            status_code=response.status_code,
            headers=response.headers,
            stream=_AbortableByteStream(response.stream, scope),
            extensions=response.extensions,
        )

    def close(self) -> None:
        self._inner.close()


def _install_tracked_backend(transport: Any) -> None:
    """防御式向 httpcore 连接池挂载 `_TrackedSyncBackend`；结构不符时静默降级。"""
    try:
        pool = getattr(transport, "_pool", None)
        if pool is None:
            return
        backend = getattr(pool, "_network_backend", None)
        if backend is None or isinstance(backend, _TrackedSyncBackend):
            return
        pool._network_backend = _TrackedSyncBackend(backend)
    except Exception:
        logger.debug("failed to install tracked httpcore backend; falling back", exc_info=True)


def install_abortable_transport(client: httpx.Client) -> httpx.Client:
    """在已构造的 `httpx.Client` 上挂载可中止传输层，完整保留环境变量代理与证书配置。"""
    try:
        transport = getattr(client, "_transport", None)
        if transport is not None and not isinstance(transport, _AbortableTransportWrapper):
            client._transport = _AbortableTransportWrapper(transport)
        mounts = getattr(client, "_mounts", None)
        if isinstance(mounts, dict):
            for pattern, mounted in list(mounts.items()):
                if mounted is not None and not isinstance(mounted, _AbortableTransportWrapper):
                    mounts[pattern] = _AbortableTransportWrapper(mounted)
    except Exception:
        logger.debug("failed to install abortable transport; falling back", exc_info=True)
    return client


def build_http_timeout(timeout: Optional[Any]) -> Optional[httpx.Timeout]:
    """将单值读超时换算为分项 httpx.Timeout：连接 15s 快失败，读取按配置完整等待。"""
    if timeout is None:
        return None
    if isinstance(timeout, httpx.Timeout):
        return timeout
    read = max(0.1, float(timeout))
    return httpx.Timeout(
        read=read,
        connect=min(15.0, read),
        write=min(60.0, read),
        pool=min(30.0, read),
    )


def build_abortable_http_client(timeout: Optional[Any] = None) -> httpx.Client:
    """构造支持按 `CancelScope` 秒级中止的同步 `httpx.Client`。"""
    kwargs: dict[str, Any] = {}
    resolved_timeout = build_http_timeout(timeout)
    if resolved_timeout is not None:
        kwargs["timeout"] = resolved_timeout
    client = httpx.Client(**kwargs)
    return install_abortable_transport(client)
