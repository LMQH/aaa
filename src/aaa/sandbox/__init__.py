"""OS 级子进程写隔离模块。"""

import sys

from .linux import BwrapSandbox, build_bwrap_argv
from .macos import SeatbeltSandbox, build_seatbelt_profile
from .types import (
    Sandbox,
    SandboxProbe,
    SandboxResult,
    SandboxUnavailableError,
)
from .windows import WindowsUnsupportedSandbox


def default_sandbox() -> Sandbox:
    """按当前运行平台返回默认沙箱适配器。"""
    if sys.platform == "darwin":
        return SeatbeltSandbox()
    if sys.platform.startswith("linux"):
        return BwrapSandbox()
    return WindowsUnsupportedSandbox()


__all__ = [
    "BwrapSandbox",
    "Sandbox",
    "SandboxProbe",
    "SandboxResult",
    "SandboxUnavailableError",
    "SeatbeltSandbox",
    "WindowsUnsupportedSandbox",
    "build_bwrap_argv",
    "build_seatbelt_profile",
    "default_sandbox",
]
