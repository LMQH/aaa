"""子进程等待、受管前台执行与协作式取消：超时/取消都终止整棵进程树并回收管道。"""

from __future__ import annotations

import locale
import os
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence, Tuple, Union

from .types import SandboxResult

CANCEL_POLL_SECONDS = 0.05
_TERM_GRACE_SECONDS = 0.2
_CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
_TRUNCATED_MARKER = b"\n[output truncated]"


def default_output_encoding() -> str:
    """返回当前平台子进程输出解码使用的默认区域编码。"""
    return locale.getencoding() if hasattr(locale, "getencoding") else locale.getpreferredencoding(False)


def decode_output(data: bytes, encoding: Optional[str] = None) -> str:
    """将子进程原始字节输出按指定编码（默认区域编码）容错解码为文本。"""
    if not data:
        return ""
    enc = encoding or default_output_encoding()
    return data.decode(enc, errors="replace")


def _truncate_bytes(data: bytes, max_output_bytes: Optional[int]) -> bytes:
    if max_output_bytes is None or max_output_bytes < 0 or len(data) <= max_output_bytes:
        return data
    return data[:max_output_bytes] + _TRUNCATED_MARKER


def kill_process_tree(
    process: subprocess.Popen,
    *,
    grace_seconds: float = _TERM_GRACE_SECONDS,
) -> None:
    """终止子进程及其整个后代进程树（跨平台统一实现）。

    - POSIX：向进程组先发 SIGTERM，短宽限后再发 SIGKILL。
    - Windows：使用 `taskkill /PID <pid> /T /F` 清理整棵进程树，失败时兜底 `process.kill()`。
    """
    if os.name == "nt":
        pid = getattr(process, "pid", None)
        killed = False
        if pid is not None:
            try:
                res = subprocess.run(
                    ["taskkill", "/PID", str(pid), "/T", "/F"],
                    capture_output=True,
                    timeout=10,
                    creationflags=_CREATE_NO_WINDOW,
                )
                killed = getattr(res, "returncode", 1) == 0
            except (OSError, subprocess.SubprocessError):
                killed = False
        if not killed:
            try:
                if process.poll() is None:
                    process.kill()
            except OSError:
                pass
        return

    try:
        pgid = os.getpgid(process.pid)
    except (ProcessLookupError, OSError):
        pgid = process.pid

    if pgid == os.getpgrp():
        try:
            process.terminate()
        except OSError:
            return
        if grace_seconds > 0:
            deadline = time.monotonic() + grace_seconds
            while process.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
        if process.poll() is None:
            try:
                process.kill()
            except OSError:
                pass
        return

    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        return
    if grace_seconds > 0:
        deadline = time.monotonic() + grace_seconds
        while process.poll() is None and time.monotonic() < deadline:
            time.sleep(0.01)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def communicate_with_cancel(
    process: subprocess.Popen,
    *,
    timeout: Optional[float],
    cancel_check: Optional[Callable[[], bool]] = None,
    kill: Callable[[subprocess.Popen], None],
    poll_interval: float = CANCEL_POLL_SECONDS,
    input: Any = None,
) -> Tuple[Any, Any, Optional[str]]:
    """等待进程结束；返回 `(stdout, stderr, state)`，state 为 None / "cancelled" / "timeout"。

    取消检查在独立守护线程中按短间隔轮询，避免 `communicate(timeout=...)` 阻塞期间
    收不到用户的停止请求；命中时调用 `kill` 终止子进程树，主线程随后回收管道和退出码。
    取消与超时同时发生时以 cancelled 为先。
    """
    cancelled = threading.Event()
    done = threading.Event()
    watcher: Optional[threading.Thread] = None

    if cancel_check is not None:
        def watch() -> None:
            while not done.wait(poll_interval):
                try:
                    if not cancel_check():
                        continue
                except Exception:
                    return
                if process.poll() is None:
                    cancelled.set()
                    try:
                        kill(process)
                    except Exception:
                        pass
                return

        watcher = threading.Thread(target=watch, name="aaa-cancel-watch", daemon=True)
        watcher.start()

    try:
        try:
            stdout, stderr = process.communicate(input=input, timeout=timeout)
        except subprocess.TimeoutExpired:
            if cancelled.is_set():
                stdout, stderr = process.communicate()
                return stdout, stderr, "cancelled"
            try:
                kill(process)
            except Exception:
                pass
            stdout, stderr = process.communicate()
            return stdout, stderr, "cancelled" if cancelled.is_set() else "timeout"
        return stdout, stderr, "cancelled" if cancelled.is_set() else None
    finally:
        done.set()
        if watcher is not None:
            watcher.join(timeout=1.0)


def run_managed_subprocess(
    argv: Sequence[str],
    *,
    cwd: Optional[Union[Path, str]] = None,
    timeout: Optional[float] = None,
    max_output_bytes: Optional[int] = None,
    cancel_check: Optional[Callable[[], bool]] = None,
    stdin_data: Optional[bytes] = None,
    env: Optional[Mapping[str, str]] = None,
) -> SandboxResult:
    """跨平台受管前台子进程执行原语：独立进程组、协作取消、超时树杀与字节上限。"""
    if cancel_check is not None:
        try:
            if cancel_check():
                return SandboxResult(status="cancelled", reason="cancelled by user")
        except Exception:
            pass

    cmd = list(argv)
    if not cmd:
        return SandboxResult(status="failed", reason="empty command")

    platform_args: dict[str, Any] = (
        {"creationflags": _CREATE_NEW_PROCESS_GROUP | _CREATE_NO_WINDOW}
        if os.name == "nt"
        else {"start_new_session": True}
    )
    try:
        proc = subprocess.Popen(
            cmd,
            cwd=str(cwd) if cwd is not None else None,
            env=dict(env) if env is not None else None,
            stdin=subprocess.PIPE if stdin_data is not None else None,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            **platform_args,
        )
    except (OSError, ValueError) as exc:
        return SandboxResult(status="failed", reason=str(exc))

    stdout, stderr, state = communicate_with_cancel(
        proc,
        timeout=timeout,
        cancel_check=cancel_check,
        kill=kill_process_tree,
        input=stdin_data,
    )
    stdout_bytes = _truncate_bytes(stdout or b"", max_output_bytes)
    stderr_bytes = _truncate_bytes(stderr or b"", max_output_bytes)

    if state == "cancelled":
        return SandboxResult(
            status="cancelled",
            exit_code=proc.returncode,
            stdout=stdout_bytes,
            stderr=stderr_bytes,
            reason="cancelled by user",
        )
    if state == "timeout":
        return SandboxResult(
            status="failed",
            exit_code=proc.returncode,
            stdout=stdout_bytes,
            stderr=stderr_bytes,
            reason=f"timeout after {timeout}s",
        )
    return SandboxResult(
        status="ok",
        exit_code=proc.returncode,
        stdout=stdout_bytes,
        stderr=stderr_bytes,
    )
