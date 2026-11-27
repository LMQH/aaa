"""工具装配：按「能力名清单」把工具装成一个列表。

契约（两个面之间唯一共享的词汇）：
- 能力名：`read` / `list` / `write` / `edit` / `move` / `delete` / `grep` / `find` / `shell` / `powershell`。
- 调用方给出：允许的能力集合、文件根、启动目录、先暂停再逐调用判定的工具名。
本模块不 import `boundary`：它不知道权限模式，也不知道谁决定这些参数。
合并策略与能力的职责在 `runtime`。
"""

from pathlib import Path
from typing import Collection, Dict, List, Optional, Set

from .builtin.files import workspace_tool
from .builtin.powershell import PowerShellTools, find_powershell
from .builtin.processes import ProcessTools
from .builtin.todos import todo_add, todo_done, todo_list, todo_start
from .extensions.weather import WEATHER_TIMEOUT_SECONDS, weather_tool


def build_tools(
    capabilities: Collection[str],
    *,
    root: Path,
    cwd: Optional[Path] = None,
    confirm_tools: Collection[str] = (),
    changed: Optional[Set[str]] = None,
    file_caps: Optional[Dict[str, int]] = None,
    weather_timeout: Optional[int] = None,
    shell_timeout: Optional[int] = None,
    shell_output_bytes: Optional[int] = None,
    shell_tail: Optional[int] = None,
    unrestricted: bool = False,
    readonly_dirs: Collection[str] = (),
    vision: Optional[bool] = None,
) -> list:
    """按能力名装出工具列表。

    Args:
        capabilities: 允许的能力名集合；未列出的能力不会出现在 schema 里。
        root: 文件类工具的根。
        cwd: 启动目录——相对路径的解析起点、grep/find 的默认起点、命令的工作目录；省略时同 `root`。
        confirm_tools: 先挂 Agno 确认暂停的工具名，由宿主在暂停处逐调用判定后放行或询问。
        changed: 跨工具实例共享的改动文件收集器（委派批内汇总用）；省略时不收集。
        unrestricted: 为真时文件工具的读写不受工作区根限制，能否写入由宿主在暂停处判定；排除规则照常生效。
        readonly_dirs: `unrestricted` 下仍可读的工作区顶层只读子目录（写入由宿主在暂停处判定）。
        file_caps / weather_timeout / shell_timeout / shell_output_bytes /
        shell_tail: 数值上限，来自 `config.toml`；省略时用各模块默认值。
    """
    confirms = set(confirm_tools)
    tools: list = [
        weather_tool(weather_timeout or WEATHER_TIMEOUT_SECONDS),
        todo_add, todo_list, todo_done, todo_start,
    ]
    tools.append(
        workspace_tool(root, capabilities, file_caps, base=cwd, changed=changed, unrestricted=unrestricted,
                       readonly_dirs=readonly_dirs, vision=vision),
    )

    if "shell" in capabilities:
        tools.append(
            ProcessTools(
                base_dir=cwd if cwd is not None else root,
                timeout_seconds=shell_timeout,
                max_output_bytes=shell_output_bytes,
                default_tail=shell_tail,
                requires_confirmation_tools=[
                    name for name in ("run_shell_command",) if name in confirms
                ],
            )
        )

    if "powershell" in capabilities and find_powershell() is not None:
        tools.append(
            PowerShellTools(
                timeout_seconds=shell_timeout,
                max_output_bytes=shell_output_bytes,
                default_tail=shell_tail,
                requires_confirmation_tools=[
                    name for name in ("run_powershell",) if name in confirms
                ],
            )
        )
    # 其余确认暂停按工具名统一挂；Agno Workspace 的 allowed/confirm 互斥由
    # allowed 全量 + 事后置位替代。
    for tool in tools:
        functions = getattr(tool, "functions", {})
        async_functions = getattr(tool, "async_functions", {})
        for name, fn in (*functions.items(), *async_functions.items()):
            if name in confirms:
                fn.requires_confirmation = True
    return tools


def tool_names(tools: list) -> List[str]:
    """把装配好的工具展开成模型可见的工具名；提示词据此描述能力，避免与实际工具集分叉。"""
    names: List[str] = []
    for tool in tools:
        functions = getattr(tool, "functions", None)
        if functions:
            names.extend(functions)
        else:
            name = getattr(tool, "name", None) or getattr(tool, "__name__", "")
            if name:
                names.append(name)
    return names
