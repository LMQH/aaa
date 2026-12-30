"""把独立 Workflow 定义装配为 Agno 原生 Workflow / Step / Loop / Router / Condition。"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
import sys
from pathlib import Path
from typing import Any, Callable, Optional

from agno.run import RunContext
from agno.run.cancel import is_cancelled
from agno.workflow import (
    Condition,
    HumanReview,
    Loop,
    Parallel,
    Router,
    Step,
    StepInput,
    StepOutput,
    Steps,
    Workflow,
)

from ..boundary.policy import (
    APPROVAL_NEVER,
    JUDGE_ALLOW,
    JUDGE_CONFIRM,
    MODE_FULL,
    judge,
    narrow_sandbox_policy,
)
from ..sandbox import SandboxResult
from ..sandbox._process import run_managed_subprocess
from .definition import (
    compile_condition_evaluator,
    compile_input_schema,
    compile_loop_end_condition,
    compile_router_selector,
    router_else_name,
)

logger = logging.getLogger(__name__)
_TRUNCATED_SUFFIX = "\n[output truncated]"


def to_human_review(raw, kind: str) -> Optional[HumanReview]:
    if not raw:
        return None
    if kind == "parallel":
        # Parallel 不支持暂停字段；校验已拒绝非空暂停字段，这里只保留默认行为。
        return None
    return HumanReview(**raw)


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
    if len(output) > max_bytes and not (
        output.endswith(_TRUNCATED_SUFFIX) and len(output) <= max_bytes + len(_TRUNCATED_SUFFIX)
    ):
        output = output[:max_bytes] + _TRUNCATED_SUFFIX
    lines = output.split("\n")
    if len(lines) > tail_lines:
        output = "\n".join(lines[-tail_lines:])
    return output


class WorkflowAssembler:
    def __init__(
        self,
        definition: dict,
        *,
        registry,
        saved_entry: str | None,
        factory,
        parent_policy,
        reasons: list[str],
        channels: dict,
        changed: Optional[set[str]] = None,
        writer=None,
        cancel_id: Optional[str] = None,
    ):
        self.definition = definition
        self.registry = registry
        self.saved_entry = saved_entry
        self.factory = factory
        self.parent_policy = parent_policy
        self.reasons = reasons
        self.channels = channels
        self.changed = changed
        self.writer = writer
        self.cancel_id = cancel_id
        self.actors = definition.get("actors") or {}
        self.cleanups: list[Callable[[], None]] = []

    # ── 构建入口 ────────────────────────────────────────────────────────────
    def build(self) -> tuple[Workflow, Optional[Callable[[], None]]]:
        runnable = self._build_workflow(self.definition, str(self.definition["name"]), self.parent_policy)
        cleanup = self.cleanup_all if self.cleanups else None
        return runnable, cleanup

    def cleanup_all(self) -> None:
        for fn in reversed(self.cleanups):
            try:
                fn()
            except Exception:
                logger.exception("清理 Workflow 随包脚本临时目录失败")

    def _build_workflow(self, definition: dict, workflow_name: str, parent_policy) -> Workflow:
        base = self.factory.base
        wf_policy = narrow_sandbox_policy(parent_policy, definition.get("sandbox_mode"), base=base)
        scripts_dir, cleanup = self.registry.materialize_scripts(
            self.definition, workflow_name, saved_entry=self.saved_entry,
        )
        if cleanup is not None:
            self.cleanups.append(cleanup)
        steps = [
            self._build_step(step_spec, wf_policy, workflow_name, scripts_dir)
            for step_spec in definition["steps"]
        ]
        kwargs: dict[str, Any] = dict(
            name=workflow_name,
            steps=steps,
            telemetry=False,
            store_events=True,
        )
        if definition.get("description"):
            kwargs["description"] = definition["description"]
        if definition is self.definition and definition.get("inputs") is not None:
            kwargs["input_schema"] = compile_input_schema(definition["inputs"], workflow_name)
        return Workflow(**kwargs)

    def _build_step(self, spec: dict, wf_policy, wf_name: str, scripts_dir: Optional[Path]):
        kind = spec["kind"]
        label = spec["name"]
        hr = to_human_review(spec.get("human_review"), kind)
        if kind in ("agent", "team"):
            actor = self._build_ref(spec["ref"], kind, wf_policy)
            kwargs = {kind: actor}
            if hr is not None:
                kwargs["human_review"] = hr
            return Step(name=label, **kwargs)
        if kind == "workflow":
            nested = self._build_ref(spec["ref"], "workflow", wf_policy)
            kwargs = {"workflow": nested}
            if hr is not None:
                kwargs["human_review"] = hr
            return Step(name=label, **kwargs)
        if kind == "command":
            kwargs = dict(
                name=label,
                executor=self._command_executor(wf_name, spec, wf_policy, scripts_dir),
                max_retries=0,
            )
            if hr is not None:
                kwargs["human_review"] = hr
            return Step(**kwargs)
        if kind == "condition":
            kwargs = dict(
                name=label,
                evaluator=compile_condition_evaluator(spec),
                steps=[self._build_step(child, wf_policy, wf_name, scripts_dir) for child in spec["then"]],
                else_steps=[
                    self._build_step(child, wf_policy, wf_name, scripts_dir)
                    for child in spec.get("else", ())
                ],
            )
            if hr is not None:
                kwargs["human_review"] = hr
            return Condition(**kwargs)
        if kind == "parallel":
            children = [self._build_step(child, wf_policy, wf_name, scripts_dir) for child in spec["steps"]]
            kwargs = {"name": label}
            if hr is not None:
                kwargs["human_review"] = hr
            return Parallel(*children, **kwargs)
        if kind == "loop":
            kwargs = dict(
                name=label,
                max_iterations=int(spec["max_iterations"]),
                steps=[self._build_step(child, wf_policy, wf_name, scripts_dir) for child in spec["steps"]],
                end_condition=compile_loop_end_condition(spec),
            )
            if hr is not None:
                kwargs["human_review"] = hr
            return Loop(**kwargs)
        if kind == "router":
            choices = []
            for route in spec["routes"]:
                route_steps = [
                    self._build_step(child, wf_policy, wf_name, scripts_dir)
                    for child in route["steps"]
                ]
                choices.append(Steps(name=route["name"], steps=route_steps))
            if spec.get("else"):
                else_steps = [
                    self._build_step(child, wf_policy, wf_name, scripts_dir)
                    for child in spec["else"]
                ]
                choices.append(Steps(name=router_else_name(spec), steps=else_steps))
            kwargs = dict(
                name=label,
                choices=choices,
                selector=compile_router_selector(spec),
            )
            if hr is not None:
                kwargs["human_review"] = hr
            return Router(**kwargs)
        raise ValueError(f"不支持的步骤类型：{kind}")

    def _build_ref(self, ref: str, expected_kind: str, parent_policy):
        spec = self.actors.get(ref)
        if spec is not None:
            kind = spec.get("kind")
            if kind != expected_kind:
                raise ValueError(f"执行对象类型不匹配：{ref}")
            if kind == "agent":
                return self.factory.build_private_agent(ref, spec, parent_policy, self.channels, self.changed)
            if kind == "team":
                def build_member(member_ref, next_parent):
                    return self._build_ref(member_ref, "agent", next_parent)

                return self.factory.build_private_team(
                    ref, spec, parent_policy, self.channels, build_member, self.changed,
                )
            if kind == "workflow":
                return self._build_workflow(spec, ref, parent_policy)
        return self.factory.build_external_actor(ref, expected_kind, parent_policy, self.channels, self.changed)

    def _command_executor(self, wf_name: str, spec: dict, wf_policy, scripts_dir: Optional[Path]):
        label = spec["name"]
        base = self.factory.base
        settings = self.factory.settings
        sandbox_available = bool(self.factory.sandbox_available)
        approval_mode = self.factory.approval
        ask_approval = getattr(self.factory, "ask_approval", None)
        step_policy = narrow_sandbox_policy(wf_policy, spec.get("sandbox_mode"), base=base)
        max_shell = int(settings.get("tools.shell_timeout"))
        step_timeout = float(spec["timeout"]) if "timeout" in spec else float(max_shell)
        effective_timeout = min(step_timeout, float(max_shell))
        max_bytes = int(settings.get("tools.shell_output_bytes"))
        tail_lines = int(settings.get("tools.shell_tail"))
        stdin_mode = spec.get("stdin", "none")
        fail_fast = bool(spec.get("fail_fast", False))
        reasons = self.reasons
        writer = self.writer
        cancel_id = self.cancel_id

        def event(kind, message):
            if writer:
                writer.event(kind, message)

        def denied_text(reason: str) -> str:
            prefix = "（子任务没有审批通道）" if approval_mode == APPROVAL_NEVER else ""
            return f"command:{label} 未执行{prefix}：{reason}"

        async def run_command_step(
            step_input: StepInput,
            run_context: Optional[RunContext] = None,
        ) -> StepOutput:
            ctx_run_id = getattr(run_context, "run_id", None) if run_context is not None else None
            cancel_ids = tuple(dict.fromkeys(str(cid) for cid in (cancel_id, ctx_run_id) if cid))
            cancel_check: Optional[Callable[[], bool]] = (
                (lambda: any(is_cancelled(cid) for cid in cancel_ids)) if cancel_ids else None
            )
            if cancel_check is not None and cancel_check():
                return StepOutput(content="步骤未执行：运行已取消", success=False, error="cancelled", stop=True)

            if "command" in spec:
                cmd = spec["command"]
                argv = ["cmd", "/c", cmd] if os.name == "nt" else ["/bin/sh", "-c", cmd]
                verdict, reason = judge(
                    "run_shell_command", {"args": argv}, base, step_policy.mode,
                    approval=approval_mode, sandbox_available=sandbox_available, policy=step_policy,
                )
                if verdict == JUDGE_CONFIRM and ask_approval is not None:
                    approved = await asyncio.to_thread(
                        ask_approval, f"command:{label}", {"command": cmd}, reason,
                    )
                    if approved:
                        verdict = JUDGE_ALLOW
                    else:
                        verdict, reason = "deny", "用户拒绝"
                if verdict != JUDGE_ALLOW:
                    reason = reason or "未获批准"
                    text = denied_text(reason)
                    reasons.append(text)
                    event("command_denied", f"{label} · {reason[:160]}")
                    return StepOutput(content=text, success=False, error="denied", stop=True)
                summary_cmd = cmd
            else:
                if step_policy.mode != MODE_FULL and not sandbox_available:
                    reason = "当前环境无 OS 沙箱（降级模式），子任务禁止执行脚本"
                    text = denied_text(reason)
                    reasons.append(text)
                    event("command_denied", f"{label} · {reason}")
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

            event("command_start", f"{label} · {summary_cmd[:160]}")
            if step_policy.mode == MODE_FULL:
                res = await asyncio.to_thread(
                    run_managed_subprocess,
                    argv,
                    cwd=base,
                    env=step_env,
                    stdin_data=stdin_bytes,
                    timeout=effective_timeout,
                    max_output_bytes=max_bytes,
                    cancel_check=cancel_check,
                )
            else:
                res = await asyncio.to_thread(
                    self.factory.sandbox.run,
                    argv,
                    cwd=base,
                    policy=step_policy,
                    env=step_env,
                    stdin=stdin_bytes,
                    timeout=effective_timeout,
                    cancel_check=cancel_check,
                )

            if res.status == "cancelled":
                text = f"command:{label} 已取消（用户停止）"
                event("command_cancelled", f"{label} · 已取消")
                return StepOutput(content=text, success=False, error="cancelled", stop=True)
            if res.status == "denied":
                text = f"command:{label} 被 OS 沙箱拒绝：{res.reason or '禁止越界写入'}"
                reasons.append(text)
                event("command_denied", f"{label} · {text[:160]}")
                return StepOutput(content=text, success=False, error="sandbox_denied", stop=True)
            if res.status in ("unavailable", "failed"):
                text = f"command:{label} 执行失败：{res.reason or res.status}"
                event("command_failed", f"{label} · {text[:160]}")
                return StepOutput(content=text, success=False, error=res.reason or res.status, stop=True)

            output = _format_command_output(res, max_bytes, tail_lines)
            if res.exit_code == 0:
                event("command_ok", f"{label} exit=0")
                return StepOutput(content=output, success=True)
            event("command_failed", f"{label} exit={res.exit_code}")
            return StepOutput(content=output, success=False, error=f"exit_code={res.exit_code}", stop=fail_fast)

        return run_command_step


def assemble_workflow(
    definition: dict,
    *,
    registry,
    saved_entry: str | None,
    factory,
    parent_policy,
    reasons: list[str],
    channels: dict,
    changed: Optional[set[str]] = None,
    writer=None,
    cancel_id: Optional[str] = None,
) -> tuple[Workflow, Optional[Callable[[], None]]]:
    assembler = WorkflowAssembler(
        definition,
        registry=registry,
        saved_entry=saved_entry,
        factory=factory,
        parent_policy=parent_policy,
        reasons=reasons,
        channels=channels,
        changed=changed,
        writer=writer,
        cancel_id=cancel_id,
    )
    try:
        return assembler.build()
    except BaseException:
        assembler.cleanup_all()
        raise


def step_result(step) -> Any:
    if isinstance(step, list):
        return [step_result(child) for child in step]
    result = {
        "name": getattr(step, "step_name", None),
        "success": getattr(step, "success", None),
        "content": str(step.content) if getattr(step, "content", None) is not None else None,
    }
    if getattr(step, "error", None):
        result["error"] = step.error
    children = getattr(step, "steps", None)
    if children:
        result["steps"] = [step_result(child) for child in children]
    return result
