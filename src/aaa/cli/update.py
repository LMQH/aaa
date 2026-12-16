"""`aaa update` 升级子命令：升级已安装的 aaa，不进入会话。

升级机制按 uv receipt 判定安装来源后分派：
- 按包名安装：`uv tool install PACKAGE@latest`；uv tool install 会记录精确版本锁定，
  普通 `uv tool upgrade` 无法越过该锁定，显式安装 @latest 才会升级包本身；
- Release wheel（install.sh / install.ps1）安装：重新运行安装脚本——uv 对 URL 或本地
  wheel 路径安装源的 `tool upgrade` 是无更新的空操作，不能盲用；
- 找不到 uv：走安装脚本自举。
安装后由新版执行数据迁移检查；安装脚本自行交接，按包名升级由本模块交接。
"""

import http.client
import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
import urllib.request
from pathlib import Path
from typing import Optional

from .args import _package_version
from .ui import GLYPH

PACKAGE = "amaterasu-agno-agent"
INSTALLER_URL = "https://github.com/LMQH/aaa/releases/latest/download/install.sh"
WINDOWS_INSTALLER_URL = "https://github.com/LMQH/aaa/releases/latest/download/install.ps1"
# install.sh 自举 uv 的固定落点；PATH 里没有时依次兜底。
UV_FALLBACKS = (
    Path.home() / ".local" / "bin" / "uv",
    Path.home() / ".cargo" / "bin" / "uv",
)

# 来源判定：name=按包名安装、url=Release wheel（url 或本地 path）安装、None=未知。
SOURCE_NAME = "name"
SOURCE_URL = "url"


def find_uv() -> Optional[str]:
    found = shutil.which("uv")
    if found:
        return found
    for path in UV_FALLBACKS:
        if path.is_file():
            return str(path)
    return None


def receipt_source(tool_dir: Path) -> Optional[str]:
    """读 `uv-receipt.toml` 判定安装来源；receipt 缺失或不可读按未知处理。"""
    receipt = tool_dir / PACKAGE / "uv-receipt.toml"
    try:
        data = tomllib.loads(receipt.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return None
    for req in data.get("tool", {}).get("requirements", []):
        if req.get("name") == PACKAGE:
            return SOURCE_URL if req.get("url") or req.get("path") else SOURCE_NAME
    return None


def install_source(uv: str) -> Optional[str]:
    """经 `uv tool dir` 定位工具环境目录，再读 receipt 判定来源。"""
    try:
        out = subprocess.run(
            [uv, "tool", "dir"], capture_output=True, text=True, timeout=15, check=True
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    lines = [line for line in out.splitlines() if line.strip()]
    if not lines:
        return None
    return receipt_source(Path(lines[-1].strip()))


def _post_install(uv: str) -> int:
    """运行 uv 刚安装的入口，避免 PATH 上的其他副本或当前进程的旧模块。"""
    try:
        result = subprocess.run(
            [uv, "tool", "dir", "--bin"], capture_output=True, text=True, timeout=15, check=True
        )
        directory = Path(result.stdout.strip())
        if not directory.is_absolute():
            raise ValueError("uv 未返回有效的工具目录")
        executable = directory / ("aaa.exe" if os.name == "nt" else "aaa")
        return subprocess.run([str(executable), "--post-install"]).returncode
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        print(f"{GLYPH['fail']} 升级尚未完成，无法启动新版检查数据：{exc}", file=sys.stderr)
        return 1


def upgrade_via_uv(uv: str, old: str) -> int:
    # 精确版本锁定下 uv tool upgrade 只会同步依赖、不会升级包本身。
    proc = subprocess.run(
        [uv, "tool", "install", f"{PACKAGE}@latest"], stdin=subprocess.DEVNULL
    )
    if proc.returncode != 0:
        print(f"{GLYPH['fail']} 升级失败（uv 退出码 {proc.returncode}）。")
        print(f"可手动重跑安装命令：curl -fsSL {INSTALLER_URL} | sh")
        return 1
    status = _post_install(uv)
    if status:
        return status
    new = _package_version()
    if new == old:
        print(f"{GLYPH['ok']} 已是最新版本 {new}。")
    else:
        print(f"{GLYPH['ok']} 已从 {old} 升级到 {new}；重启 aaa（或 /restart）后生效。")
    return 0


def run_installer() -> int:
    windows = os.name == "nt"
    url = WINDOWS_INSTALLER_URL if windows else INSTALLER_URL
    manual = (
        f'powershell -NoProfile -ExecutionPolicy Bypass -Command "irm {url} | iex"'
        if windows
        else f"curl -fsSL {url} | sh"
    )
    print("本副本由安装脚本（Release wheel）安装，正在重新运行安装脚本升级…")
    try:
        with urllib.request.urlopen(url, timeout=30) as resp:
            script = resp.read()
    except (OSError, http.client.HTTPException) as exc:
        print(f"{GLYPH['fail']} 下载安装脚本失败：{exc}")
        print(f"可手动重跑：{manual}")
        return 1
    tmp = Path(tempfile.mkdtemp(prefix="aaa-update-"))
    try:
        path = tmp / ("install.ps1" if windows else "install.sh")
        path.write_bytes(script)
        if windows:
            shell = shutil.which("powershell") or shutil.which("pwsh")
            if shell is None:
                print(f"{GLYPH['fail']} 找不到 PowerShell，无法运行安装脚本。")
                print(f"可手动重跑：{manual}")
                return 1
            command = [shell, "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(path)]
        else:
            command = ["sh", str(path)]
        proc = subprocess.run(command)
    except OSError as exc:
        print(f"{GLYPH['fail']} 无法运行安装脚本：{exc}")
        print(f"可手动重跑：{manual}")
        return 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if proc.returncode != 0:
        print(f"{GLYPH['fail']} 升级尚未完成（安装脚本退出码 {proc.returncode}）。", file=sys.stderr)
        return 1
    print(f"{GLYPH['ok']} 升级完成，当前版本 {_package_version()}；重启 aaa 后生效。")
    return 0


def run_update() -> int:
    uv = find_uv()
    if uv is not None and install_source(uv) != SOURCE_URL:
        return upgrade_via_uv(uv, _package_version())
    return run_installer()
