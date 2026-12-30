"""可选增强的安装器：把 embedding extra 的依赖装进 aaa 正在使用的环境。

策略按实际安装管理器与 pyproject.toml 发行名探测目标；默认源失败后自动改用
国内镜像重试一次——镜像只作为本次命令参数，不修改用户全局配置。超时或异常
会归位并允许重试；依赖安装失败与模型权重下载失败分开提示。

CLI 通过 `install` 在后台线程调用，`log` 接收进度行；本模块不做任何打印。
"""

from __future__ import annotations

import importlib.metadata
import importlib.util
import logging
import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path
from typing import Optional

logger = logging.getLogger("aaa.memory.miniviking")

_DEFAULT_DIST_NAME = "amaterasu-agno-agent"
_DEFAULT_PACKAGES = ("llama-cpp-python>=0.3.0", "huggingface_hub>=0.34", "sqlite-vec>=0.1.9")
FALLBACK_INDEX = "https://pypi.tuna.tsinghua.edu.cn/simple"
_TIMEOUT = 1800
_EXTRA_MODULES = ("llama_cpp", "huggingface_hub", "sqlite_vec")


def _pyproject_data() -> dict:
    """源码运行态读取仓根 pyproject.toml；wheel 安装态返回空字典。"""
    candidate = Path(__file__).resolve().parents[2] / "pyproject.toml"
    if not candidate.is_file():
        return {}
    try:
        data = tomllib.loads(candidate.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def distribution_name() -> str:
    """发行包名：优先读 pyproject.toml `[project].name`，回退默认发行名。"""
    data = _pyproject_data()
    name = str(((data.get("project") or {}).get("name") or "")).strip()
    if name:
        return name
    return _DEFAULT_DIST_NAME


def embedding_packages() -> tuple[str, ...]:
    """复用 `embedding` extra 声明的依赖列表，不另维护重复清单。"""
    data = _pyproject_data()
    extra = ((data.get("project") or {}).get("optional-dependencies") or {}).get("embedding")
    if isinstance(extra, list) and extra:
        return tuple(str(item).strip() for item in extra if str(item).strip())
    dist = distribution_name()
    try:
        reqs = importlib.metadata.requires(dist) or ()
    except importlib.metadata.PackageNotFoundError:
        reqs = ()
    matched: list[str] = []
    for raw in reqs:
        spec, sep, marker = raw.partition(";")
        if sep and re.search(r"""extra\s*==\s*['"]embedding['"]""", marker):
            pkg = spec.strip()
            if pkg:
                matched.append(pkg)
    return tuple(matched) if matched else _DEFAULT_PACKAGES


PACKAGES = embedding_packages()


def extra_installed() -> bool:
    """嵌入增强依赖是否已可导入。"""
    return all(
        importlib.util.find_spec(name) is not None for name in _EXTRA_MODULES
    )


def _norm_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name.strip()).lower()


def _detect_pipx_target(dist_name: str) -> Optional[str]:
    """仅当当前解释器确实位于 pipx 管理的 venv 中时返回注入目标名。"""
    exe = Path(sys.executable).resolve()
    parts = exe.parts
    for idx, part in enumerate(parts):
        if part == "pipx" and idx + 2 < len(parts) and parts[idx + 1] == "venvs":
            venv_name = parts[idx + 2]
            if _norm_name(venv_name) in (_norm_name(dist_name), "aaa"):
                return venv_name
    pipx_home = os.environ.get("PIPX_HOME", "")
    if pipx_home:
        venvs_dir = Path(pipx_home).expanduser().resolve() / "venvs"
        try:
            rel = exe.relative_to(venvs_dir)
        except ValueError:
            rel = None
        if rel and rel.parts:
            venv_name = rel.parts[0]
            if _norm_name(venv_name) in (_norm_name(dist_name), "aaa"):
                return venv_name
    return None


def _detect_uv_tool_target(dist_name: str) -> Optional[str]:
    exe = Path(sys.executable).resolve()
    parts = exe.parts
    for idx, part in enumerate(parts):
        if part == "tools" and idx > 0 and parts[idx - 1] == "uv" and idx + 1 < len(parts):
            tool_name = parts[idx + 1]
            if _norm_name(tool_name) == _norm_name(dist_name):
                return tool_name
    tool_dir = os.environ.get("UV_TOOL_DIR", "")
    if tool_dir:
        try:
            rel = exe.relative_to(Path(tool_dir).expanduser().resolve())
        except ValueError:
            rel = None
        if rel and rel.parts and _norm_name(rel.parts[0]) == _norm_name(dist_name):
            return rel.parts[0]
    return None


def detect_target() -> tuple[str, str]:
    """返回 `(安装管理器描述, 目标)`，用于日志与手动重试提示。"""
    dist = distribution_name()
    pipx_target = _detect_pipx_target(dist)
    if pipx_target:
        return "pipx", pipx_target
    uv_target = _detect_uv_tool_target(dist)
    if uv_target:
        return "uv tool", f"{uv_target} ({sys.executable})"
    return "python", f"{dist} ({sys.executable})"


def install(log, *, runner=None) -> bool:
    """按策略安装 `embedding` extra 依赖；`log` 接收进度行，返回是否成功。

    `runner` 仅供测试注入；默认 `subprocess.run`（捕获输出、限时 30 分钟）。
    """
    run = runner or _run
    dist = distribution_name()
    packages = embedding_packages()
    env_mgr, target_desc = detect_target()
    log(f"目标环境：{env_mgr} · {target_desc}（embedding extra）")
    strategies = _strategies(dist_name=dist, packages=packages)
    if not strategies:
        log("未找到可用的安装工具（uv / pip / pipx）。依赖安装尚未开始，请手动执行：")
        log(f"  {sys.executable} -m pip install -i {FALLBACK_INDEX} " + " ".join(packages))
        log(f"  或重装可选增强：uv tool install '{dist}[embedding]'")
        return False
    rounds = [("默认源", None), ("国内镜像", FALLBACK_INDEX)]
    tried: set[tuple[str, str]] = set()
    for round_label, index_url in rounds:
        for name, base in strategies:
            if (name, round_label) in tried:
                continue
            tried.add((name, round_label))
            argv = base if index_url is None else _with_index(name, base, index_url)
            source = "用户默认源" if index_url is None else "国内镜像"
            log(f"通过 {name} 安装依赖（{source}，目标：{dist}）……")
            try:
                result = run(argv)
            except subprocess.TimeoutExpired:
                log(f"{name} 依赖安装超时（{source}，超过 {_TIMEOUT}s），已中止，可重试 /memory embedding install。")
                continue
            except OSError as exc:
                log(f"{name} 启动失败（{source}）：{type(exc).__name__}")
                continue
            if result.returncode == 0:
                log("依赖安装成功（embedding extra）。重启 aaa 后生效；模型权重将在下次启动自动下载。")
                log("说明：若重启后语义检索仍降级为关键词检索，通常是模型权重下载失败而非依赖问题。")
                return True
            log(f"{name} 依赖安装失败（{source}）。")
            output = (result.stderr or "") + (result.stdout or "")
            for line in output.strip().splitlines()[-6:]:
                log(f"  {line}")
    log("依赖安装失败（未进入模型权重下载阶段）。可重试 /memory embedding install，或手动执行：")
    log(f"  {sys.executable} -m pip install -i {FALLBACK_INDEX} " + " ".join(packages))
    log(f"  或重装可选增强：uv tool install '{dist}[embedding]'")
    return False


def _run(argv):
    return subprocess.run(argv, capture_output=True, text=True, timeout=_TIMEOUT)


def _strategies(
    *, dist_name: Optional[str] = None, packages: Optional[tuple[str, ...]] = None,
) -> list[tuple[str, list[str]]]:
    dist = dist_name or distribution_name()
    pkgs = packages or embedding_packages()
    strategies: list[tuple[str, list[str]]] = []
    pipx_target = _detect_pipx_target(dist)
    pipx = shutil.which("pipx")
    if pipx and pipx_target:
        strategies.append(("pipx", [pipx, "inject", pipx_target, *pkgs]))
    uv = shutil.which("uv")
    if uv:
        strategies.append(("uv", [uv, "pip", "install", "--python", sys.executable, *pkgs]))
    if _has_pip():
        strategies.append(("pip", [sys.executable, "-m", "pip", "install", *pkgs]))
    return strategies


def _has_pip() -> bool:
    try:
        check = subprocess.run(
            [sys.executable, "-m", "pip", "--version"],
            capture_output=True, timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return check.returncode == 0


def _with_index(name: str, base: list[str], index_url: str) -> list[str]:
    if name == "pipx":
        return base + ["--pip-args", f"-i {index_url}"]
    return base + ["-i", index_url]
