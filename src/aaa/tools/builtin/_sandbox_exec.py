"""命令类工具（shell / powershell）共享的沙箱准入、前台执行与输出收敛辅助。"""

from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

from ...boundary.policy import (
    MODE_FULL,
    MODE_WRITE,
    SandboxPolicy,
    consume_degraded_override,
    consume_override,
    override_key,
)
from ...sandbox import Sandbox, SandboxResult
from ...sandbox._process import decode_output, run_managed_subprocess

CANCELLED_ERROR = "Error: 已取消（用户停止）"
_TRUNCATED_SUFFIX = "\n[output truncated]"
_BACKGROUND_TIMEOUT_HINT = (
    "For long-running commands, call again with background=true and poll job_output."
)


def cancel_check_for(run_context: Any) -> Optional[Callable[[], bool]]:
    """从 Agno 工具注入的 RunContext 构造取消检查；无 run_id 时返回 None。

    使用 Agno 公开的 `agno.run.cancel.is_cancelled` 查询取消标志，不修改执行路径。
    """
    run_id = getattr(run_context, "run_id", None)
    if not run_id:
        return None
    try:
        from agno.run.cancel import is_cancelled
    except Exception:
        return None
    return lambda: bool(is_cancelled(str(run_id)))


def resolve_command_execution(
    tool_name: str,
    args: Mapping[str, Any],
    *,
    base_dir: Optional[Path],
    policy: Optional[SandboxPolicy],
    sandbox: Optional[Sandbox],
    escalate: bool,
    background: bool = False,
) -> tuple[bool, Optional[str]]:
    """决定本次命令是否跳过 OS 沙箱；返回 `(bypass_sandbox, error_text)`。"""
    if policy is None or policy.mode == MODE_FULL:
        return True, None
    base = Path(base_dir) if base_dir else Path.cwd()
    key = override_key(tool_name, args, base)
    if escalate:
        if consume_override(key):
            return True, None
        return False, "Error: 提权执行未经批准（当前模式下禁止绕过沙箱）"
    if sandbox is None:
        return False, "Error: 未装配 OS 沙箱，受限模式下拒绝执行命令"
    probe = sandbox.probe()
    if not probe.available:
        degraded_ok = consume_degraded_override(
            tool_name,
            args,
            base,
            background=background,
            escalate=escalate,
            sandbox_available=probe.available,
        )
        if degraded_ok is True:
            if policy.mode == MODE_WRITE:
                return True, None
            return False, "Error: 当前权限模式已变化，本会话无隔离放行已失效，请重新确认"
        if degraded_ok is False:
            return False, "Error: 无隔离放行校验未通过（工具、参数、会话、目录或沙箱状态不匹配），已拒绝执行"
        if consume_override(key):
            return True, None
        reason = probe.reason or "当前环境无 OS 沙箱"
        return False, f"Error: 沙箱不可用（{reason}），未获逐条批准拒绝执行"
    return False, None


def truncate_output(output: str, max_output_bytes: int) -> str:
    """按上限截断命令文本输出，避免重复追加截断标记。"""
    if len(output) <= max_output_bytes:
        return output
    if output.endswith(_TRUNCATED_SUFFIX) and len(output) <= max_output_bytes + len(_TRUNCATED_SUFFIX):
        return output
    return output[:max_output_bytes] + _TRUNCATED_SUFFIX


def tail_output(output: str, tail: int) -> str:
    """保留输出末尾 `tail` 行。"""
    return "\n".join(output.split("\n")[-tail:])


def _format_command_result(
    res: SandboxResult,
    *,
    timeout_seconds: int,
    max_output_bytes: int,
    tail: int,
    encoding: Optional[str] = None,
    timeout_hint: Optional[str] = None,
    fallback_error: str = "命令执行失败",
) -> str:
    if res.status == "cancelled":
        return CANCELLED_ERROR
    if res.status == "denied":
        return (
            f"Error: {res.reason or '沙箱拒绝写入'}。"
            "如需在沙箱外执行，请在下一次调用显式传 escalate=true 并附 justification 理由申请审批。"
        )
    if res.status == "unavailable":
        return f"Error: 沙箱不可用（{res.reason or '未知原因'}）"
    if res.status == "failed":
        if res.reason and "timeout" in res.reason.lower():
            if timeout_hint:
                return f"Error: timeout after {timeout_seconds}s. {timeout_hint}"
            return f"Error: timeout after {timeout_seconds}s"
        return f"Error: {res.reason or fallback_error}"
    stdout = decode_output(res.stdout, encoding)
    stderr = decode_output(res.stderr, encoding)
    if res.exit_code == 0:
        output = stdout
    else:
        output = (stderr or stdout).strip() or f"Error: exit code {res.exit_code}"
    return tail_output(truncate_output(output, max_output_bytes), tail)


def run_via_sandbox(
    sandbox: Sandbox,
    argv: Sequence[str],
    *,
    cwd: Path,
    policy: SandboxPolicy,
    timeout_seconds: int,
    max_output_bytes: int,
    tail_lines: int,
    encoding: str = "utf-8",
    background_hint: bool = False,
    cancel_check: Optional[Callable[[], bool]] = None,
) -> str:
    """经 `Sandbox.run` 执行前台命令并整理截断/拒绝/超时/取消文本。"""
    res = sandbox.run(
        argv, cwd=cwd, policy=policy, timeout=timeout_seconds, cancel_check=cancel_check,
    )
    return _format_command_result(
        res,
        timeout_seconds=timeout_seconds,
        max_output_bytes=max_output_bytes,
        tail=tail_lines,
        encoding=encoding,
        timeout_hint=_BACKGROUND_TIMEOUT_HINT if background_hint else None,
        fallback_error="沙箱执行失败",
    )


def run_foreground_command(
    tool_name: str,
    args_dict: Mapping[str, Any],
    argv: Sequence[str],
    *,
    cwd: Optional[Path],
    policy: Optional[SandboxPolicy],
    sandbox: Optional[Sandbox],
    timeout_seconds: int,
    max_output_bytes: int,
    tail: int,
    escalate: bool = False,
    cancel_check: Optional[Callable[[], bool]] = None,
    timeout_hint: Optional[str] = None,
    encoding: Optional[str] = None,
) -> str:
    """统一执行前台命令（准入裁决 -> 沙箱或受管直跑 -> 终态与输出收敛）。"""
    bypass, err = resolve_command_execution(
        tool_name,
        args_dict,
        base_dir=cwd,
        policy=policy,
        sandbox=sandbox,
        escalate=escalate,
    )
    if err:
        return err
    cwd_path = Path(cwd) if cwd else Path.cwd()
    if not bypass and sandbox is not None and policy is not None:
        res = sandbox.run(
            argv,
            cwd=cwd_path,
            policy=policy,
            timeout=timeout_seconds,
            cancel_check=cancel_check,
        )
        return _format_command_result(
            res,
            timeout_seconds=timeout_seconds,
            max_output_bytes=max_output_bytes,
            tail=tail,
            encoding=encoding,
            timeout_hint=timeout_hint,
            fallback_error="沙箱执行失败",
        )
    res = run_managed_subprocess(
        argv,
        cwd=cwd_path if cwd is not None else None,
        timeout=timeout_seconds,
        max_output_bytes=max_output_bytes,
        cancel_check=cancel_check,
    )
    return _format_command_result(
        res,
        timeout_seconds=timeout_seconds,
        max_output_bytes=max_output_bytes,
        tail=tail,
        encoding=encoding,
        timeout_hint=timeout_hint,
        fallback_error="命令执行失败",
    )
