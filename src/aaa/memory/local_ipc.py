"""与共享记忆引擎通信的本地 IPC：Unix socket / Windows named pipe。

POSIX 使用长度前缀 JSON 帧；Windows named pipe 使用 multiprocessing.connection
的字节流承载同一 JSON 消息。只监听本机用户可访问的端点，不开 TCP。
"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import socket
import struct
import threading
import time
from pathlib import Path
from typing import Any, Optional

_MAX_MESSAGE = 32 * 1024 * 1024


class IpcError(RuntimeError):
    """本地 IPC 连接或消息错误。"""


def endpoint_path(root: Path) -> Path:
    return Path(root).expanduser().resolve() / "run" / "engine.sock"


def pipe_name(root: Path) -> str:
    digest = hashlib.sha256(str(Path(root).expanduser().resolve()).encode("utf-8")).hexdigest()[:24]
    return rf"\\.\pipe\miniviking-{digest}"


def _ensure_run_dir(root: Path) -> Path:
    run = Path(root).expanduser().resolve() / "run"
    run.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(run, 0o700)
    except OSError:
        pass
    return run


class _SocketStream:
    def __init__(self, sock: socket.socket) -> None:
        self._sock = sock

    def read(self) -> dict[str, Any]:
        try:
            header = self._recv_exact(4)
            if not header:
                return {}
            (size,) = struct.unpack("!I", header)
            if size <= 0 or size > _MAX_MESSAGE:
                raise IpcError("本地 IPC 消息长度不合法")
            payload = self._recv_exact(size)
        except IpcError:
            raise
        except OSError as exc:
            raise IpcError("本地 IPC 读取失败") from exc
        try:
            data = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise IpcError("本地 IPC 消息不是合法 JSON") from exc
        if not isinstance(data, dict):
            raise IpcError("本地 IPC 消息必须是 JSON 对象")
        return data

    def write(self, message: dict[str, Any]) -> None:
        payload = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if len(payload) > _MAX_MESSAGE:
            raise IpcError("本地 IPC 消息过大")
        try:
            self._sock.sendall(struct.pack("!I", len(payload)) + payload)
        except OSError as exc:
            raise IpcError("本地 IPC 写入失败") from exc

    def _recv_exact(self, size: int) -> bytes:
        chunks: list[bytes] = []
        remaining = size
        while remaining > 0:
            chunk = self._sock.recv(remaining)
            if not chunk:
                if remaining == size:
                    return b""
                raise IpcError("本地 IPC 连接意外关闭")
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def close(self) -> None:
        try:
            self._sock.close()
        except OSError:
            pass


class _PipeStream:
    def __init__(self, conn: Any) -> None:
        self._conn = conn

    def read(self) -> dict[str, Any]:
        try:
            payload = self._conn.recv_bytes()
        except EOFError:
            return {}
        except Exception as exc:
            raise IpcError("本地 named pipe 读取失败") from exc
        try:
            data = json.loads(payload.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise IpcError("本地 IPC 消息不是合法 JSON") from exc
        if not isinstance(data, dict):
            raise IpcError("本地 IPC 消息必须是 JSON 对象")
        return data

    def write(self, message: dict[str, Any]) -> None:
        payload = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        try:
            self._conn.send_bytes(payload)
        except Exception as exc:
            raise IpcError("本地 named pipe 写入失败") from exc

    def close(self) -> None:
        try:
            self._conn.close()
        except Exception:
            pass


class LocalServer:
    """监听一个 engine root 的本地端点；每次 accept 返回一条连接。"""

    def __init__(self, root: Path) -> None:
        self.root = Path(root).expanduser().resolve()
        _ensure_run_dir(self.root)
        self._listener: Any = None
        self._socket: Optional[socket.socket] = None
        self._closed = False
        self._queue: Optional[queue.Queue] = None
        self._accept_thread: Optional[threading.Thread] = None
        if os.name == "nt":
            from multiprocessing.connection import Listener

            self._listener = Listener(pipe_name(self.root), family="AF_PIPE", authkey=None)
            self._queue = queue.Queue()
            self._accept_thread = threading.Thread(
                target=self._accept_loop, name="miniviking-accept", daemon=True,
            )
            self._accept_thread.start()
        else:
            path = endpoint_path(self.root)
            if path.exists() or path.is_symlink():
                try:
                    path.unlink()
                except OSError:
                    pass
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.bind(str(path))
            os.chmod(path, 0o600)
            sock.listen(16)
            sock.settimeout(0.5)
            self._socket = sock

    def _accept_loop(self) -> None:
        assert self._listener is not None and self._queue is not None
        while not self._closed:
            try:
                conn = self._listener.accept()
            except Exception:
                if self._closed:
                    break
                time.sleep(0.05)
                continue
            if self._closed:
                try:
                    conn.close()
                except Exception:
                    pass
                break
            self._queue.put(conn)

    def accept(self):
        if self._listener is not None:
            assert self._queue is not None
            try:
                conn = self._queue.get(timeout=0.5)
            except queue.Empty as exc:
                raise socket.timeout() from exc
            if conn is None or self._closed:
                raise OSError("本地服务已关闭")
            return _PipeStream(conn)
        assert self._socket is not None
        conn, _ = self._socket.accept()
        conn.settimeout(None)
        return _SocketStream(conn)

    def close(self) -> None:
        self._closed = True
        if self._listener is not None:
            if self._queue is not None:
                self._queue.put(None)
            try:
                self._listener.close()
            except Exception:
                pass
            if self._accept_thread is not None:
                self._accept_thread.join(timeout=1.0)
        if self._socket is not None:
            try:
                self._socket.close()
            except OSError:
                pass
            path = endpoint_path(self.root)
            try:
                path.unlink()
            except OSError:
                pass


def connect_endpoint(endpoint: str, timeout: float = 2.0):
    """按服务记录 endpoint 连接第三方本地 IPC 端点。

    支持 `unix:///absolute/path.sock` 与 `npipe://./pipe/<name>`。
    """
    from urllib.parse import urlparse

    parsed = urlparse(endpoint)
    scheme = parsed.scheme.lower()
    if scheme == "unix":
        if os.name == "nt":
            raise IpcError("Windows 不支持 unix socket endpoint")
        path = parsed.path
        if not path.startswith("/"):
            raise IpcError("unix endpoint 必须使用绝对路径")
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(timeout)
        try:
            sock.connect(path)
            sock.settimeout(None)
        except OSError as exc:
            sock.close()
            raise IpcError("无法连接 unix 记忆服务端点") from exc
        return _SocketStream(sock)
    if scheme == "npipe":
        if os.name != "nt":
            raise IpcError("当前平台不支持 npipe endpoint")
        prefix = "/pipe/"
        if parsed.netloc != "." or not parsed.path.startswith(prefix):
            raise IpcError("npipe endpoint 必须是 npipe://./pipe/<name>")
        name = parsed.path[len(prefix):]
        if not name or "/" in name:
            raise IpcError("npipe endpoint 名称不合法")
        from multiprocessing.connection import Client

        try:
            conn = Client(rf"\\.\pipe\{name}", family="AF_PIPE", authkey=None)
        except Exception as exc:
            raise IpcError("无法连接命名管道记忆服务端点") from exc
        return _PipeStream(conn)
    raise IpcError("不支持的本地 IPC endpoint")


def connect(root: Path, timeout: float = 2.0):
    """连接已有引擎；失败抛 IpcError。"""
    root = Path(root).expanduser().resolve()
    if os.name == "nt":
        from multiprocessing.connection import Client

        try:
            conn = Client(pipe_name(root), family="AF_PIPE", authkey=None)
        except Exception as exc:
            raise IpcError("无法连接 miniviking named pipe") from exc
        return _PipeStream(conn)
    path = endpoint_path(root)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(str(path))
        sock.settimeout(None)
    except OSError as exc:
        sock.close()
        raise IpcError("无法连接 miniviking 引擎") from exc
    return _SocketStream(sock)


class EngineLock:
    """同一个 engine root 同一时刻只允许一个活跃引擎实例。"""

    def __init__(self, root: Path) -> None:
        self.root = Path(root).expanduser().resolve()
        self.path = _ensure_run_dir(self.root) / "engine.lock"
        self._fd: Optional[int] = None

    def acquire(self) -> bool:
        fd = os.open(str(self.path), os.O_CREAT | os.O_RDWR, 0o600)
        if os.name == "nt":
            import msvcrt

            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            except OSError:
                os.close(fd)
                return False
        else:
            import fcntl

            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                os.close(fd)
                return False
        try:
            os.ftruncate(fd, 0)
            os.write(fd, f"{os.getpid()}\n".encode("ascii"))
        except OSError:
            pass
        self._fd = fd
        return True

    def release(self) -> None:
        if self._fd is None:
            return
        fd, self._fd = self._fd, None
        if os.name == "nt":
            import msvcrt

            try:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
        else:
            import fcntl

            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        try:
            os.close(fd)
        except OSError:
            pass

    def __enter__(self) -> "EngineLock":
        if not self.acquire():
            raise IpcError("该 engine root 已有活跃的 miniviking 实例")
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()


def wait_for_engine(root: Path, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + max(float(timeout), 0.0)
    last: Optional[Exception] = None
    while time.monotonic() < deadline:
        try:
            stream = connect(root, timeout=0.5)
            try:
                stream.write({"jsonrpc": "2.0", "id": 0, "method": "handshake", "params": {}})
                response = stream.read()
                if response.get("result", {}).get("protocol"):
                    return
            finally:
                stream.close()
        except Exception as exc:
            last = exc
        time.sleep(0.1)
    raise IpcError(f"等待 miniviking 引擎启动超时：{last}")
