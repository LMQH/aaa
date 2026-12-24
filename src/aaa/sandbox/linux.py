"""Linux bubblewrap (`bwrap`) 沙箱适配器。

只做文件写隔离，不启用网络命名空间隔离（保持联网零摩擦）；
对存在的受保护顶层子目录重新以 `--ro-bind` 挖只读洞，避免在宿主机工作区创建脏占位文件。
"""

import os
import shutil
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

_INSTALL_HINT = (
    "请安装 bubblewrap（如 apt install bubblewrap / pacman -S bubblewrap）"
    "并确认当前环境允许 unprivileged user namespace"
)


def _find_bwrap(executable: Optional[str]) -> Optional[str]:
    if executable:
        if os.path.isfile(executable) and os.access(executable, os.X_OK):
            return executable
        return None
    return shutil.which("bwrap")


def build_bwrap_argv(
    argv: Sequence[str],
    *,
    cwd: Path,
    policy: SandboxPolicy,
    executable: str = "bwrap",
) -> Sequence[str]:
    """为指定 `SandboxPolicy` 拼装 `bwrap` 参数（不启用 `--unshare-net`）。"""
    if policy.mode == MODE_FULL:
        return list(argv)
    cmd: List[str] = [
        executable,
        "--die-with-parent",
        "--ro-bind", "/", "/",
        "--dev", "/dev",
        "--proc", "/proc",
    ]
    for root in policy.writable_roots:
        resolved = Path(root).resolve()
        if resolved.exists():
            text = str(resolved)
            cmd.extend(["--bind", text, text])
    for protected in policy.readonly_subpaths:
        canonical = Path(protected).parent.resolve() / protected.name
        if canonical.exists():
            text = str(canonical)
            cmd.extend(["--ro-bind", text, text])
    cmd.extend(["--chdir", str(Path(cwd).resolve()), "--", *argv])
    return cmd


class BwrapSandbox:
    """Linux `bubblewrap` 子进程写隔离适配器。"""

    def __init__(
        self,
        executable: Optional[str] = None,
        *,
        platform_override: Optional[str] = None,
    ) -> None:
        self._configured_executable = executable
        self._platform = platform_override or sys.platform
        self._cached_probe: Optional[SandboxProbe] = None
        self._resolved_executable: Optional[str] = None

    def probe(self) -> SandboxProbe:
        if self._cached_probe is not None:
            return self._cached_probe
        if not self._platform.startswith("linux"):
            self._cached_probe = SandboxProbe(
                available=False,
                backend=None,
                reason="bubblewrap 适配器仅支持 Linux 平台",
            )
            return self._cached_probe
        found = _find_bwrap(self._configured_executable)
        if found is None:
            self._cached_probe = SandboxProbe(
                available=False,
                backend=None,
                reason="未找到 bubblewrap（bwrap）可执行文件",
                hint=_INSTALL_HINT,
            )
            return self._cached_probe
        probe_bin = shutil.which("true") or "/bin/true"
        try:
            res = subprocess.run(
                [
                    found,
                    "--ro-bind", "/", "/",
                    "--dev", "/dev",
                    "--proc", "/proc",
                    "--",
                    probe_bin,
                ],
                capture_output=True,
                timeout=5,
            )
        except OSError as exc:
            self._cached_probe = SandboxProbe(
                available=False,
                backend=None,
                reason=f"无法启动 bwrap：{exc}",
                hint=_INSTALL_HINT,
            )
            return self._cached_probe
        if res.returncode != 0:
            err = res.stderr.decode("utf-8", errors="replace").strip() or f"exit {res.returncode}"
            self._cached_probe = SandboxProbe(
                available=False,
                backend=None,
                reason=f"当前 Linux 环境无法启用 bwrap 沙箱：{err}",
                hint=_INSTALL_HINT,
            )
            return self._cached_probe
        self._resolved_executable = found
        self._cached_probe = SandboxProbe(available=True, backend="bwrap")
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
        if not status.available or not self._resolved_executable:
            raise SandboxUnavailableError(status.reason or "Linux bwrap 沙箱不可用")
        return build_bwrap_argv(
            argv, cwd=cwd, policy=policy, executable=self._resolved_executable
        )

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
            unavailable_stderr_fn=lambda err: (
                "bwrap:" in err and ("uid map" in err or "namespace" in err)
            ),
            argv=argv,
            cwd=cwd,
            policy=policy,
            env=env,
            stdin=stdin,
            timeout=timeout,
            cancel_check=cancel_check,
        )
