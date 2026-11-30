"""Boundary：只声明「允许什么」与「隔离到什么范围」，以及动作要不要拦的判定规则。

- 不装配工具对象（装配在 `tools.assemble`）。
- 不读取配置（配置在 `config`；这里只接受调用方给出的基准目录）。
- 隔离以值对象表达，不写死执行方式：当前由调用方把它落实到工具参数上，
  未来沙箱接入时消费同一份声明。
- `judge` 是拦截规则的纯规则层：只拦危险动作与改动可写范围之外，其余放行。

替换点：`resolve_policy` 是纯函数，签名即 `PolicySource`。调用方可以换成
自己的实现（例如沙箱插件返回自带隔离句柄的策略），不必改工具或运行时。
"""

import json
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, FrozenSet, Mapping, Optional, Tuple

from .dangerous_command import dangerous_command, dangerous_powershell_script

MODE_READ = "read-only"
MODE_WRITE = "workspace-write"
MODE_FULL = "danger-full-access"
MODES = [MODE_READ, MODE_WRITE, MODE_FULL]

# 能力名是两个面之间唯一的共享词汇，与 `tools.assemble` 的装配键一致。
CAP_READ, CAP_LIST, CAP_GREP, CAP_FIND = "read", "list", "grep", "find"
CAP_WRITE, CAP_EDIT, CAP_MOVE, CAP_DELETE = "write", "edit", "move", "delete"
CAP_SHELL, CAP_POWERSHELL = "shell", "powershell"
CAP_WEB_SEARCH = "web_search"

# ── 拦截规则 ────────────────────────────────────────────────────────────────
# 判定结论：放行（allow），或需要拦截（confirm）——有审批通道就问用户，没有就拒绝。
JUDGE_ALLOW = "allow"
JUDGE_CONFIRM = "confirm"

# 读类工具：不限位置，不参与判定。
READ_TOOLS = frozenset({"read_file", "list_files", "grep", "find"})
# 写类工具 → 参数里携带目标路径的键（与 Agno Workspace 的工具签名一致）。
_WRITE_PATH_ARGS: dict = {
    "write_file": ("path",),
    "edit_file": ("path",),
    "move_file": ("src", "dst"),
    "delete_file": ("path",),
}
WRITE_TOOLS = frozenset(_WRITE_PATH_ARGS)
SHELL_TOOLS = frozenset({"run_shell_command", "run_powershell"})
# 参与判定的工具：写类与命令类。主会话里它们都先暂停，由决议处逐调用判定。
JUDGED_TOOLS = WRITE_TOOLS | SHELL_TOOLS

# 工作区内默认只读的子目录：可读，写入需要审批。
READONLY_SUBDIRS = (".git", ".agents", ".aws")


def _resolve_from(path_value: Any, base: Path) -> Path:
    """目标路径：相对路径按启动目录解析；不展开 `~`，与工具执行一致。"""
    candidate = Path(str(path_value))
    if not candidate.is_absolute():
        candidate = base / candidate
    return candidate.resolve()


def writable_roots(base: Path) -> Tuple[Path, ...]:
    """可写范围：工作区、`/tmp`、系统临时目录。"""
    roots = []
    for root in (base, Path("/tmp"), Path(tempfile.gettempdir())):
        resolved = Path(root).resolve()
        if resolved not in roots:
            roots.append(resolved)
    return tuple(roots)


def can_write(target: Path, base: Path) -> bool:
    """目标路径能否直接写入：落在可写范围内，且不在工作区的只读子目录里。"""
    target = Path(target).resolve()
    workspace = Path(base).resolve()
    try:
        parts = target.relative_to(workspace).parts
    except ValueError:
        parts = ()
    if parts and parts[0].casefold() in READONLY_SUBDIRS:
        return False
    return any(target.is_relative_to(root) for root in writable_roots(workspace))


def judge(name: str, args: Any, base: Path, mode: str = MODE_WRITE) -> Tuple[str, Optional[str]]:
    """动作要不要拦：返回 (判定, 理由)。

    读类工具一律放行；写类工具看目标是否都在可写范围内；命令类看是否命中危险清单；
    其余工具无判定规则，按需要拦截处理。`danger-full-access` 不拦写类，只拦危险命令。
    """
    if name in READ_TOOLS:
        return JUDGE_ALLOW, None
    values = args if isinstance(args, Mapping) else {}
    if name in WRITE_TOOLS:
        if mode == MODE_FULL:
            return JUDGE_ALLOW, None
        outside = [
            str(values.get(key))
            for key in _WRITE_PATH_ARGS[name]
            if values.get(key) and not can_write(_resolve_from(values.get(key), Path(base)), Path(base))
        ]
        if outside:
            return JUDGE_CONFIRM, "写入可写范围之外：" + "，".join(outside)
        return JUDGE_ALLOW, None
    if name == "run_shell_command":
        argv = values.get("args")
        reason = dangerous_command(argv) if isinstance(argv, (list, tuple)) else None
    elif name == "run_powershell":
        command = values.get("command")
        reason = dangerous_powershell_script(command) if isinstance(command, str) and command else None
    else:
        return JUDGE_CONFIRM, "没有这个工具的判定规则"
    return (JUDGE_CONFIRM, reason) if reason else (JUDGE_ALLOW, None)


@dataclass(frozen=True)
class Isolation:
    """隔离范围：文件工具的根、命令的工作目录。

    这里只描述「范围」，不描述「怎么拦」。`file_root` 是文件工具的根；
    `command_cwd` 是启动目录——相对路径的解析起点、命令的工作目录，也是可写范围里的工作区。
    沙箱接入后由沙箱消费同一份声明。
    """

    file_root: Path
    command_cwd: Path


@dataclass(frozen=True)
class ModePolicy:
    """一种权限模式下的完整声明。"""

    capabilities: FrozenSet[str]
    confirm_tools: FrozenSet[str]
    isolation: Isolation


def resolve_policy(mode: str, base: Optional[Path] = None) -> ModePolicy:
    """默认实现：三种模式的声明。`base` 是调用方给出的基准目录，缺省为 cwd。"""
    base = Path(base) if base is not None else Path.cwd()
    if mode == MODE_READ:
        return ModePolicy(
            capabilities=frozenset({CAP_READ, CAP_LIST, CAP_GREP, CAP_FIND, CAP_WEB_SEARCH}),
            confirm_tools=frozenset(),
            isolation=Isolation(file_root=base, command_cwd=base),
        )
    if mode == MODE_WRITE:
        # 写类与命令类都先暂停，由决议处逐调用判定：写目标都在可写范围内、
        # 命令未命中危险清单的自动放行，其余问用户。文件工具的根放开到文件系统根，
        # 能不能写由判定决定，工具层不再拦。
        return ModePolicy(
            capabilities=frozenset(
                {CAP_READ, CAP_LIST, CAP_GREP, CAP_FIND, CAP_WRITE, CAP_EDIT, CAP_MOVE,
                 CAP_SHELL, CAP_POWERSHELL, CAP_WEB_SEARCH}
            ),
            confirm_tools=JUDGED_TOOLS,
            isolation=Isolation(file_root=Path("/"), command_cwd=base),
        )
    if mode == MODE_FULL:
        # 其余动作不拦；命令类仍先暂停，只为拦下危险命令。
        return ModePolicy(
            capabilities=frozenset(
                {CAP_READ, CAP_LIST, CAP_GREP, CAP_FIND, CAP_WRITE, CAP_EDIT, CAP_MOVE,
                 CAP_DELETE, CAP_SHELL, CAP_POWERSHELL, CAP_WEB_SEARCH}
            ),
            confirm_tools=SHELL_TOOLS,
            isolation=Isolation(file_root=Path("/"), command_cwd=base),
        )
    raise KeyError(f"未知权限模式：{mode}")


# 调用方可以换成自己的实现来替换权限/隔离声明（如沙箱插件）。
PolicySource = Callable[[str, Optional[Path]], ModePolicy]

# 自家但改动用户配置的工具：安装的是后续会话执行的代码，任何模式与策略下必问。
ALWAYS_ASK_TOOLS = frozenset({"create_plugin", "create_skill"})


def capabilities(mode: str) -> FrozenSet[str]:
    """该模式允许的能力名集合。"""
    return resolve_policy(mode).capabilities


def confirm_tools(mode: str) -> FrozenSet[str]:
    """该模式下先暂停、由决议处逐调用判定的工具名。"""
    return resolve_policy(mode).confirm_tools


def root(mode: str) -> Path:
    """文件类工具的根：workspace-write 与 danger-full-access 为 /，read-only 为 cwd。"""
    return resolve_policy(mode).isolation.file_root


def isolation(mode: str, base: Optional[Path] = None) -> Isolation:
    """该模式的隔离范围声明。"""
    return resolve_policy(mode, base).isolation


def signature(tool_name: str, args) -> str:
    """审批签名的键：工具名 + 参数（键序无关）。

    「什么算同一次批准」是策略，归本层；「怎么问、记不记得」是界面，归 `cli`。
    """
    if not args:
        return tool_name
    return f"{tool_name}:{json.dumps(args, sort_keys=True, ensure_ascii=False)}"


