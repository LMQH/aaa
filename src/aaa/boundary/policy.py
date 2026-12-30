"""Boundary：声明正交的权限约束轴（`SandboxPolicy`）与交互偏好轴（`ApprovalPolicy`），
维护危险命令清单、单次审批覆盖令牌与调用前拦截判定 `judge`。

- 不装配工具对象（装配在 `tools.assemble`）。
- 不读取配置（配置在 `config`；基准目录由调用方传入）。
- 不执行命令或读写磁盘（子进程隔离在 `sandbox`，文件工具在 `tools` 进程内消费同一策略）。
"""

import json
import os
import tempfile
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Mapping, Optional, Tuple
from weakref import finalize

from .critical_path import Paths
from .dangerous_command import (
    dangerous_command,
    dangerous_powershell_script,
    git_init_command,
    git_init_powershell_script,
)

# ── 权限约束轴（沙箱边界）────────────────────────────────────────────────────
MODE_READ = "read-only"
MODE_WRITE = "workspace-write"
MODE_FULL = "danger-full-access"
DEFAULT_MODE = MODE_WRITE
MODES = [MODE_READ, MODE_WRITE, MODE_FULL]

_MODE_RANK = {
    MODE_READ: 0,
    MODE_WRITE: 1,
    MODE_FULL: 2,
}

# ── 交互偏好轴（人工参与度，与权限轴正交；静默绝不扩权）────────────────────────
APPROVAL_HITL = "hitl"
APPROVAL_ON_REQUEST = "on-request"
APPROVAL_NEVER = "never"
APPROVAL_POLICIES = [APPROVAL_HITL, APPROVAL_ON_REQUEST, APPROVAL_NEVER]

# ── 拦截判定结果 ─────────────────────────────────────────────────────────────
JUDGE_ALLOW = "allow"
JUDGE_CONFIRM = "confirm"
JUDGE_DENY = "deny"

# ── 工具分类 ─────────────────────────────────────────────────────────────────
READ_TOOLS = frozenset({"read_file", "list_files", "grep", "find"})
PASSIVE_BUILTIN_TOOLS = frozenset({
    "todo_add", "todo_list", "todo_start", "todo_done",
    "job_output", "job_kill",
    "wait_agent", "list_delegations", "register_delegation",
    "list_workflows", "register_workflow",
})
_WRITE_PATH_ARGS: Dict[str, Tuple[str, ...]] = {
    "write_file": ("path",),
    "edit_file": ("path",),
    "move_file": ("src", "dst"),
    "delete_file": ("path",),
}
WRITE_TOOLS = frozenset(_WRITE_PATH_ARGS)
SHELL_TOOLS = frozenset({"run_shell_command", "run_powershell"})
# 参与调用前判定的内置工具：写类与命令类。主会话中均先挂 Agno 确认暂停，由决议处按双轴判定。
JUDGED_TOOLS = WRITE_TOOLS | SHELL_TOOLS

# 改动用户全局配置或安装后续会话执行代码的工具：任何权限模式必问（never 档拒绝）。
ALWAYS_ASK_TOOLS = frozenset({"create_plugin", "create_skill"})

# 工作区内默认只读的顶层子目录：可读，写入需要审批或显式提权。
READONLY_SUBDIRS = (".git", ".agents", ".aws", ".aaa")

GIT_INIT_DENY_REASON = (
    "当前受限模式下暂不支持自动执行 git init（macOS/Linux 暂无法仅放行新建 .git "
    "而保持其余目录隔离，不会为此整次解除隔离）；请在终端手动运行 git init，"
    "或显式切换为完全开放模式。"
)

# ── 单次审批覆盖令牌（仅由外层 HITL 决议在用户批准后写入，工具消费一次即销毁）──
approved_overrides: ContextVar[Optional[Dict[str, int]]] = ContextVar(
    "aaa_approved_overrides", default=None,
)


@dataclass(frozen=True)
class OverrideScope:
    """本轮运行的执行身份与策略快照，供无隔离会话放行的执行前全量复核。"""

    session_id: str
    cwd: str
    run_kind: str
    work_mode: str
    mode: str
    approval: str
    sandbox_available: bool


@dataclass(frozen=True)
class DegradedGrant:
    """绑定到单个前台命令与运行身份的无隔离一次性放行令牌。"""

    tool_name: str
    args_key: str
    session_id: str
    cwd: str
    run_kind: str
    work_mode: str
    mode: str
    approval: str
    sandbox_available: bool


active_override_scope: ContextVar[Optional[OverrideScope]] = ContextVar(
    "aaa_active_override_scope", default=None,
)
degraded_overrides: ContextVar[Optional[Dict[str, DegradedGrant]]] = ContextVar(
    "aaa_degraded_overrides", default=None,
)


def _is_degraded_scope_eligible(scope: Optional[OverrideScope]) -> bool:
    return (
        scope is not None
        and scope.run_kind == "main_interactive"
        and scope.work_mode == "default"
        and scope.mode == MODE_WRITE
        and scope.approval == APPROVAL_ON_REQUEST
        and scope.sandbox_available is False
    )


def grant_degraded_override(
    tool_name: str,
    args: Any,
    base: Path,
    scope: Optional[OverrideScope],
) -> bool:
    """仅为符合全部约束的普通前台 shell/PowerShell 签发绑定身份的一次性无隔离令牌。"""
    grants = degraded_overrides.get()
    if grants is None or not _is_degraded_scope_eligible(scope):
        return False
    if tool_name not in SHELL_TOOLS:
        return False
    values = args if isinstance(args, Mapping) else {}
    if values.get("background") or values.get("escalate"):
        return False
    resolved_cwd = str(Path(base).resolve())
    if scope.cwd != resolved_cwd:
        return False
    key = override_key(tool_name, args, base)
    grants[key] = DegradedGrant(
        tool_name=tool_name,
        args_key=key,
        session_id=scope.session_id,
        cwd=resolved_cwd,
        run_kind=scope.run_kind,
        work_mode=scope.work_mode,
        mode=scope.mode,
        approval=scope.approval,
        sandbox_available=False,
    )
    return True


def consume_degraded_override(
    tool_name: str,
    args: Any,
    base: Path,
    *,
    background: bool = False,
    escalate: bool = False,
    sandbox_available: bool,
) -> Optional[bool]:
    """执行前全量复核无隔离令牌；无记录返回 None，命中且全匹配消费返回 True，错配销毁返回 False。"""
    grants = degraded_overrides.get()
    if not grants:
        return None
    key = override_key(tool_name, args, base)
    grant = grants.pop(key, None)
    if grant is None:
        return None
    if tool_name not in SHELL_TOOLS or background or escalate or sandbox_available:
        return False
    scope = active_override_scope.get()
    if not _is_degraded_scope_eligible(scope):
        return False
    resolved_cwd = str(Path(base).resolve())
    return (
        grant.tool_name == tool_name
        and grant.args_key == key
        and grant.session_id == scope.session_id
        and grant.cwd == scope.cwd == resolved_cwd
        and grant.run_kind == scope.run_kind
        and grant.work_mode == scope.work_mode
        and grant.mode == scope.mode
        and grant.approval == scope.approval
        and grant.sandbox_available is False
    )


def grant_override(key: str) -> None:
    """为本轮已获用户批准的越界写/提权/降级命令登记一次有效令牌。"""
    grants = approved_overrides.get()
    if grants is not None:
        grants[key] = grants.get(key, 0) + 1


def consume_override(key: str) -> bool:
    """消费一枚一次性审批覆盖令牌；未获批准返回 False。"""
    grants = approved_overrides.get()
    if not grants:
        return False
    remaining = grants.get(key, 0)
    if remaining <= 0:
        return False
    if remaining == 1:
        grants.pop(key, None)
    else:
        grants[key] = remaining - 1
    return True


def _resolve_path(path_value: Path) -> Path:
    return Path(path_value).resolve()


def _resolve_from(path_value: Any, base: Path) -> Path:
    """目标路径：展开 `~`，相对路径按启动目录解析，最终规范化防符号链接穿越。"""
    candidate = Path(str(path_value)).expanduser()
    if not candidate.is_absolute():
        candidate = base / candidate
    return candidate.resolve()


def _is_same_or_under(target: Path, protected: Path) -> bool:
    if target == protected or target.is_relative_to(protected):
        return True
    parent = protected.parent
    if target.is_relative_to(parent):
        rel = target.relative_to(parent).parts
        if rel and rel[0].casefold() == protected.name.casefold():
            return True
    return False


def writable_roots(base: Path) -> Tuple[Path, ...]:
    """`workspace-write` 的默认可写范围：工作区、`/tmp`、系统临时目录。"""
    roots = []
    for root in (base, Path("/tmp"), Path(tempfile.gettempdir())):
        resolved = Path(root).resolve()
        if resolved not in roots:
            roots.append(resolved)
    return tuple(roots)


@dataclass(frozen=True)
class SandboxPolicy:
    """文件写隔离策略值对象，由命令沙箱与进程内文件工具共同消费。"""

    mode: str
    writable_roots: Tuple[Path, ...] = ()
    readonly_subpaths: Tuple[Path, ...] = ()

    def can_write(self, target: Path) -> bool:
        """目标路径能否直接写入（按规范化路径校验，防符号链接穿越）。"""
        if self.mode == MODE_FULL:
            return True
        if self.mode == MODE_READ:
            return False
        resolved = _resolve_path(target)
        for protected in self.readonly_subpaths:
            if _is_same_or_under(resolved, protected):
                return False
        return any(resolved.is_relative_to(root) for root in self.writable_roots)


def sandbox_policy(
    mode: str,
    base: Optional[Path] = None,
) -> SandboxPolicy:
    """按权限模式与工作区目录构造不可变 `SandboxPolicy`。"""
    if mode not in _MODE_RANK:
        raise KeyError(f"未知权限模式：{mode}")
    workspace = _resolve_path(Path(base) if base is not None else Path.cwd())
    if mode == MODE_READ:
        return SandboxPolicy(mode=MODE_READ)
    if mode == MODE_FULL:
        return SandboxPolicy(mode=MODE_FULL)
    roots = writable_roots(workspace)
    readonly = tuple(workspace / name for name in READONLY_SUBDIRS)
    return SandboxPolicy(
        mode=MODE_WRITE,
        writable_roots=roots,
        readonly_subpaths=readonly,
    )


def narrow_sandbox_policy(
    parent: SandboxPolicy,
    requested_mode: Optional[str],
    *,
    base: Optional[Path] = None,
) -> SandboxPolicy:
    """子策略单向收窄：允许保持不变或更严，严禁宽于父策略。"""
    if requested_mode is None or requested_mode == parent.mode:
        return parent
    if requested_mode not in _MODE_RANK:
        raise KeyError(f"未知权限模式：{requested_mode}")
    if _MODE_RANK[requested_mode] > _MODE_RANK[parent.mode]:
        raise ValueError(
            f"子沙箱策略不得宽于父策略：parent={parent.mode}, requested={requested_mode}"
        )
    if requested_mode == MODE_READ:
        return SandboxPolicy(mode=MODE_READ)
    workspace = base or (parent.writable_roots[0] if parent.writable_roots else Path.cwd())
    return sandbox_policy(MODE_WRITE, workspace)


def narrow_mode(configured_mode: str, cap_mode: Optional[str]) -> str:
    """按可选角色权限上限收窄模式；未知上限按只读上限处理，绝不放宽。"""
    if configured_mode not in _MODE_RANK:
        raise KeyError(f"未知权限模式：{configured_mode}")
    if not cap_mode:
        return configured_mode
    if cap_mode not in _MODE_RANK:
        return MODE_READ
    return cap_mode if _MODE_RANK[cap_mode] <= _MODE_RANK[configured_mode] else configured_mode


def can_write(target: Path, base: Path) -> bool:
    """便捷校验：目标路径在 `workspace-write` 下能否直接写入。"""
    return sandbox_policy(MODE_WRITE, base).can_write(target)


def override_key(name: str, args: Any, base: Path) -> str:
    """用于单次审批覆盖令牌的规范键：忽略可选默认参数，确保 HITL 与工具侧一致命中。"""
    values = args if isinstance(args, Mapping) else {}
    if name in _WRITE_PATH_ARGS:
        resolved = [
            str(_resolve_from(values[key], Path(base)))
            for key in _WRITE_PATH_ARGS[name]
            if values.get(key)
        ]
        return f"{name}:{'->'.join(resolved)}"
    if name == "run_shell_command":
        argv = values.get("args")
        payload = json.dumps(list(argv) if isinstance(argv, (list, tuple)) else argv, ensure_ascii=False)
        return f"run_shell_command:{payload}"
    if name == "run_powershell":
        return f"run_powershell:{values.get('command', '')}"
    return signature(name, args)


def judge(
    name: str,
    args: Any,
    base: Path,
    mode: str = MODE_WRITE,
    *,
    approval: str = APPROVAL_ON_REQUEST,
    sandbox_available: bool = True,
    policy: Optional[SandboxPolicy] = None,
    read_only_tool: Optional[bool] = None,
    always_ask: bool = False,
) -> Tuple[str, Optional[str]]:
    """调用前双轴拦截判定：返回 `(allow | confirm | deny, 理由)`。

    权限轴（`SandboxPolicy`）决定物理边界，交互偏好轴（`ApprovalPolicy`）决定是否打断人；
    铁律：静默绝不扩权——`never` 档对任何越界、危险、提权、未声明只读外部工具或降级命令一律 `deny`。
    """
    if approval not in APPROVAL_POLICIES:
        raise KeyError(f"未知交互偏好：{approval}")
    effective = policy or sandbox_policy(mode, base)
    values = args if isinstance(args, Mapping) else {}

    def ask_or_deny(reason: str) -> Tuple[str, str]:
        if approval == APPROVAL_NEVER:
            return JUDGE_DENY, reason
        return JUDGE_CONFIRM, reason

    if always_ask or name in ALWAYS_ASK_TOOLS:
        return ask_or_deny("修改用户配置或安装可执行扩展")

    if name in READ_TOOLS or name in PASSIVE_BUILTIN_TOOLS:
        return JUDGE_ALLOW, None

    if name == "delete_file" and values.get("path"):
        hit = Paths.current(cwd=base, home=Path.home(), workspace=base).check(str(values["path"]), expand_home=True)
        if hit:
            return ask_or_deny(str(hit))

    if name in WRITE_TOOLS:
        outside = [
            str(values.get(key))
            for key in _WRITE_PATH_ARGS[name]
            if values.get(key) and not effective.can_write(_resolve_from(values.get(key), Path(base)))
        ]
        if outside:
            prefix = "read-only 模式下禁止写入：" if effective.mode == MODE_READ else "写入可写范围之外："
            return ask_or_deny(prefix + "，".join(outside))
        if approval == APPROVAL_HITL:
            return JUDGE_CONFIRM, "HITL 模式下写操作需确认"
        return JUDGE_ALLOW, None

    if name in SHELL_TOOLS:
        paths = dict(cwd=base, home=Path.home(), workspace=base, windows=os.name == "nt")
        if name == "run_shell_command":
            argv = values.get("args")
            danger = dangerous_command(argv, **paths) if isinstance(argv, (list, tuple)) else None
        else:
            command = values.get("command")
            danger = dangerous_powershell_script(command, **paths) if isinstance(command, str) and command else None
        if danger:
            if values.get("background"):
                return JUDGE_DENY, str(danger)
            return ask_or_deny(str(danger))

        if effective.mode != MODE_FULL:
            is_win = os.name == "nt"
            if name == "run_shell_command":
                argv = values.get("args")
                is_git_init = isinstance(argv, (list, tuple)) and git_init_command(argv, windows=is_win)
            else:
                command = values.get("command")
                is_git_init = isinstance(command, str) and bool(command) and git_init_powershell_script(command)
            if is_git_init:
                return JUDGE_DENY, GIT_INIT_DENY_REASON

        if bool(values.get("escalate")):
            justification = str(values.get("justification") or "").strip()
            reason = f"请求在沙箱外提权执行（理由：{justification}）" if justification else "请求在沙箱外提权执行"
            return ask_or_deny(reason)

        if effective.mode != MODE_FULL and not sandbox_available:
            return ask_or_deny("当前环境无 OS 沙箱（降级模式），命令需逐条确认后直接运行")

        if approval == APPROVAL_HITL:
            return JUDGE_CONFIRM, "HITL 模式下命令执行需确认"
        return JUDGE_ALLOW, None

    if name in ("delegate_task", "run_workflow"):
        action = "委派" if name == "delegate_task" else "Workflow 运行"
        if approval == APPROVAL_HITL:
            return JUDGE_CONFIRM, f"HITL 模式下{action}需确认"
        if approval == APPROVAL_NEVER:
            # 彻底静默下子任务自身强制落 never 档且只能单向收窄，降级时由子代理侧拒跑命令；
            # 允许派发以免误伤纯只读或进程内文件受控的子代理。
            return JUDGE_ALLOW, None
        if effective.mode != MODE_FULL and not sandbox_available:
            return JUDGE_CONFIRM, f"当前环境无 OS 沙箱（降级模式），{action}需确认"
        return JUDGE_ALLOW, None

    # 其余外部/MCP/Python 扩展工具
    if effective.mode == MODE_FULL:
        if approval == APPROVAL_HITL:
            return JUDGE_CONFIRM, "HITL 模式下外部工具调用需确认"
        return JUDGE_ALLOW, None
    if read_only_tool is True:
        return JUDGE_ALLOW, None
    return ask_or_deny("沙箱外工具未声明只读，受限模式下需确认")


# 工具只读/必问元数据（按对象 id 索引 + GC 自动清理，兼容不可哈希的 Pydantic Function）。
_TOOL_META: Dict[int, Tuple[Optional[bool], bool]] = {}


def set_tool_meta(fn: Any, *, read_only: Optional[bool] = None, always_ask: bool = False) -> None:
    """登记外部/扩展工具的只读与必问元数据。"""
    key = id(fn)
    _TOOL_META[key] = (read_only, bool(always_ask))
    try:
        finalize(fn, _TOOL_META.pop, key, None)
    except TypeError:
        pass


def get_tool_meta(fn: Any) -> Tuple[Optional[bool], bool]:
    """读取工具元数据；未登记返回 `(None, False)`。"""
    return _TOOL_META.get(id(fn), (None, False))


def signature(tool_name: str, args) -> str:
    """审批签名的键：工具名 + 参数（键序无关）。"""
    if not args:
        return tool_name
    return f"{tool_name}:{json.dumps(args, sort_keys=True, ensure_ascii=False)}"
