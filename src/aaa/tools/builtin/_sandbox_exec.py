"""命令类工具（shell / powershell）共享的沙箱准入与执行结果整理辅助。"""

from pathlib import Path
from typing import Any, Callable, Mapping, Optional, Sequence

from ...boundary.policy import (
    MODE_FULL,
    SandboxPolicy,
    consume_override,
    override_key,
)
from ...sandbox import Sandbox

CANCELLED_ERROR = "Error: 已取消（用户停止）"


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
        return True, None
    probe = sandbox.probe()
    if not probe.available:
        if consume_override(key):
            return True, None
        reason = probe.reason or "当前环境无 OS 沙箱"
        return False, f"Error: 沙箱不可用（{reason}），未获逐条批准拒绝执行"
    return False, None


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
        if background_hint and res.reason and "timeout" in res.reason.lower():
            return (
                f"Error: timeout after {timeout_seconds}s. "
                "For long-running commands, call again with background=true and poll job_output."
            )
        return f"Error: {res.reason or '沙箱执行失败'}"
    stdout = res.stdout.decode(encoding, "replace")
    stderr = res.stderr.decode(encoding, "replace")
    if res.exit_code == 0:
        output = stdout
    else:
        output = (stderr or stdout).strip() or f"Error: exit code {res.exit_code}"
    if len(output) > max_output_bytes:
        output = output[:max_output_bytes] + "\n[output truncated]"
    return "\n".join(output.split("\n")[-tail_lines:])
