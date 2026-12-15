"""Bind local delegation tools to a host's model and permission scope."""

import asyncio
import logging
import os
import re
import shutil
import signal
import subprocess
import sys
from contextvars import ContextVar
from functools import wraps
from inspect import iscoroutinefunction
from pathlib import Path
from typing import Callable, Optional, Union

from agno.agent import Agent
from agno.run import RunContext
from agno.run.cancel import is_cancelled
from agno.team import Team, TeamMode
from agno.tools.function import Function
from agno.workflow import Condition, Parallel, Step, StepInput, StepOutput, Workflow

from .. import roles as role_lib
from ..boundary.policy import (
    APPROVAL_NEVER,
    JUDGE_ALLOW,
    JUDGED_TOOLS,
    MODE_FULL,
    MODE_READ,
    MODE_WRITE,
    SandboxPolicy,
    get_tool_meta,
    judge,
    narrow_sandbox_policy,
    sandbox_policy,
    signature,
)
from ..config.paths import LOG_DIR
from ..model.catalog import ModelRef, Resolved, resolve_of, vision_of
from ..model.governance import (
    CHAT_TABLES,
    ROLE_SUBAGENT,
    SERVICE_AGENT,
    THINKING_DEFAULT,
    THINKING_LEVELS,
    ModelGovernance,
    ModelTargetUnavailableError,
    ResolvedTarget,
    TableEntry,
    default_governance,
    merge_model_channels,
    resolve_role,
    resolve_table,
)
from ..model.provider import MODEL_KIND_CHAT
from ..sandbox import Sandbox, SandboxResult, default_sandbox
from .delegation_live_log import create_live_transcripts
from .delegation_registry import (
    DelegationRegistry,
    collect_bundle_scripts,
    encode,
    validate,
)
from .roles import role_skill_text

SAVE_TOOL = "save_delegation"
DELEGATE_TOOL = "delegate_task"
WAIT_TOOL = "wait_agent"
LOGS_ROOT = LOG_DIR

# 批量质量门：批量派发在任何子任务创建之前拒绝占位任务、未展开的模板与过短的任务描述。
# 只对两项及以上的批量生效；重复的任务描述有意放行（同一问题多解是合法用法）。
_PLACEHOLDER_INPUT_RE = re.compile(r"^(todo|task\s*\d+)$", re.IGNORECASE)
_TEMPLATE_MARKER_RE = re.compile(
    r"<[A-Za-z][A-Za-z0-9]*(?:[ _-][A-Za-z0-9]+)+>"
    r"|\{[A-Za-z][A-Za-z0-9]*(?:[ _-][A-Za-z0-9]+)+\}"
)
_MIN_BATCH_INPUT_CHARS = 8

# Only the outer host's interactive HITL handler can grant a write for this run.
save_approvals: ContextVar[dict[str, int] | None] = ContextVar("delegation_save_approvals", default=None)
parent_run_id: ContextVar[str | None] = ContextVar("delegation_parent_run_id", default=None)
# 委派确认概览的归属提示：(user_id, session_id)，由宿主在运行开始时设置。
batch_owner: ContextVar[tuple[str, str] | None] = ContextVar("delegation_batch_owner", default=None)
_logger = logging.getLogger(__name__)


def _owner(context):
    return (context.user_id or "", context.session_id)


def _functions(tools):
    return {fn.name: fn for tool in tools for fn in (
        tool.functions.values() if hasattr(tool, "functions") else
        (tool if isinstance(tool, Function) else Function.from_callable(tool),)
    )}


def _validate_batch_tasks(tasks: list) -> str | None:
    """批量质量门：返回拒绝理由，通过时返回 None。"""
    if len(tasks) < 2:
        return None
    for index, task in enumerate(tasks):
        text = str(task.get("input", "")).strip() if isinstance(task, dict) else ""
        placeholder = _PLACEHOLDER_INPUT_RE.match(" ".join(text.lower().split()))
        if placeholder:
            return f"任务 {index} 的 input 是占位符（{text!r}），请换成具体、自足的子任务描述。"
        marker = _TEMPLATE_MARKER_RE.search(text)
        if marker:
            return f"任务 {index} 的 input 含未展开的模板占位（{marker.group(0)!r}），请代入真实值。"
        if len(text) < _MIN_BATCH_INPUT_CHARS:
            return (f"任务 {index} 的 input 过短（{text!r}），请写明要让子任务做什么"
                    f"（至少 {_MIN_BATCH_INPUT_CHARS} 个字符）。")
    return None


def _guard(name, child_policy, base, reasons, *, sandbox_available=True, read_only_tool=None, always_ask=False):
    """子任务固定落入彻底静默硬拒（APPROVAL_NEVER），需要拦截的动作直接拒绝并回填理由。"""
    def check(function_call, arguments):
        verdict, reason = judge(
            name, arguments, base, child_policy.mode,
            approval=APPROVAL_NEVER,
            sandbox_available=sandbox_available,
            policy=child_policy,
            read_only_tool=read_only_tool,
            always_ask=always_ask,
        )
        if verdict != JUDGE_ALLOW:
            text = f"{name} 未执行（子任务没有审批通道）：{reason}"
            reasons.append(text)
            return text
        return function_call(**arguments)
    return check


def _unavailable(name, reasons):
    """非边界工具的旧语义：需要用户确认的第三方动作，子任务不执行。"""
    def check(function_call, arguments):
        reason = f"{name} 需要用户确认；子任务不执行该动作"
        reasons.append(reason)
        return reason
    return check


def _log_tool(name, writer):
    """子任务工具的实时日志钩子：纯侧信道，只写日志文件，不碰消息内容。"""
    async def check(function_call, arguments):
        if writer is None:
            return await function_call(**arguments)
        writer.tool_call(name, arguments)
        result = await function_call(**arguments)
        writer.tool_result(result)
        return result
    return check


def _offload(entrypoint):
    @wraps(entrypoint)
    async def invoke(**kwargs):
        return await asyncio.to_thread(entrypoint, **kwargs)
    return invoke


def _budgeted_summary(content: str, budget: int, spill: Path):
    """单任务结果超出字符预算时按行对齐保留头 75% 尾 25%，全文落盘，给出回读路径。"""
    if len(content) <= budget:
        return {"content": content}
    try:
        spill.parent.mkdir(parents=True, exist_ok=True)
        spill.write_text(content, encoding="utf-8")
    except OSError:
        spill = None
    head_budget = int(budget * 0.75)
    head, tail = content[:head_budget], content[-(budget - head_budget):]
    cut = head.rfind("\n")
    if cut > head_budget * 0.5:
        head = head[:cut + 1]  # 保留到整行，连同换行
    line_break = tail.find("\n")
    if 0 <= line_break < len(tail) * 0.5:
        tail = tail[line_break + 1:]
    if head and tail and not head.endswith("\n"):
        head = head[:budget - len(tail) - 1] + "\n"
    footer = f"\n[结果超出 {budget} 字符预算，已截断"
    footer += f"；全文见 {spill}，可用 read_file 回读]" if spill is not None else "]"
    result = {"content": head + tail + footer}
    if spill is not None:
        result["summary_spill"] = str(spill)
    return result


def _condition(spec):
    after = spec["after"]
    if "equals" in spec:
        expected = spec["equals"]

        def evaluate_equals(step_input):
            out = step_input.get_step_output(after)
            if out is None or out.content is None:
                return False
            text = str(out.content)
            return text == expected or (expected.strip() != "" and text.strip() == expected.strip())

        return evaluate_equals

    if "status" in spec:
        want_success = spec["status"] == "succeeded"

        def evaluate_status(step_input):
            out = step_input.get_step_output(after)
            if out is None:
                return False
            return bool(out.success) is want_success

        return evaluate_status

    needle = spec["contains"]

    def evaluate_contains(step_input):
        out = step_input.get_step_output(after)
        if out is None or out.content is None:
            return False
        return needle in str(out.content)

    return evaluate_contains


def _run_direct_subprocess(argv, *, cwd: Path, env: dict[str, str], stdin: bytes, timeout: float) -> SandboxResult:
    """`danger-full-access` 模式下的受控子进程执行（超时强杀进程组，无沙箱写拦截）。"""
    kwargs = dict(
        cwd=str(cwd),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if os.name != "nt":
        kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen(list(argv), **kwargs)
    except OSError as exc:
        return SandboxResult(status="failed", reason=str(exc))
    try:
        stdout, stderr = proc.communicate(input=stdin, timeout=timeout)
        return SandboxResult(status="ok", exit_code=proc.returncode, stdout=stdout or b"", stderr=stderr or b"")
    except subprocess.TimeoutExpired:
        try:
            if os.name != "nt":
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
        except ProcessLookupError:
            pass
        proc.communicate()
        return SandboxResult(status="failed", reason=f"timeout after {timeout}s")


def _resolve_interpreter(script_name: str, explicit: Optional[str]) -> str:
    chosen = explicit
    if chosen is None:
        lowered = script_name.lower()
        chosen = "python" if lowered.endswith(".py") else "sh"
    if chosen == "python":
        return sys.executable
    if chosen == "bash":
        return shutil.which("bash") or "/bin/bash"
    return shutil.which("sh") or "/bin/sh"


def _format_command_output(res: SandboxResult, max_bytes: int, tail_lines: int) -> str:
    stdout = res.stdout.decode("utf-8", "replace")
    stderr = res.stderr.decode("utf-8", "replace")
    if res.exit_code == 0:
        output = stdout if stdout.strip() else stderr
    else:
        parts = [part.rstrip() for part in (stdout, stderr) if part.strip()]
        output = "\n".join(parts) if parts else f"Error: exit code {res.exit_code}"
    if len(output) > max_bytes:
        output = output[:max_bytes] + "\n[output truncated]"
    lines = output.split("\n")
    if len(lines) > tail_lines:
        output = "\n".join(lines[-tail_lines:])
    return output


def _step_result(step):
    if isinstance(step, list):
        return [_step_result(child) for child in step]
    result = {"name": step.step_name, "success": step.success,
              "content": str(step.content) if step.content is not None else None}
    if step.error:
        result["error"] = step.error
    if step.steps:
        result["steps"] = [_step_result(child) for child in step.steps]
    return result


def make_delegation_tools(
    registry: DelegationRegistry, catalog, models, default_model, build_tools, settings,
    mode: str = MODE_READ, base=None, background_runner=None,
    *, parent_policy: SandboxPolicy | None = None, sandbox: Sandbox | None = None,
    sandbox_available: bool = True,
    governance: Optional[Union[ModelGovernance, Callable[[], ModelGovernance]]] = None,
    secret_default_ref: Optional[ModelRef] = None,
    skills=None,
):
    effective_base = Path(base).resolve() if base is not None else Path.cwd().resolve()
    effective_parent = parent_policy or sandbox_policy(mode, effective_base)
    active_sandbox = sandbox if sandbox is not None else default_sandbox()
    effective_secret_default = secret_default_ref or default_model

    def current_governance() -> Optional[ModelGovernance]:
        if callable(governance):
            return governance()
        return governance

    def resolve_actor_target(spec) -> ResolvedTarget:
        active_gov = current_governance()
        if "model" not in spec:
            if active_gov is not None:
                return resolve_role(ROLE_SUBAGENT, active_gov, catalog, effective_secret_default)
            return ResolvedTarget(
                role_id=ROLE_SUBAGENT,
                kind=MODEL_KIND_CHAT,
                service_type=SERVICE_AGENT,
                requested_table=None,
                effective_table=None,
                primary=TableEntry(default_model.provider, default_model.model_id),
                fallbacks=(),
            )
        raw_model = str(spec["model"]).strip()
        lowered = raw_model.lower()
        if lowered in CHAT_TABLES:
            gov = active_gov if active_gov is not None else default_governance()
            return resolve_table(
                lowered, gov, catalog, effective_secret_default,
                service_type=SERVICE_AGENT, role_id=ROLE_SUBAGENT,
            )
        thinking = THINKING_DEFAULT
        resolved = resolve_of(catalog, raw_model, models, kind=MODEL_KIND_CHAT)
        if not isinstance(resolved, Resolved) and ":" in raw_model:
            head, suffix = raw_model.rsplit(":", 1)
            if suffix in THINKING_LEVELS:
                candidate = resolve_of(catalog, head, models, kind=MODEL_KIND_CHAT)
                if isinstance(candidate, Resolved):
                    resolved, thinking = candidate, suffix
        if not isinstance(resolved, Resolved):
            raise ValueError(f"委派模型不在可用 chat 范围或名称不唯一：{spec['model']}")
        return ResolvedTarget(
            role_id=ROLE_SUBAGENT,
            kind=MODEL_KIND_CHAT,
            service_type=SERVICE_AGENT,
            requested_table=None,
            effective_table=None,
            primary=TableEntry(resolved.ref.provider, resolved.ref.model_id, thinking),
            fallbacks=(),
        )

    names = _functions(build_tools()).keys()

    def check_sandbox(child_mode, parent_mode=None):
        enclosing = (
            narrow_sandbox_policy(effective_parent, parent_mode, base=effective_base)
            if parent_mode is not None
            else effective_parent
        )
        narrow_sandbox_policy(enclosing, child_mode, base=effective_base)

    def check_actor(spec, parent_mode=None):
        resolve_actor_target(spec)
        check_sandbox(spec.get("sandbox_mode"), parent_mode)
        unknown = set(spec.get("tools", ())) - names
        if unknown:
            raise ValueError(f"委派工具不可用：{', '.join(sorted(unknown))}")

    def _make_command_executor(wf_name: str, spec: dict, wf_policy: SandboxPolicy, scripts_dir: Optional[Path],
                               reasons: list, writer, cancel_id: Optional[str]):
        label = spec["name"]
        step_policy = narrow_sandbox_policy(wf_policy, spec.get("sandbox_mode"), base=effective_base)
        max_shell = int(settings.get("tools.shell_timeout"))
        step_timeout = float(spec["timeout"]) if "timeout" in spec else float(max_shell)
        effective_timeout = min(step_timeout, float(max_shell))
        max_bytes = int(settings.get("tools.shell_output_bytes"))
        tail_lines = int(settings.get("tools.shell_tail"))
        stdin_mode = spec.get("stdin", "none")
        fail_fast = bool(spec.get("fail_fast", False))

        async def run_command_step(step_input: StepInput) -> StepOutput:
            if cancel_id and is_cancelled(cancel_id):
                return StepOutput(content="步骤未执行：运行已取消", success=False, error="cancelled", stop=True)

            if "command" in spec:
                cmd = spec["command"]
                argv = ["cmd", "/c", cmd] if os.name == "nt" else ["/bin/sh", "-c", cmd]
                verdict, reason = judge(
                    "run_shell_command", {"args": argv}, effective_base, step_policy.mode,
                    approval=APPROVAL_NEVER, sandbox_available=sandbox_available, policy=step_policy,
                )
                if verdict != JUDGE_ALLOW:
                    text = f"command:{label} 未执行（子任务没有审批通道）：{reason}"
                    reasons.append(text)
                    if writer:
                        writer.event("command_denied", f"{label} · {reason[:160]}")
                    return StepOutput(content=text, success=False, error="denied", stop=True)
                summary_cmd = cmd
            else:
                if step_policy.mode != MODE_FULL and not sandbox_available:
                    reason = "当前环境无 OS 沙箱（降级模式），子任务禁止执行脚本"
                    text = f"command:{label} 未执行（子任务没有审批通道）：{reason}"
                    reasons.append(text)
                    if writer:
                        writer.event("command_denied", f"{label} · {reason}")
                    return StepOutput(content=text, success=False, error="denied", stop=True)
                if scripts_dir is None:
                    text = f"command:{label} 执行失败：缺少随包脚本目录"
                    return StepOutput(content=text, success=False, error="missing_scripts_dir", stop=True)
                script_name = spec["script"]
                script_path = scripts_dir / script_name
                interp = _resolve_interpreter(script_name, spec.get("interpreter"))
                argv = [interp, str(script_path), *spec.get("args", ())]
                summary_cmd = f"script:{script_name}"

            step_env = dict(os.environ)
            step_env["AAA_WORKFLOW_NAME"] = wf_name
            step_env["AAA_STEP_NAME"] = label
            if scripts_dir is not None:
                step_env["AAA_SCRIPTS_DIR"] = str(scripts_dir)

            if stdin_mode == "previous":
                raw_in = "" if step_input.previous_step_content is None else str(step_input.previous_step_content)
                stdin_bytes = raw_in.encode("utf-8")
            elif stdin_mode == "input":
                raw_in = str(step_input.get_input_as_string() or "")
                stdin_bytes = raw_in.encode("utf-8")
            else:
                stdin_bytes = b""

            if writer:
                writer.event("command_start", f"{label} · {summary_cmd[:160]}")

            if step_policy.mode == MODE_FULL:
                res = await asyncio.to_thread(
                    _run_direct_subprocess, argv,
                    cwd=effective_base, env=step_env, stdin=stdin_bytes, timeout=effective_timeout,
                )
            else:
                res = await asyncio.to_thread(
                    active_sandbox.run, argv,
                    cwd=effective_base, policy=step_policy, env=step_env, stdin=stdin_bytes, timeout=effective_timeout,
                )

            if res.status == "denied":
                text = f"command:{label} 被 OS 沙箱拒绝：{res.reason or '禁止越界写入'}"
                reasons.append(text)
                if writer:
                    writer.event("command_denied", f"{label} · {text[:160]}")
                return StepOutput(content=text, success=False, error="sandbox_denied", stop=True)
            if res.status in ("unavailable", "failed"):
                text = f"command:{label} 执行失败：{res.reason or res.status}"
                if writer:
                    writer.event("command_failed", f"{label} · {text[:160]}")
                return StepOutput(content=text, success=False, error=res.reason or res.status, stop=True)

            output = _format_command_output(res, max_bytes, tail_lines)
            if res.exit_code == 0:
                if writer:
                    writer.event("command_ok", f"{label} exit=0")
                return StepOutput(content=output, success=True)
            if writer:
                writer.event("command_failed", f"{label} exit={res.exit_code}")
            return StepOutput(
                content=output, success=False, error=f"exit_code={res.exit_code}", stop=fail_fast,
            )

        return run_command_step

    def resolve_source(owner, ref):
        """先查会话/已保存委派定义，未命中时回退共享角色库（角色即可调用身份）。"""
        try:
            return registry.resolve_with_source(owner, ref)
        except ValueError:
            role = role_lib.get_role(str(ref))
            if role is None:
                raise
            bundle = role_lib.role_to_bundle(role)
            body = role_skill_text(role, skills)
            if body:
                bundle["definitions"][role.id]["instructions"] = (
                    (bundle["definitions"][role.id].get("instructions") or "").strip() + "\n\n" + body
                ).strip()
            return bundle, None

    def prepare(owner, ref, reasons, changed, writer=None, *, cancel_id: Optional[str] = None, channels=None):
        bundle, root_saved = resolve_source(owner, ref)
        public = validate(bundle, registry.public, check_actor, check_sandbox=check_sandbox)
        cleanups: list[Callable[[], None]] = []

        def cleanup_all() -> None:
            for fn in reversed(cleanups):
                try:
                    fn()
                except Exception:
                    _logger.exception("清理委派随包脚本临时目录失败")

        def build(package, name, active_parent, saved_entry):
            spec = package["definitions"][name]
            kind = spec["kind"]

            def build_ref(ref, next_parent):
                if ref.startswith("public:"):
                    target = ref.removeprefix("public:")
                    return build(public[target], target, next_parent, target)
                return build(package, ref, next_parent, saved_entry)

            if kind == "workflow":
                wf_policy = narrow_sandbox_policy(active_parent, spec.get("sandbox_mode"), base=effective_base)
                scripts_dir, cleanup = registry.materialize_scripts(package, name, saved_entry=saved_entry)
                if cleanup is not None:
                    cleanups.append(cleanup)

                def step(step_spec):
                    shape = step_spec["kind"]
                    label = step_spec["name"]
                    if shape == "parallel":
                        return Parallel(*(step(child) for child in step_spec["steps"]), name=label)
                    if shape == "condition":
                        return Condition(
                            name=label,
                            evaluator=_condition(step_spec),
                            steps=[step(child) for child in step_spec["then"]],
                            else_steps=[step(child) for child in step_spec.get("else", ())],
                        )
                    if shape == "command":
                        return Step(
                            name=label,
                            executor=_make_command_executor(
                                name, step_spec, wf_policy, scripts_dir, reasons, writer, cancel_id,
                            ),
                            max_retries=0,
                        )
                    return Step(name=label, **{shape: build_ref(step_spec["ref"], wf_policy)})

                return Workflow(name=name, steps=[step(item) for item in spec["steps"]], telemetry=False)
            target = resolve_actor_target(spec)
            if channels is not None:
                merge_model_channels(channels, target)
            selection = target.primary
            child_policy = narrow_sandbox_policy(
                active_parent, spec.get("sandbox_mode"), base=effective_base
            )
            tools = []
            if selected := spec.get("tools"):
                available = _functions(
                    build_tools(
                        changed=changed,
                        vision=vision_of(catalog, selection.provider, selection.model_id),
                        child_policy=child_policy,
                    )
                )
                for tool_name in dict.fromkeys(selected):
                    fn = available[tool_name]
                    hooks = fn.tool_hooks or ()
                    read_only_tool, always_ask = get_tool_meta(fn)
                    if tool_name in JUDGED_TOOLS:
                        # 写类与命令类沿用双轴判定且子任务强制落 never 档，需拦截的直接拒绝。
                        fn.requires_confirmation = False
                        hooks = [
                            _guard(
                                tool_name, child_policy, effective_base, reasons,
                                sandbox_available=sandbox_available,
                            ),
                            *hooks,
                        ]
                    elif read_only_tool is not None or always_ask or tool_name.startswith("mcp_"):
                        fn.requires_confirmation = False
                        hooks = [
                            _guard(
                                tool_name, child_policy, effective_base, reasons,
                                sandbox_available=sandbox_available,
                                read_only_tool=read_only_tool,
                                always_ask=always_ask,
                            ),
                            *hooks,
                        ]
                    elif fn.requires_confirmation:
                        fn.requires_confirmation = False
                        hooks = [_unavailable(tool_name, reasons), *hooks]
                    # 实时日志挂在拦截之外一层：被拒绝的调用同样留下记录。
                    fn.tool_hooks = [_log_tool(tool_name, writer), *hooks]
                    if fn.entrypoint is not None and not iscoroutinefunction(fn.entrypoint):
                        fn.entrypoint = _offload(fn.entrypoint)
                    tools.append(fn)
            child_model = (
                catalog.build_entry(selection)
                if hasattr(catalog, "build_entry")
                else catalog.build(selection.provider, selection.model_id)
            )
            child_fallbacks = [
                catalog.build_entry(entry)
                if hasattr(catalog, "build_entry")
                else catalog.build(entry.provider, entry.model_id)
                for entry in target.fallbacks
            ]
            options = dict(name=name, model=child_model,
                           tools=tools, instructions=spec["instructions"], telemetry=False)
            if kind == "team":
                members = [build_ref(member, child_policy) for member in spec["members"]]
                if spec["mode"] == "tasks":
                    # Agno 3.1.12's execute_task sets status without refreshing dependencies.
                    options["instructions"] += (
                        "\nFor dependent tasks: after a member actually completes a prerequisite, "
                        "call the native update_task_status with its task ID and status completed "
                        "before executing the dependent task. Never mark a failed task completed."
                    )
                return Team(mode=TeamMode(spec["mode"]), members=members, **options)
            return Agent(id=name, fallback_models=child_fallbacks or None, **options)

        try:
            runnable = build(bundle, bundle["entry"], effective_parent, root_saved)
        except BaseException:
            cleanup_all()
            raise
        return runnable, (cleanup_all if cleanups else None)

    def register_delegation(definition: dict, run_context: RunContext) -> str:
        """Register an Agent, Team or Workflow bundle {entry, definitions} in this session. Definitions are keyed by name; use public:name for saved dependencies. Workflow supports deterministic sandboxed command/script steps and private scripts. Prefer table names (fast/default/deep) for model to keep saved definitions portable."""
        try:
            registry.register(_owner(run_context), definition, check_actor, check_sandbox=check_sandbox)
            return encode({"ref": definition["entry"], "saved": False})
        except (ValueError, OSError, KeyError, TypeError, RecursionError) as exc:
            return encode({"error": str(exc)})

    def list_delegations(run_context: RunContext) -> str:
        """List visible delegation entries, available chat model tables (fast/default/deep), selectable child models and tools."""
        active_gov = current_governance()
        gov = active_gov if active_gov is not None else default_governance()
        tables_info = {}
        for table_name in CHAT_TABLES:
            try:
                resolved = resolve_table(
                    table_name, gov, catalog, effective_secret_default,
                    service_type=SERVICE_AGENT, role_id=ROLE_SUBAGENT,
                )
                tables_info[table_name] = {
                    "available": True,
                    "primary": resolved.primary.display,
                    "thinking": resolved.primary.thinking,
                    "fallbacks": len(resolved.fallbacks),
                }
            except (ModelTargetUnavailableError, ValueError):
                tables_info[table_name] = {"available": False, "reason": "未配置"}
        chat_models = [
            ref.display for ref in models
            if not hasattr(catalog, "kind") or catalog.kind(ref.provider, ref.model_id) == MODEL_KIND_CHAT
        ]
        entries = registry.discover(_owner(run_context))
        seen = {row["ref"] for row in entries}
        for role in role_lib.list_roles():
            if role.id in seen:
                continue
            if role.id == "default" and role.builtin and not role_lib.role_path(role.id).is_file():
                continue
            entries.append({
                "ref": role.id,
                "kind": "agent",
                "description": role.description or role.name,
                "saved": True,
            })
        return encode({
            "entries": entries,
            "tables": tables_info,
            "models": chat_models,
            "tools": sorted(names),
        })

    def delegate_task(tasks: list[dict], run_context: RunContext) -> str:
        """Start registered entries in the background. Each item needs ref and full input; returns run IDs, not results."""
        owner = _owner(run_context)
        if not isinstance(tasks, list) or not tasks:
            return encode({"error": "tasks 必须是非空数组"})
        gate = _validate_batch_tasks(tasks)
        if gate:
            return encode({"error": f"批量派发被质量门拒绝：{gate}"})
        parent_id = parent_run_id.get() or run_context.run_id
        if background_runner is None or background_runner.loop is None:
            return encode({"error": "委派运行环境未启动"})
        if not all(owner) or not parent_id or is_cancelled(parent_id):
            return encode({"error": "主会话不可继续派发"})
        directory, writers = create_live_transcripts(tasks, LOGS_ROOT)
        budget = int(settings.get("delegation.summary_max_chars"))
        rows = []

        def submit(index, task, row, writer):
            reasons = []
            changed = set() if mode == MODE_WRITE else None
            channels: dict = {}
            runnable, cleanup = prepare(
                owner, task["ref"], reasons, changed, writer, cancel_id=parent_id, channels=channels,
            )
            if writer:
                writer.event("submitted")

            def finish(output):
                content = str(output.content) if output.content is not None else ""
                status = getattr(output.status, "value", output.status).lower()
                if writer:
                    writer.event(status, content.split("\n", 1)[0][:200])
                steps = {"steps": [_step_result(step) for step in output.step_results or ()]} if isinstance(runnable, Workflow) else {}
                return {
                    **row, "status": status, "run_id": output.run_id,
                    "changed_files": sorted(changed) if changed else [],
                    "refusals": list(dict.fromkeys(reasons)),
                    **steps, **_budgeted_summary(content, budget, directory / f"task-{index}.summary.md"),
                }

            # 交给 Agno 的 run metadata 比返回给模型的行多两项：只供账本把子任务归到主会话并按模型取价。
            metadata = {**row, "aaa_parent_session_id": owner[1], "aaa_model_channels": channels}
            return background_runner.submit(owner, metadata, runnable, task["input"], finish, cleanup=cleanup)

        for index, (task, writer) in enumerate(zip(tasks, writers)):
            row = {"batch_id": directory.name, "index": index, "parent_run_id": parent_id,
                   "ref": task.get("ref") if isinstance(task, dict) else None}
            if writer:
                row["live_log"] = str(writer.path)
            try:
                if (not isinstance(task, dict) or task.keys() != {"ref", "input"}
                        or not isinstance(task["input"], str)):
                    raise ValueError("每项须包含 ref 与文本 input")
                if is_cancelled(parent_id):
                    raise ValueError("主会话已请求取消")
                run_id = submit(index, task, row, writer)
                rows.append({**row, "run_id": run_id, "status": "submitted"})
            except ValueError as exc:
                rows.append({**row, "status": "error", "reason": str(exc)})
            except Exception:
                _logger.exception("后台委派派发失败")
                rows.append({**row, "status": "error", "reason": "派发失败；详见本地日志"})
        status = "submitted" if any(row["status"] == "submitted" for row in rows) else "error"
        return encode({"status": status, "batch_id": directory.name, "tasks": rows})

    def wait_agent(run_context: RunContext, timeout_ms: int | None = None) -> str:
        """Wait for this session's next delegation results, a user interrupt, or timeout. Timeout does not cancel work."""
        maximum = int(settings.get("delegation.wait_max_ms"))
        minimum = min(int(settings.get("delegation.wait_min_ms")), maximum)
        default = int(settings.get("delegation.wait_default_ms"))
        if timeout_ms is not None and timeout_ms > maximum:
            return encode({"error": f"timeout_ms 不得超过 {maximum}"})
        duration = max(minimum, min(default if timeout_ms is None else timeout_ms, maximum))
        if background_runner is None or background_runner.loop is None:
            return encode({"error": "委派运行环境未启动"})
        status, rows = background_runner.wait(_owner(run_context), duration)
        return encode({"status": status, "timeout_ms": duration, "tasks": rows,
                       "changed_files": sorted({path for row in rows for path in row.get("changed_files", ())}),
                       "live_logs": [row["live_log"] for row in rows if "live_log" in row]})

    def save_delegation(definition: dict, run_context: RunContext) -> str:
        """Propose saving this exact registered bundle {entry, definitions} after review. One-offs stay temporary; user confirmation is mandatory."""
        approvals = save_approvals.get()
        key = signature(SAVE_TOOL, {"definition": definition})
        if approvals is None or not approvals.get(key) or is_cancelled(parent_run_id.get() or run_context.run_id):
            return encode({"error": "未获得本次定义保存确认"})
        approvals[key] -= 1
        try:
            registry.save(_owner(run_context), definition)
            role = role_lib.role_from_bundle(definition)
            if role is not None:
                try:
                    role_lib.mark_legacy_processed(registry.path / f"{definition['entry']}.json")
                except OSError:
                    _logger.warning("登记旧 Agent 资产路径失败：%s", role.id)
                if role_lib.get_role(role.id) is None:
                    try:
                        role_lib.save_role(role, creating=True)
                    except role_lib.RoleError:
                        _logger.warning("委派定义已保存，但同步角色库失败：%s", role.id)
            return encode({"ref": definition["entry"], "saved": True})
        except (ValueError, OSError, KeyError, TypeError, RecursionError) as exc:
            return encode({"error": str(exc)})

    save = Function.from_callable(save_delegation)
    save.requires_confirmation = True
    object.__setattr__(save, "save_describer", _describe_save_args)
    delegate_fn = Function.from_callable(delegate_task)
    # 始终挂暂停，交由外层按主会话交互偏好轴与沙箱可用性判定（沙箱可用且静默档零弹窗直放，HITL 或降级态批确认）。
    delegate_fn.requires_confirmation = True
    # Agno Function 是 pydantic 模型，非字段属性必须走 object.__setattr__。
    object.__setattr__(delegate_fn, "batch_describer", _make_describer(registry))
    return [register_delegation, list_delegations, delegate_fn, wait_agent, save]


def _iter_command_steps(steps) -> list[dict]:
    """递归收集 Workflow 步骤树中的全部 command 步骤。"""
    found: list[dict] = []
    for step in steps or ():
        if not isinstance(step, dict):
            continue
        kind = step.get("kind")
        if kind == "command":
            found.append(step)
        elif kind == "parallel":
            found.extend(_iter_command_steps(step.get("steps")))
        elif kind == "condition":
            found.extend(_iter_command_steps(step.get("then")))
            found.extend(_iter_command_steps(step.get("else")))
    return found


def describe_save(definition: dict, detail: bool = False) -> str:
    """`save_delegation` 的人工审阅摘要：入口、命令步骤与随包脚本正文预览。"""
    if not isinstance(definition, dict):
        return "保存委派定义（格式异常，请按 Ctrl-O 查看参数）"
    entry = str(definition.get("entry") or "?")
    defs = definition.get("definitions") if isinstance(definition.get("definitions"), dict) else {}
    entry_spec = defs.get(entry) if isinstance(defs.get(entry), dict) else {}
    kind = str(entry_spec.get("kind") or "?")
    lines = [f"保存委派资产：{entry}（{kind}，共 {len(defs)} 个定义）；批准后落盘至 ~/.aaa/data/delegations/"]

    cmd_summaries: list[str] = []
    for wf_name, spec in defs.items():
        if not isinstance(spec, dict) or spec.get("kind") != "workflow":
            continue
        for step in _iter_command_steps(spec.get("steps")):
            target = f"script:{step['script']}" if "script" in step else f"command:{step.get('command', '')}"
            extra = []
            if step.get("sandbox_mode"):
                extra.append(f"sandbox={step['sandbox_mode']}")
            if step.get("fail_fast"):
                extra.append("fail_fast")
            suffix = f"（{', '.join(extra)}）" if extra else ""
            cmd_summaries.append(f"- [{wf_name}.{step.get('name', '?')}] {target[:120]}{suffix}")
    if cmd_summaries:
        lines.append("确定性命令/脚本步骤：")
        lines.extend(cmd_summaries)

    scripts_map = collect_bundle_scripts(definition)
    if scripts_map:
        max_preview = 24 if detail else 8
        lines.append("随包脚本（落盘为只读文件，运行期校验防篡改；按 Ctrl-O 可查看完整定义）：")
        for wf_name, wf_scripts in scripts_map.items():
            for filename, content in wf_scripts.items():
                body_lines = content.splitlines()
                size = len(content.encode("utf-8"))
                lines.append(f"- {wf_name}/{filename}（{len(body_lines)} 行，{size} 字节）：")
                for raw_line in body_lines[:max_preview]:
                    lines.append(f"    {raw_line[:120]}")
                if len(body_lines) > max_preview:
                    lines.append(f"    … 其余 {len(body_lines) - max_preview} 行（按 Ctrl-O 查看全文）")
    return "\n".join(lines)


def _describe_save_args(args, detail: bool = False) -> str:
    definition = (args or {}).get("definition") if isinstance(args, dict) else None
    return describe_save(definition, detail=detail)


def describe_batch(registry: DelegationRegistry, tasks, detail: bool = False) -> str:
    """委派确认概览：入口名、任务数、声明的工具名、命令步骤与每任务输入的有限摘录。"""
    owner = batch_owner.get()
    limit = 240 if detail else 80
    lines = [f"共 {len(tasks)} 个子任务；批准后本批子代理按主会话的拦截规则执行，需要拦截的动作直接拒绝"]
    for item in tasks:
        item = item if isinstance(item, dict) else {}
        ref = str(item.get("ref") or "?")
        text = str(item.get("input") or "")
        entry, tools, commands = ref, [], []
        if owner is not None:
            try:
                bundle = registry.resolve(owner, ref)
            except Exception:
                role = role_lib.get_role(str(ref))
                bundle = role_lib.role_to_bundle(role) if role is not None else None
            if isinstance(bundle, dict):
                entry = bundle.get("entry", ref) or ref
                defs = bundle.get("definitions") or {}
                for spec in defs.values():
                    if not isinstance(spec, dict):
                        continue
                    tools.extend(spec.get("tools") or ())
                    if spec.get("kind") == "workflow":
                        for cmd_step in _iter_command_steps(spec.get("steps")):
                            if "script" in cmd_step:
                                commands.append(f"script:{cmd_step['script']}")
                            elif "command" in cmd_step:
                                commands.append(f"cmd:{str(cmd_step['command'])[:40]}")
        declared_parts = []
        if tools:
            declared_parts.append("、".join(sorted(set(tools))))
        if commands:
            declared_parts.append("命令步骤：" + "、".join(commands[:6]) + ("…" if len(commands) > 6 else ""))
        declared = "；".join(declared_parts) or "无工具声明"
        ellipsis = "…" if len(text) > limit else ""
        lines.append(f"- {entry}：{declared}；输入：{text[:limit]}{ellipsis}")
    return "\n".join(lines)


def _make_describer(registry: DelegationRegistry):
    def describe(args, detail: bool = False) -> str:
        tasks = (args or {}).get("tasks") or []
        return describe_batch(registry, tasks, detail)
    return describe
