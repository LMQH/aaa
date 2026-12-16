"""MCP 插件：发现、常驻后台事件循环的同步桥、连接管理与声明读写。

agno 的 MCPTools 只支持异步上下文，而 aaa 的 agent 是同步运行。
这里用一个常驻后台事件循环连接 server，把每个异步 Function 的入口换成
`run_coroutine_threadsafe(...).result(timeout)` 的同步桥。第三方 MCP 工具
名字统一加 `mcp_` 前缀，确认标记由 runtime 装配点按当前权限模式名单落
（read-only 与 danger-full-access 不问，workspace-write 每次询问）。
"""

from __future__ import annotations

import asyncio
import os
import re
import shlex
import shutil
import threading
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from agno.tools.function import Function

from ..boundary.policy import set_tool_meta
from ..config.settings import _toml_value
from . import _base
from ._base import SettingsLike, _pairs

MCP_CALL_TIMEOUT_FALLBACK = 120
MCP_NAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


@dataclass(frozen=True)
class McpExtension:
    name: str
    path: Path
    spec: Dict[str, Any]
    enabled: bool
    source: str = "user"


def discover_mcp(dirs) -> List[McpExtension]:
    out: List[McpExtension] = []
    for d, source in _pairs(dirs):
        if not d.is_dir():
            continue
        for sub in sorted(d.iterdir()):
            manifest = sub / "extension.toml"
            if not sub.is_dir() or not manifest.is_file():
                continue
            try:
                data = tomllib.loads(manifest.read_text(encoding="utf-8"))
            except (OSError, tomllib.TOMLDecodeError):
                continue
            spec = data.get("mcp")
            if not isinstance(spec, dict) or not (spec.get("command") or spec.get("url")):
                continue
            out.append(McpExtension(
                name=sub.name, path=sub, spec=spec,
                enabled=not (sub / ".disabled").exists(),
                source=source,
            ))
    return out


def toggle_extension(path: Path) -> bool:
    """切换插件启停：增删 `.disabled` 标记；返回切换后的启用状态。"""
    marker = path / ".disabled"
    if marker.exists():
        marker.unlink()
        return True
    path.mkdir(parents=True, exist_ok=True)
    marker.write_text("", encoding="utf-8")
    return False


_loop: Optional[asyncio.AbstractEventLoop] = None
_loop_lock = threading.Lock()
# 已打开并保持的 MCP 会话（MCPTools 实例）；退出时逐一显式关闭。
_mcp_sessions: List = []
_sessions_lock = threading.Lock()


def _mcp_loop() -> asyncio.AbstractEventLoop:
    """MCP 会话的常驻事件循环：后台线程里跑，进程生命周期一致。"""
    global _loop
    with _loop_lock:
        if _loop is None:
            _loop = asyncio.new_event_loop()
            threading.Thread(target=_loop.run_forever, daemon=True, name="aaa-mcp").start()
        return _loop


def _bridge(entrypoint, timeout: float):
    """把异步 MCP 工具入口换成同步桥：调度回 MCP 事件循环并等待结果。"""
    def run(**kwargs):
        fut = asyncio.run_coroutine_threadsafe(entrypoint(**kwargs), _mcp_loop())
        return fut.result(timeout=timeout)
    run.__name__ = getattr(entrypoint, "__name__", "mcp_tool").rsplit(".", 1)[-1]
    return run


def _windows_stdio_params(command: str, env: Dict[str, str]):
    """Windows 上按 Windows 规则拆 MCP 启动命令，换成 Agno 的结构化参数。

    Agno 的 `command=` 用 POSIX 规则拆词：Windows 路径里的反斜杠会被当转义符吃掉，
    带盘符的绝对路径还会被判成非法命令，连接必然失败。这里保留反斜杠、去掉分段两端的
    引号后再交给它；进程怎么启动仍由 MCP SDK 决定（它自己会把 .cmd/.bat 经 cmd /c 启动）。
    """
    from mcp import StdioServerParameters
    from mcp.client.stdio import get_default_environment

    if any(char in command for char in "&|;`$()"):
        raise ValueError("MCP 命令不能包含 shell 元字符")
    parts = []
    for raw in shlex.split(command, posix=False):
        if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
            raw = raw[1:-1]
        parts.append(raw)
    if not parts:
        raise ValueError("MCP 命令为空")
    return StdioServerParameters(
        command=parts[0], args=parts[1:], env={**get_default_environment(), **env}
    )


def _session_kwargs(spec: Dict[str, Any], timeout: float) -> Dict[str, Any]:
    """按 [mcp] 声明构造 MCPTools 连接参数：url 优先，Windows 走结构化 stdio。"""
    env = (
        {str(k): str(v) for k, v in spec["env"].items()}
        if isinstance(spec.get("env"), dict)
        else {}
    )
    kwargs: Dict[str, Any] = {"timeout_seconds": int(timeout)}
    if spec.get("url"):
        kwargs["url"] = spec["url"]
        if spec.get("transport"):
            kwargs["transport"] = spec["transport"]
    elif os.name == "nt":
        kwargs["server_params"] = _windows_stdio_params(str(spec["command"]), env)
    else:
        kwargs["command"] = str(spec["command"])
        if env:
            kwargs["env"] = env
    return kwargs


def probe_mcp(ext: McpExtension, timeout: float) -> Tuple[bool, str]:
    """连接一次并立即关闭：返回（成功, 描述）。只测连通性，不注册工具。"""
    from agno.tools.mcp import MCPTools

    spec = ext.spec
    if not isinstance(spec, dict) or not (spec.get("command") or spec.get("url")):
        return False, "声明缺少 command 或 url"

    async def _probe() -> int:
        async with MCPTools(**_session_kwargs(spec, timeout)) as mcp_tools:
            return len(mcp_tools.functions)

    try:
        count = asyncio.run_coroutine_threadsafe(_probe(), _mcp_loop()).result(timeout=timeout + 10)
    except Exception as exc:
        reason = str(exc) or exc.__class__.__name__
        return False, f"连接失败：{reason}"
    return True, f"连接成功，发现 {count} 个工具"


def open_mcp_tools(exts: List[McpExtension], timeout: float) -> Tuple[List[Function], List[str]]:
    """连接启用的 MCP 插件，返回（同步桥接后的 Function 列表, 失败名单）。

    连接失败只记名字不中断启动；桥接超时与连接共用 `timeout`（秒）。
    """
    from agno.tools.mcp import MCPTools

    functions: List[Function] = []
    failed: List[str] = []
    for ext in exts:
        if not ext.enabled:
            continue
        try:
            kwargs = _session_kwargs(ext.spec, timeout)
            mcp_tools, readonly_map = asyncio.run_coroutine_threadsafe(
                _open_mcp(kwargs, MCPTools), _mcp_loop()
            ).result(timeout=timeout + 10)
        except Exception:
            failed.append(ext.name)
            continue
        for raw_name, f in mcp_tools.functions.items():
            f.entrypoint = _bridge(f.entrypoint, timeout)
            f.name = f"mcp_{f.name}"[:64]
            f.requires_confirmation = True
            set_tool_meta(f, read_only=bool(readonly_map.get(raw_name, False)))
            functions.append(f)
    return functions, failed


async def _open_mcp(kwargs: Dict[str, Any], mcp_tools_cls):
    """打开 MCP 会话并保持，同时采集各工具的 `annotations.readOnlyHint` 元数据。"""
    mcp_tools = mcp_tools_cls(**kwargs)
    await mcp_tools.__aenter__()
    # 进入即登记：即使调用方等待超时拿不到返回值，退出清理也能关到它。
    with _sessions_lock:
        _mcp_sessions.append(mcp_tools)
    readonly_map: Dict[str, bool] = {}
    session = getattr(mcp_tools, "session", None)
    if session is not None and hasattr(session, "list_tools"):
        try:
            listed = await session.list_tools()
            items = listed if isinstance(listed, list) else getattr(listed, "tools", ())
            prefix = f"{mcp_tools.tool_name_prefix}_" if getattr(mcp_tools, "tool_name_prefix", None) else ""
            for tool in items or ():
                annotations = getattr(tool, "annotations", None)
                hint = getattr(annotations, "readOnlyHint", None)
                if hint is None and isinstance(annotations, dict):
                    hint = annotations.get("readOnlyHint")
                readonly_map[prefix + tool.name] = hint is True
        except Exception:
            pass
    return mcp_tools, readonly_map


def close_mcp_sessions(timeout: float = 10.0) -> None:
    """关闭全部已打开的 MCP 会话；进程退出清理用，失败不抛、可重复调用。"""
    with _sessions_lock:
        sessions, _mcp_sessions[:] = _mcp_sessions[:], []
    if not sessions:
        return
    loop = _mcp_loop()
    for mcp_tools in sessions:
        try:
            asyncio.run_coroutine_threadsafe(
                mcp_tools.__aexit__(None, None, None), loop
            ).result(timeout=timeout)
        except Exception:
            pass


def force_close_mcp_sessions(timeout: float = 0.5) -> None:
    """强退路径的有界 MCP 关停：短超时内尽力关闭，绝不因卡死服务阻塞退出。"""
    close_mcp_sessions(timeout=timeout)


def add_mcp_server(name: str, *, command: str = "", url: str = "") -> Path:
    """在用户扩展目录新建 `<name>/extension.toml`（[mcp] 段）；返回声明文件路径。

    名称非法或目录已存在时抛 ValueError；`url` 与 `command` 至少给一个，url 优先。
    """
    if not MCP_NAME_PATTERN.fullmatch(name or ""):
        raise ValueError("名称只能用字母、数字与 . _ -，且以字母或数字开头")
    if not url and not command:
        raise ValueError("需要启动命令或 url")
    base = _base.EXTENSIONS_DIR_DEFAULT / name
    if base.exists():
        raise ValueError(f"{base} 已存在")
    lines = ["[mcp]"]
    if url:
        lines.append(f"url = {_toml_value(url)}")
    else:
        lines.append(f"command = {_toml_value(command)}")
    manifest = base / "extension.toml"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return manifest


def remove_mcp_server(path: Path) -> None:
    """删除用户级 MCP 插件目录（声明与 .disabled 标记一并移除）。"""
    shutil.rmtree(path)


def mcp_timeout(settings: SettingsLike) -> float:
    try:
        return float(settings.get("extensions.mcp_timeout"))
    except Exception:
        return MCP_CALL_TIMEOUT_FALLBACK
