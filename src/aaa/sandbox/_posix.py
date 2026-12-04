"""POSIX 沙箱适配器共享的进程组执行与结果归类内部辅助。"""

import os
import signal
import subprocess
from pathlib import Path
from typing import Callable, Mapping, Optional, Sequence

from ..boundary.policy import MODE_FULL, SandboxPolicy
from .types import (
    SandboxProbe,
    SandboxResult,
    SandboxUnavailableError,
    denial_reason,
    is_write_denial_stderr,
)


def run_posix_subprocess(
    argv: Sequence[str],
    *,
    cwd: Path,
    env: Optional[Mapping[str, str]],
    stdin: Optional[bytes],
    timeout: Optional[float],
) -> tuple[int, bytes, bytes]:
    """在独立进程组中执行子进程，超时强杀整棵进程树。"""
    proc = subprocess.Popen(
        list(argv),
        cwd=str(cwd),
        env=dict(env) if env is not None else None,
        stdin=subprocess.PIPE if stdin is not None else None,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        stdout, stderr = proc.communicate(input=stdin, timeout=timeout)
        return proc.returncode, stdout or b"", stderr or b""
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.communicate()
        raise


def run_sandboxed_posix(
    *,
    probe_fn: Callable[[], SandboxProbe],
    wrap_fn: Callable[..., Sequence[str]],
    unavailable_stderr_fn: Callable[[str], bool],
    argv: Sequence[str],
    cwd: Path,
    policy: SandboxPolicy,
    env: Optional[Mapping[str, str]] = None,
    stdin: Optional[bytes] = None,
    timeout: Optional[float] = None,
) -> SandboxResult:
    """统一执行 POSIX 沙箱的探测、包装、子进程运行与终态归类。"""
    if policy.mode != MODE_FULL:
        status = probe_fn()
        if not status.available:
            return SandboxResult(status="unavailable", reason=status.reason)
    try:
        wrapped = wrap_fn(argv, cwd=cwd, policy=policy)
    except SandboxUnavailableError as exc:
        return SandboxResult(status="unavailable", reason=str(exc))
    try:
        rc, stdout, stderr = run_posix_subprocess(
            wrapped, cwd=cwd, env=env, stdin=stdin, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        return SandboxResult(status="failed", reason=f"timeout after {timeout}s")
    except OSError as exc:
        return SandboxResult(status="failed", reason=str(exc))

    if policy.mode != MODE_FULL and rc != 0:
        err_lower = stderr.decode("utf-8", errors="replace").lower()
        if unavailable_stderr_fn(err_lower):
            return SandboxResult(
                status="unavailable",
                exit_code=rc,
                stdout=stdout,
                stderr=stderr,
                reason=stderr.decode("utf-8", errors="replace").strip(),
            )
        if is_write_denial_stderr(stderr):
            return SandboxResult(
                status="denied",
                exit_code=rc,
                stdout=stdout,
                stderr=stderr,
                reason=denial_reason(policy, stderr),
            )
    return SandboxResult(status="ok", exit_code=rc, stdout=stdout, stderr=stderr)
