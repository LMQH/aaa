"""发行版本读取：唯一来源是已安装分发的元数据（由 hatch-vcs 从 tag 派生）。"""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version

PACKAGE_NAME = "amaterasu-agno-agent"


def package_version() -> str:
    """返回已安装包版本；源码态没有发行元数据时返回开发版本。"""
    try:
        return version(PACKAGE_NAME)
    except PackageNotFoundError:
        return "DEV 0.0.0"


def version_label(value: str) -> str:
    """横幅等展示用标签：发行版本前缀 v，源码态 DEV 前缀不重复添加。"""
    text = str(value or "")
    if not text or text.startswith(("v", "V", "DEV ")):
        return text
    return f"v{text}"
