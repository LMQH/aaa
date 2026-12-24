"""Windows 首版占位适配器：显式上报不支持，绝不静默裸跑。"""

from pathlib import Path
from typing import Callable, Mapping, Optional, Sequence

from ..boundary.policy import MODE_FULL, SandboxPolicy
from .types import SandboxProbe, SandboxResult, SandboxUnavailableError

_WINDOWS_REASON = "Windows OS 沙箱尚未实现（列为独立后置专项）"
_WINDOWS_HINT = "交互模式下受限命令将逐条确认，或显式切换至 danger-full-access"


class WindowsUnsupportedSandbox:
    """Windows 首版 fail-closed 占位适配器。"""

    def probe(self) -> SandboxProbe:
        return SandboxProbe(
            available=False,
            backend=None,
            reason=_WINDOWS_REASON,
            hint=_WINDOWS_HINT,
        )

    def wrap_argv(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        policy: SandboxPolicy,
    ) -> Sequence[str]:
        if policy.mode == MODE_FULL:
            return list(argv)
        raise SandboxUnavailableError(_WINDOWS_REASON)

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
        del env, stdin, timeout, cancel_check
        if policy.mode != MODE_FULL:
            return SandboxResult(status="unavailable", reason=_WINDOWS_REASON)
        return SandboxResult(
            status="failed",
            reason="danger-full-access 命令应直接执行，无需经占位沙箱包装",
        )
