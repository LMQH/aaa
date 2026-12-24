"""macOS Seatbelt 沙箱适配器（基于系统内置 `/usr/bin/sandbox-exec`）。"""

import os
import subprocess
import sys
from pathlib import Path
from typing import Callable, List, Mapping, Optional, Sequence

from ..boundary.policy import MODE_FULL, SandboxPolicy
from ._posix import run_sandboxed_posix
from .types import (
    SandboxProbe,
    SandboxResult,
    SandboxUnavailableError,
)

_SANDBOX_EXEC = "/usr/bin/sandbox-exec"
_HARMLESS_DEVICES = (
    "/dev/null",
    "/dev/zero",
    "/dev/tty",
    "/dev/stdout",
    "/dev/stderr",
    "/dev/dtracehelper",
)


def _sbpl_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def build_seatbelt_profile(policy: SandboxPolicy) -> str:
    """为指定 `SandboxPolicy` 生成 SBPL 规则（默认放行读与网络，只硬锁文件写）。"""
    lines: List[str] = [
        "(version 1)",
        "(allow default)",
        "(deny file-write*)",
    ]
    device_clauses = " ".join(f'(literal "{_sbpl_escape(dev)}")' for dev in _HARMLESS_DEVICES)
    lines.append(f'(allow file-write* {device_clauses} (regex #"^/dev/fd/.*"))')

    for root in policy.writable_roots:
        resolved = str(Path(root).resolve())
        lines.append(f'(allow file-write* (subpath "{_sbpl_escape(resolved)}"))')

    # SBPL 中后匹配规则优先生效：在可写工作区之后对顶层受保护路径挖只读洞。
    # literal + subpath 同时阻断对已有目录内文件的修改以及对尚不存在顶层目录的新建。
    for protected in policy.readonly_subpaths:
        canonical = str(Path(protected).parent.resolve() / protected.name)
        escaped = _sbpl_escape(canonical)
        lines.append(f'(deny file-write* (literal "{escaped}") (subpath "{escaped}"))')

    return "\n".join(lines) + "\n"


class SeatbeltSandbox:
    """macOS Seatbelt 子进程写隔离适配器。"""

    def __init__(self, executable: str = _SANDBOX_EXEC) -> None:
        self._executable = executable
        self._cached_probe: Optional[SandboxProbe] = None

    def probe(self) -> SandboxProbe:
        if self._cached_probe is not None:
            return self._cached_probe
        if sys.platform != "darwin":
            self._cached_probe = SandboxProbe(
                available=False,
                backend=None,
                reason="Seatbelt 仅支持 macOS 平台",
            )
            return self._cached_probe
        if not os.path.isfile(self._executable) or not os.access(self._executable, os.X_OK):
            self._cached_probe = SandboxProbe(
                available=False,
                backend=None,
                reason=f"未找到可执行文件 {self._executable}",
                hint="请确认 macOS 系统工具完整，或切换至 danger-full-access",
            )
            return self._cached_probe
        try:
            res = subprocess.run(
                [self._executable, "-p", "(version 1)(allow default)", "/usr/bin/true"],
                capture_output=True,
                timeout=5,
            )
        except OSError as exc:
            self._cached_probe = SandboxProbe(
                available=False,
                backend=None,
                reason=f"无法启动 sandbox-exec：{exc}",
                hint="交互模式下命令将退回逐条确认，或切换至 danger-full-access",
            )
            return self._cached_probe
        if res.returncode != 0:
            err = res.stderr.decode("utf-8", errors="replace").strip() or f"exit {res.returncode}"
            self._cached_probe = SandboxProbe(
                available=False,
                backend=None,
                reason=f"当前环境无法启用 Seatbelt（可能处于嵌套沙箱中）：{err}",
                hint="在外层放开嵌套沙箱限制，或在交互模式下逐条确认命令",
            )
            return self._cached_probe
        self._cached_probe = SandboxProbe(available=True, backend="seatbelt")
        return self._cached_probe

    def wrap_argv(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        policy: SandboxPolicy,
    ) -> Sequence[str]:
        if policy.mode == MODE_FULL:
            return list(argv)
        status = self.probe()
        if not status.available:
            raise SandboxUnavailableError(status.reason or "macOS Seatbelt 沙箱不可用")
        profile = build_seatbelt_profile(policy)
        return [self._executable, "-p", profile, "--", *argv]

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        policy: SandboxPolicy,
        env: Optional[Mapping[str, str]] = None,
        stdin: Optional[bytes] = None,
        timeout: Optional[float] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> SandboxResult:
        return run_sandboxed_posix(
            probe_fn=self.probe,
            wrap_fn=self.wrap_argv,
            unavailable_stderr_fn=lambda err: "sandbox-exec: sandbox_apply:" in err,
            argv=argv,
            cwd=cwd,
            policy=policy,
            env=env,
            stdin=stdin,
            timeout=timeout,
            cancel_check=cancel_check,
        )
