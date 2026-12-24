"""sandbox 公共类型、异常与协议定义。"""

from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Literal, Mapping, Optional, Protocol, Sequence

from ..boundary.policy import MODE_READ, SandboxPolicy


class SandboxUnavailableError(RuntimeError):
    """沙箱不可用时由 `wrap_argv` 抛出，确保调用方绝不静默裸跑。"""


@dataclass(frozen=True)
class SandboxProbe:
    """当前平台 OS 沙箱的可用性探测结果。"""

    available: bool
    backend: Optional[str] = None
    reason: Optional[str] = None
    hint: Optional[str] = None


@dataclass(frozen=True)
class SandboxResult:
    """受控子进程的结构化执行结果。"""

    status: Literal["ok", "denied", "failed", "unavailable", "cancelled"]
    exit_code: Optional[int] = None
    stdout: bytes = b""
    stderr: bytes = b""
    reason: Optional[str] = None


class Sandbox(Protocol):
    """OS 级子进程写隔离统一接口（不泄露平台实现细节）。"""

    def probe(self) -> SandboxProbe: ...

    def wrap_argv(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        policy: SandboxPolicy,
    ) -> Sequence[str]: ...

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
    ) -> SandboxResult: ...


# 仅匹配内核沙箱写拦截产生的精确错误信号：
# - macOS Seatbelt `(deny file-write*)` 返回 EPERM ("Operation not permitted")
# - Linux bwrap `--ro-bind` 返回 EROFS ("Read-only file system")
# 不匹配通用 EACCES ("Permission denied")，避免把普通非可执行文件或 SSH 认证失败误判为沙箱拦截。
_DENIAL_MARKERS = (
    "operation not permitted",
    "read-only file system",
    "erofs",
    "eperm",
)


def is_write_denial_stderr(stderr: bytes) -> bool:
    """识别子进程 stderr 是否包含内核沙箱写拒绝信号（EPERM / EROFS）。"""
    if not stderr:
        return False
    text = stderr.decode("utf-8", errors="replace").lower()
    return any(marker in text for marker in _DENIAL_MARKERS)


def denial_reason(policy: SandboxPolicy, stderr: bytes) -> str:
    """生成带当前可写范围说明的沙箱拒绝原因。"""
    detail = stderr.decode("utf-8", errors="replace").strip().splitlines()
    first = detail[0] if detail else "写入操作被沙箱拒绝"
    if policy.mode == MODE_READ:
        return f"沙箱拒绝写入（当前为 {MODE_READ} 模式，禁止任何文件写入）：{first}"
    roots = "、".join(str(p) for p in policy.writable_roots)
    protected = "、".join(p.name for p in policy.readonly_subpaths)
    return (
        f"沙箱拒绝写入（仅允许写入 {roots}，且顶层 {protected} 只读）：{first}"
    )
