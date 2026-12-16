"""`aaa uninstall` 子命令：移除 uv 工具安装并彻底清理 aaa 的本地数据。

不装配会话、不加载渠道或插件，也不触发数据迁移检查：
- 删除 `BASE_HOME_DIR`（默认 `~/.aaa`，尊重 `AAA_BASE_HOME`）整棵目录树；
- 删除配置在 `~/.aaa` 之外的自定义记忆/知识数据根目录；
- 删除临时渲染缓存 `aaa-render`；
- 经 `uv tool uninstall` 移除可执行命令与工具环境。
共享的 uv、uv 缓存、系统包 bubblewrap 与仓库内 `.aaa/` 项目扩展不删除。
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from typing import List, Optional

from ..config import paths
from ..memory.migration import shutdown_engine
from .ui import GLYPH
from .update import PACKAGE, find_uv


def render_cache_dir() -> Path:
    return Path(tempfile.gettempdir()) / "aaa-render"


def _display_target(path: Path) -> str:
    if path.is_symlink():
        return f"{path} -> {path.resolve()}"
    return str(path)


def _unsafe_external(resolved: Path, home_resolved: Path, cwd_resolved: Path) -> bool:
    user_home = Path.home().resolve()
    if resolved == Path(resolved.anchor) or resolved in (user_home, cwd_resolved):
        return True
    # 删除祖先或包含 home 的目录会波及 home、当前工作目录之外的数据。
    if resolved in home_resolved.parents or resolved in cwd_resolved.parents:
        return True
    return False


def _configured_engine_roots(home: Path) -> List[Path]:
    """读取 aaa 全局 engine-client.toml 中位于 home 之外的自定义 miniviking 根。"""
    config = home / "engine-client.toml"
    if not config.is_file():
        return []
    try:
        data = tomllib.loads(config.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return []
    engine = data.get("engine") if isinstance(data, dict) else None
    raw = engine.get("root") if isinstance(engine, dict) else None
    if not isinstance(raw, str) or not raw.strip():
        return []
    path = Path(raw).expanduser()
    try:
        resolved = path.resolve()
    except OSError:
        return []
    home_resolved = home.resolve()
    if resolved == home_resolved or resolved in home_resolved.parents:
        return []
    if not resolved.is_dir():
        return []
    if _unsafe_external(resolved, home_resolved, Path.cwd().resolve()):
        print(f"{GLYPH['warn']} 跳过疑似不安全的自定义引擎根：{path}", file=sys.stderr)
        return []
    return [path]


def _configured_data_roots(home: Path) -> List[Path]:
    """读取 config.toml 中位于 home 之外的自定义 memory/knowledge 数据根目录。"""
    if not home.is_dir():
        return []
    home_resolved = home.resolve()
    cwd_resolved = Path.cwd().resolve()
    roots: List[Path] = []
    seen: set = set()
    for config in sorted(home.rglob("config.toml")):
        try:
            data = tomllib.loads(config.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError):
            continue
        for group in ("memory", "knowledge"):
            table = data.get(group)
            raw = table.get("data_root") if isinstance(table, dict) else None
            if not isinstance(raw, str) or not raw.strip():
                continue
            path = Path(raw).expanduser()
            try:
                resolved = path.resolve()
            except OSError:
                continue
            if resolved in seen:
                continue
            if resolved == home_resolved or home_resolved in resolved.parents:
                continue  # 位于 ~/.aaa 内，随主目录一起删除
            if not resolved.is_dir():
                continue
            if _unsafe_external(resolved, home_resolved, cwd_resolved):
                print(f"{GLYPH['warn']} 跳过疑似不安全的配置目录：{path}", file=sys.stderr)
                continue
            if group == "memory":
                try:
                    other_engines = [
                        child for child in resolved.iterdir()
                        if child.is_dir() and child.name != "miniviking"
                    ]
                except OSError as exc:
                    print(
                        f"{GLYPH['warn']} 无法检查内存目录 {path}（{type(exc).__name__}），保留",
                        file=sys.stderr,
                    )
                    continue
                if other_engines:
                    print(
                        f"{GLYPH['warn']} 保留含其他 in-process 外置引擎数据的内存目录：{path}",
                        file=sys.stderr,
                    )
                    legacy = resolved / "miniviking"
                    if legacy.is_dir() and legacy.resolve() not in seen:
                        seen.add(legacy.resolve())
                        roots.append(legacy)
                    continue
            seen.add(resolved)
            roots.append(path)
    return roots


def _remove_path(path: Path) -> None:
    """删除文件或目录；符号链接删除目标内容后再移除链接本身。"""
    if path.is_symlink():
        target = path.resolve()
        if target.is_dir():
            shutil.rmtree(target)
        elif target.exists():
            target.unlink()
        path.unlink()
    elif path.is_dir():
        shutil.rmtree(path)
    elif path.exists():
        path.unlink()


def _uv_tool_dir(uv: str) -> Optional[Path]:
    try:
        out = subprocess.run(
            [uv, "tool", "dir"], capture_output=True, text=True, timeout=15, check=True
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    lines = [line for line in out.splitlines() if line.strip()]
    if not lines:
        return None
    return Path(lines[-1].strip())


def _tool_installed(uv: Optional[str]) -> bool:
    if uv is None:
        return False
    directory = _uv_tool_dir(uv)
    return directory is not None and (directory / PACKAGE).exists()


def _running_from_tool(uv: str) -> bool:
    directory = _uv_tool_dir(uv)
    if directory is None:
        return False
    try:
        Path(sys.executable).resolve().relative_to((directory / PACKAGE).resolve())
        return True
    except (OSError, ValueError):
        return False


def _defer_tool_removal(uv: str) -> int:
    """Windows 上运行中的 aaa.exe 无法删除，退出后由临时批处理完成移除。"""
    script = Path(tempfile.gettempdir()) / f"aaa-uninstall-{os.getpid()}.cmd"
    script.write_text(
        "@echo off\r\n"
        "ping -n 2 127.0.0.1 >nul\r\n"
        f'"{uv}" tool uninstall {PACKAGE}\r\n'
        'del "%~f0"\r\n',
        encoding="utf-8",
    )
    flags = (
        getattr(subprocess, "DETACHED_PROCESS", 0)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    )
    subprocess.Popen(["cmd", "/c", str(script)], creationflags=flags, close_fds=True)
    print("程序与 aaa 命令将在当前进程退出后移除。")
    return 0


def _remove_tool(uv: Optional[str]) -> int:
    if uv is None:
        leftover = shutil.which("aaa")
        if leftover is None:
            print(f"{GLYPH['dot']} 未找到 uv，且 PATH 中没有 aaa，跳过程序移除。")
            return 0
        print(
            f"{GLYPH['fail']} 未找到 uv，无法移除 {leftover}；请安装 uv 后运行 "
            f"uv tool uninstall {PACKAGE}。",
            file=sys.stderr,
        )
        return 1
    if not _tool_installed(uv):
        print(f"{GLYPH['dot']} 未发现 uv 工具安装的 {PACKAGE}，跳过程序移除。")
        return 0
    if os.name == "nt" and _running_from_tool(uv):
        return _defer_tool_removal(uv)
    proc = subprocess.run([uv, "tool", "uninstall", PACKAGE])
    if proc.returncode != 0:
        print(
            f"{GLYPH['fail']} 移除程序失败（uv 退出码 {proc.returncode}）；"
            f"可手动运行 uv tool uninstall {PACKAGE}。",
            file=sys.stderr,
        )
        return 1
    return 0


def run_uninstall(*, yes: bool = False, home: Optional[Path] = None) -> int:
    base_home = paths.BASE_HOME_DIR if home is None else home
    uv = find_uv()
    tool_installed = _tool_installed(uv)
    home_exists = base_home.exists() or base_home.is_symlink()
    extra_roots = _configured_data_roots(base_home) if home_exists else []
    engine_roots = _configured_engine_roots(base_home) if home_exists else []
    stop_roots = [base_home / "engine", *engine_roots]
    cache = render_cache_dir()
    cache_exists = cache.exists() or cache.is_symlink()

    if not home_exists and not tool_installed and not extra_roots and not engine_roots and not cache_exists:
        print(f"{GLYPH['ok']} 未发现 aaa 的安装或数据，无需卸载。")
        return 0

    if not yes:
        if not sys.stdin.isatty():
            print(f"{GLYPH['fail']} 非交互环境无法确认；如确认卸载请加 --yes。", file=sys.stderr)
            return 2
        print("将删除以下内容：")
        if home_exists:
            print(f"  - 数据与配置目录：{_display_target(base_home)}")
        for root in extra_roots:
            print(f"  - 自定义数据目录：{_display_target(root)}")
        for root in engine_roots:
            print(f"  - 自定义 miniviking 引擎目录：{_display_target(root)}")
        if cache_exists:
            print(f"  - 渲染缓存目录：{cache}")
        if tool_installed:
            print(f"  - 程序与 aaa 命令（uv 工具 {PACKAGE}）")
        try:
            answer = input("确认卸载 aaa？[y/N] ")
        except EOFError:
            answer = ""
        if answer.strip().lower() not in ("y", "yes"):
            print("已取消，未删除任何内容。")
            return 1

    status = 0
    failed_stops: set = set()
    for root in stop_roots:
        if not root.is_dir():
            continue
        try:
            stopped = shutdown_engine(root)
        except Exception:
            stopped = False
        if not stopped:
            print(f"{GLYPH['fail']} 无法停止 miniviking 引擎：{root}", file=sys.stderr)
            failed_stops.add(root.resolve())
            status = 1
    targets: list[Path] = []
    seen_targets: set = set()
    for target in [base_home, *extra_roots, *engine_roots]:
        try:
            key = target.resolve()
        except OSError:
            key = target
        if key in seen_targets:
            continue
        seen_targets.add(key)
        targets.append(target)
    for target in targets:
        if not (target.exists() or target.is_symlink()):
            continue
        try:
            target_resolved = target.resolve()
        except OSError:
            target_resolved = target
        if any(failed == target_resolved or failed.is_relative_to(target_resolved) for failed in failed_stops):
            print(f"{GLYPH['warn']} 引擎未停止，跳过删除：{target}", file=sys.stderr)
            continue
        try:
            _remove_path(target)
        except OSError as exc:
            print(f"{GLYPH['fail']} 无法删除 {_display_target(target)}：{exc}", file=sys.stderr)
            status = 1
        else:
            print(f"{GLYPH['ok']} 已删除 {target}")
    if cache.exists() or cache.is_symlink():
        try:
            _remove_path(cache)
        except OSError as exc:
            print(f"{GLYPH['fail']} 无法删除 {cache}：{exc}", file=sys.stderr)
            status = 1
        else:
            print(f"{GLYPH['ok']} 已删除 {cache}")
    if _remove_tool(uv) != 0:
        status = 1
    if status == 0:
        print(f"{GLYPH['ok']} aaa 已卸载。")
        print(
            f"{GLYPH['dot']} 未删除：uv 本身、共享 uv 缓存、Linux 系统包 bubblewrap "
            "与各仓库内的项目级 .aaa/ 目录。"
        )
    return status
