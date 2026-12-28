"""POSIX 沙箱适配器共享的进程组执行与结果归类内部辅助。"""

import subprocess
from pathlib import Path
from typing import Callable, Mapping, Optional, Sequence

from ..boundary.policy import MODE_FULL, SandboxPolicy
from ._process import run_managed_subprocess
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
    cancel_check: Optional[Callable[[], bool]] = None,
) -> tuple[int, bytes, bytes, Optional[str]]:
    """在独立进程组中执行子进程；返回 `(rc, stdout, stderr, state)`，超时或取消终止整棵进程树。"""
    res = run_managed_subprocess(
        argv,
        cwd=cwd,
        env=env,
        stdin_data=stdin,
        timeout=timeout,
        cancel_check=cancel_check,
    )
    if res.status == "failed":
        if res.reason and "timeout" in res.reason.lower():
            raise subprocess.TimeoutExpired(list(argv), timeout)
        raise OSError(res.reason or "subprocess failed")
    state = "cancelled" if res.status == "cancelled" else None
    return (res.exit_code if res.exit_code is not None else -1), res.stdout, res.stderr, state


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
    cancel_check: Optional[Callable[[], bool]] = None,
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

    res = run_managed_subprocess(
        wrapped,
        cwd=cwd,
        env=env,
        stdin_data=stdin,
        timeout=timeout,
        cancel_check=cancel_check,
    )
    if res.status in ("failed", "cancelled"):
        return res

    rc = res.exit_code if res.exit_code is not None else 0
    if policy.mode != MODE_FULL and rc != 0:
        err_text = res.stderr.decode("utf-8", errors="replace")
        if unavailable_stderr_fn(err_text.lower()):
            return SandboxResult(
                status="unavailable",
                exit_code=rc,
                stdout=res.stdout,
                stderr=res.stderr,
                reason=err_text.strip(),
            )
        if is_write_denial_stderr(res.stderr):
            return SandboxResult(
                status="denied",
                exit_code=rc,
                stdout=res.stdout,
                stderr=res.stderr,
                reason=denial_reason(policy, res.stderr),
            )
    return res
