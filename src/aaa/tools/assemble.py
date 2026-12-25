"""统一工具装配：三模式下始终装配完整内置工具目录，不再按权限模式裁剪。

- 内置文件工具在进程内消费 `SandboxPolicy` 做写校验；
- 前后台命令与 PowerShell 经 `Sandbox` 落实 OS 级写隔离；
- 写类与命令类工具均挂 Agno 确认暂停，由外层决议处按权限轴 × 交互偏好轴判定。
"""

from pathlib import Path
from typing import Collection, Dict, List, Optional, Set

from ..boundary.policy import JUDGED_TOOLS, SandboxPolicy
from ..sandbox import Sandbox
from .builtin.files import workspace_tool
from .builtin.powershell import PowerShellTools, find_powershell
from .builtin.processes import ProcessTools
from .builtin.todos import todo_add, todo_done, todo_list, todo_start


def build_tools(
    *,
    policy: SandboxPolicy,
    cwd: Optional[Path] = None,
    sandbox: Optional[Sandbox] = None,
    confirm_tools: Collection[str] = JUDGED_TOOLS,
    changed: Optional[Set[str]] = None,
    file_caps: Optional[Dict[str, int]] = None,
    shell_timeout: Optional[int] = None,
    shell_output_bytes: Optional[int] = None,
    shell_tail: Optional[int] = None,
    vision: Optional[bool] = None,
    include_todos: bool = True,
    include_jobs: bool = True,
) -> list:
    """装配统一内置工具列表。"""
    confirms = set(confirm_tools)
    base = Path(cwd).resolve() if cwd is not None else Path.cwd().resolve()
    tools: list = []
    if include_todos:
        tools.extend([todo_add, todo_list, todo_done, todo_start])
    tools.extend([
        workspace_tool(
            policy,
            base=base,
            file_caps=file_caps,
            changed=changed,
            vision=vision,
        ),
        ProcessTools(
            base_dir=base,
            timeout_seconds=shell_timeout,
            max_output_bytes=shell_output_bytes,
            default_tail=shell_tail,
            policy=policy,
            sandbox=sandbox,
            include_jobs=include_jobs,
            requires_confirmation_tools=[
                name for name in ("run_shell_command",) if name in confirms
            ],
        ),
    ])
    if find_powershell() is not None:
        tools.append(
            PowerShellTools(
                timeout_seconds=shell_timeout,
                max_output_bytes=shell_output_bytes,
                default_tail=shell_tail,
                base_dir=base,
                policy=policy,
                sandbox=sandbox,
                requires_confirmation_tools=[
                    name for name in ("run_powershell",) if name in confirms
                ],
            )
        )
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
