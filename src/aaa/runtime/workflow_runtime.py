"""独立 Workflow 的运行期装配、后台投递与用量归因。"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import Optional
from uuid import uuid4

from .. import roles as role_lib
from ..boundary.policy import (
    APPROVAL_NEVER,
    MODE_WRITE,
    sandbox_policy,
)
from ..config.paths import LOG_DIR
from ..model.catalog import ModelRef
from ..sandbox import Sandbox, default_sandbox
from ..workflow.assembly import assemble_workflow, step_result
from ..workflow.definition import (
    has_human_review,
    validate_definition,
    validate_inputs,
)
from ..workflow.registry import WorkflowRegistry
from .actors import ActorFactory
from .delegation_registry import identifier as delegation_identifier
from .delegation_registry import validate as validate_delegation_bundle
from .roles import role_skill_text

logger = logging.getLogger(__name__)

LOGS_ROOT = LOG_DIR


def _user_key(owner: tuple[str, str]) -> str:
    return json.dumps(owner, ensure_ascii=False, separators=(",", ":"))


def _budgeted_summary(content: str, budget: int, spill: Path):
    """结果超出字符预算时按行对齐保留头 75% 尾 25%，全文落盘，给出回读路径。"""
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
        head = head[:cut + 1]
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


class _RunFactory:
    """把运行时工厂绑定到单次运行的理由收集器与实时日志写入器。"""

    def __init__(self, runtime: "WorkflowRuntime", reasons: list[str], writer):
        self.runtime = runtime
        self.reasons = reasons
        self.writer = writer
        self.base = runtime.base
        self.settings = runtime.settings
        self.sandbox = runtime.sandbox
        self.sandbox_available = runtime.sandbox_available
        self.approval = runtime.approval
        self.ask_approval = runtime.ask_approval

    def build_private_agent(self, name, spec, parent_policy, channels, changed):
        return self.runtime.actor_factory.build_agent(
            name, spec, parent_policy, channels, changed,
            reasons=self.reasons, writer=self.writer,
        )

    def build_private_team(self, name, spec, parent_policy, channels, build_member, changed):
        return self.runtime.actor_factory.build_team(
            name, spec, parent_policy, channels, build_member, changed,
            reasons=self.reasons, writer=self.writer,
        )

    def build_external_actor(self, ref, expected_kind, parent_policy, channels, changed):
        return self.runtime._build_external_actor(
            ref, expected_kind, parent_policy, channels, changed,
            reasons=self.reasons, writer=self.writer,
        )


class WorkflowRuntime:
    def __init__(
        self,
        registry: WorkflowRegistry,
        delegation,
        catalog,
        models,
        default_model,
        build_tools,
        settings,
        *,
        mode: str,
        base,
        parent_policy=None,
        sandbox: Optional[Sandbox] = None,
        sandbox_available: bool = True,
        background_runner=None,
        governance=None,
        secret_default_ref: Optional[ModelRef] = None,
        skills=None,
        approval: str = APPROVAL_NEVER,
        ask_approval=None,
    ):
        self.registry = registry
        self.delegation = delegation
        self.models = models
        self.default_model = default_model
        self.build_tools = build_tools
        self.settings = settings
        self.mode = mode
        self.base = Path(base).resolve() if base is not None else Path.cwd().resolve()
        self.parent_policy = parent_policy or sandbox_policy(mode, self.base)
        self.sandbox = sandbox if sandbox is not None else default_sandbox()
        self.sandbox_available = sandbox_available
        self.background_runner = background_runner
        self.approval = approval
        self.ask_approval = ask_approval
        self.skills = skills
        self.actor_factory = ActorFactory(
            catalog, models, default_model, build_tools, settings,
            mode=mode, base=self.base, parent_policy=self.parent_policy,
            sandbox=self.sandbox, sandbox_available=sandbox_available,
            governance=governance, secret_default_ref=secret_default_ref,
            skills=skills, approval=approval, ask_approval=ask_approval,
        )
        self.binder = self.actor_factory.binder

    # ── 公共引用与角色 ──────────────────────────────────────────────────────
    def _role_bundle(self, role) -> tuple[dict, str, dict]:
        bundle = role_lib.role_to_bundle(role)
        spec = bundle["definitions"][role.id]
        body = role_skill_text(role, self.skills)
        if body:
            spec["instructions"] = ((spec.get("instructions") or "").strip() + "\n\n" + body).strip()
        return bundle, role.id, spec

    def _lookup_external(self, ref: str, expected_kind: str, parent_mode: Optional[str]):
        name = ref.removeprefix("public:") if isinstance(ref, str) else ""
        if not name:
            raise ValueError(f"无效引用：{ref!r}")
        delegation_error: Optional[Exception] = None
        try:
            clean = delegation_identifier(name)
            bundle = self.delegation.public(clean)
        except ValueError as exc:
            delegation_error = exc
            bundle = None
        if bundle is not None:
            validate_delegation_bundle(
                bundle, self.delegation.public, self.actor_factory.check_actor,
                check_sandbox=self.actor_factory.check_sandbox,
                parent_mode=parent_mode,
            )
            entry = bundle.get("entry")
            spec = bundle["definitions"][entry]
            if spec.get("kind") != expected_kind:
                raise ValueError(f"执行对象类型不匹配：{name}")
            return ("bundle", bundle, clean)
        role = role_lib.get_role(name)
        if role is not None:
            if expected_kind != "agent":
                raise ValueError(f"角色仅可作为 agent 引用：{name}")
            _bundle, _role_name, spec = self._role_bundle(role)
            self.actor_factory.check_actor(spec, parent_mode)
            return ("role", role, name)
        raise ValueError(str(delegation_error)) if delegation_error else ValueError(f"不存在的引用：{ref}")

    def check_public(self, name: str, expected_kind: str, parent_mode: Optional[str] = None) -> None:
        self._lookup_external(name, expected_kind, parent_mode)

    def validate_registration(self, definition: dict) -> str:
        return validate_definition(
            definition,
            check_public=self.check_public,
            check_actor=self.actor_factory.check_actor,
            check_sandbox=self.actor_factory.check_sandbox,
        )

    def register(self, owner, definition: dict) -> str:
        return self.registry.register(owner, definition, self.validate_registration)

    def resolve(self, owner, name: str) -> tuple[dict, Optional[str]]:
        definition, saved_entry = self.registry.resolve_with_source(owner, name)
        self.validate_registration(definition)
        return definition, saved_entry

    # ── 外部 actor 构建 ─────────────────────────────────────────────────────
    def _build_bundle(
        self, bundle: dict, name: str, saved_entry: Optional[str], parent_policy,
        channels, changed, reasons, writer,
    ):
        spec = bundle["definitions"][name]
        kind = spec.get("kind")

        def build_ref(ref, next_parent):
            if isinstance(ref, str) and ref.startswith("public:"):
                target = delegation_identifier(ref.removeprefix("public:"))
                package = self.delegation.public(target)
                return self._build_bundle(
                    package, target, target, next_parent, channels, changed, reasons, writer,
                )
            return self._build_bundle(
                bundle, ref, saved_entry, next_parent, channels, changed, reasons, writer,
            )

        if kind == "agent":
            return self.actor_factory.build_agent(
                name, spec, parent_policy, channels, changed, reasons=reasons, writer=writer,
            )
        if kind == "team":
            def build_member(member_ref, next_parent):
                return build_ref(member_ref, next_parent)

            return self.actor_factory.build_team(
                name, spec, parent_policy, channels, build_member, changed,
                reasons=reasons, writer=writer,
            )
        raise ValueError(f"不支持的委派对象类型：{kind}")

    def _build_external_actor(
        self, ref, expected_kind, parent_policy, channels, changed, *, reasons, writer,
    ):
        kind, payload, saved_entry = self._lookup_external(ref, expected_kind, None)
        if kind == "bundle":
            return self._build_bundle(
                payload, payload["entry"], saved_entry, parent_policy, channels, changed, reasons, writer,
            )
        role = payload
        _bundle, role_name, spec = self._role_bundle(role)
        return self.actor_factory.build_agent(
            role_name, spec, parent_policy, channels, changed, reasons=reasons, writer=writer,
        )

    # ── 单次运行准备 ────────────────────────────────────────────────────────
    def prepare(
        self,
        owner,
        name: str,
        *,
        reasons: Optional[list[str]] = None,
        channels: Optional[dict] = None,
        changed: Optional[set[str]] = None,
        writer=None,
        cancel_id: Optional[str] = None,
    ):
        definition, saved_entry = self.resolve(owner, name)
        reasons = reasons if reasons is not None else []
        channels = channels if channels is not None else {}
        if changed is None and self.mode == MODE_WRITE:
            changed = set()
        factory = _RunFactory(self, reasons, writer)
        try:
            runnable, cleanup = assemble_workflow(
                definition,
                registry=self.registry,
                saved_entry=saved_entry,
                factory=factory,
                parent_policy=self.parent_policy,
                reasons=reasons,
                channels=channels,
                changed=changed,
                writer=writer,
                cancel_id=cancel_id,
            )
        except BaseException:
            raise
        return runnable, cleanup, definition, saved_entry, reasons, channels

    # ── 交互式前台运行 ──────────────────────────────────────────────────────
    async def run_foreground(
        self,
        owner,
        name: str,
        inputs,
        *,
        db,
        on_event=None,
        ask_approval=None,
        ask_user_input=None,
        ask_route_selection=None,
        session_id: Optional[str] = None,
        run_id: Optional[str] = None,
    ) -> dict:
        """在调用方提供的 SQLite 上流式前台运行，支持步骤级 HITL 暂停与原生 continue_run。"""
        definition, saved_entry = self.resolve(owner, name)
        validated_input = validate_inputs(definition, inputs)
        reasons: list[str] = []
        channels: dict = {}
        changed = set() if self.mode == MODE_WRITE else None
        run_id = run_id or uuid4().hex
        session_id = session_id or uuid4().hex
        runnable, cleanup, _definition, _saved, reasons, channels = self.prepare(
            owner, name, reasons=reasons, channels=channels, changed=changed,
            cancel_id=run_id,
        )
        metadata = {
            "kind": "workflow",
            "workflow": name,
            "saved": saved_entry is not None,
            "aaa_parent_session_id": owner[1],
            "aaa_model_channels": channels,
        }
        ask = ask_approval if ask_approval is not None else self.ask_approval

        def emit(event):
            if on_event is not None:
                try:
                    on_event(event)
                except Exception:
                    logger.exception("Workflow 前台事件回调失败")

        def resolve_requirement(req) -> bool:
            kind_name = str(getattr(req, "step_type", "") or "")
            step_name = getattr(req, "step_name", None) or kind_name or "step"
            if getattr(req, "requires_executor_input", False):
                # 当前装配的子 Agent/Team 工具审批由工具钩子同步处理，不产生 executor pause；
                # 若仍出现，交由调用方处理器或拒绝。
                if not getattr(req, "needs_executor_resolution", False):
                    return True
                if ask is None:
                    req.reject("无法处理嵌套执行体审批")
                    return False
                if ask(
                    f"workflow:{step_name}",
                    {"step": step_name, "requirements": req.executor_requirements},
                    f"步骤 {step_name} 需要确认嵌套执行体动作",
                ):
                    req.confirm()
                    return True
                req.reject("用户拒绝")
                return False
            if getattr(req, "requires_user_input", False):
                values = ask_user_input(req) if ask_user_input is not None else None
                if not isinstance(values, dict):
                    req.reject("未提供步骤输入")
                    return False
                try:
                    req.set_user_input(**values)
                except Exception:
                    req.user_input = dict(values)
                if not getattr(req, "requires_confirmation", False):
                    return True
            if getattr(req, "requires_route_selection", False):
                choice = ask_route_selection(req) if ask_route_selection is not None else None
                if not choice:
                    req.reject("未选择路由分支")
                    return False
                choices = [choice] if isinstance(choice, str) else list(choice)
                if getattr(req, "allow_multiple_selections", False):
                    req.select_multiple(choices)
                else:
                    req.select_single(choices[0])
            if (
                getattr(req, "requires_confirmation", False)
                or getattr(req, "requires_output_review", False)
                or getattr(req, "requires_iteration_review", False)
            ):
                if getattr(req, "requires_output_review", False):
                    message = getattr(req, "output_review_message", None) or f"审阅步骤 {step_name} 的输出？"
                    out = getattr(req, "step_output", None)
                    if out is not None and getattr(out, "content", None) is not None:
                        message += f"\n输出预览：{str(out.content)[:400]}"
                elif getattr(req, "requires_iteration_review", False):
                    message = getattr(req, "iteration_review_message", None) or f"继续循环步骤 {step_name}？"
                else:
                    message = getattr(req, "confirmation_message", None) or f"执行步骤 {step_name}？"
                approved = bool(ask(
                    f"workflow:{step_name}",
                    {"step": step_name, "kind": kind_name},
                    message,
                )) if ask is not None else False
                if approved:
                    req.confirm()
                else:
                    req.reject("用户拒绝")
                return approved
            return True

        try:
            runnable.db = db
            stream = runnable.arun(
                validated_input,
                run_id=run_id,
                stream=True,
                stream_events=True,
                session_id=session_id,
                user_id=_user_key(owner),
                metadata=metadata,
            )
            while True:
                async for event in stream:
                    emit(event)
                run = await asyncio.to_thread(db.get_run, run_id)
                if run is None:
                    return {
                        "status": "error", "run_id": run_id, "workflow": name,
                        "content": "Workflow 运行记录缺失", "steps": [], "reasons": list(reasons),
                        "error": True,
                    }
                status = getattr(run.status, "value", run.status).lower()
                if status != "paused":
                    break
                reqs = list(run.step_requirements or [])
                active = reqs[-1:] if reqs else []
                if not active:
                    return {
                        "status": "error", "run_id": run_id, "workflow": name,
                        "content": "Workflow 暂停但缺少步骤要求", "steps": [], "reasons": list(reasons),
                        "error": True,
                    }
                for req in active:
                    if not getattr(req, "is_resolved", False):
                        resolve_requirement(req)
                if getattr(run, "error_requirements", None):
                    for error_req in run.error_requirements:
                        if getattr(error_req, "should_skip", False) or getattr(error_req, "should_retry", False):
                            continue
                        if ask is not None and ask(
                            f"workflow:{getattr(error_req, 'step_name', 'step') or 'step'}",
                            {"step": getattr(error_req, "step_name", None), "kind": "error"},
                            f"步骤 {getattr(error_req, 'step_name', '?')} 执行失败，是否重试？",
                        ):
                            getattr(error_req, "retry", lambda: None)()
                        else:
                            getattr(error_req, "skip", lambda: None)()
                if not all(getattr(req, "is_resolved", False) for req in active):
                    return {
                        "status": "error", "run_id": run_id, "workflow": name,
                        "content": "Workflow 暂停要求尚未解决", "steps": [], "reasons": list(reasons),
                        "error": True,
                    }
                stream = await runnable.acontinue_run(
                    run_id=run_id,
                    session_id=session_id,
                    step_requirements=reqs,
                    stream=True,
                    stream_events=True,
                )
            final_run = await asyncio.to_thread(db.get_run, run_id)
            status = getattr(final_run.status, "value", final_run.status).lower()
            content = str(final_run.content) if final_run.content is not None else ""
            steps = [step_result(step) for step in final_run.step_results or ()]
            return {
                "status": status,
                "run_id": run_id,
                "workflow": name,
                "saved": saved_entry is not None,
                "content": content,
                "steps": steps,
                "reasons": list(dict.fromkeys(reasons)),
                "changed_files": sorted(changed) if changed else [],
                "error": status in ("error", "cancelled"),
            }
        except BaseException as exc:
            if isinstance(exc, (KeyboardInterrupt, asyncio.CancelledError)):
                raise
            logger.exception("Workflow 前台运行失败")
            return {
                "status": "error", "run_id": run_id, "workflow": name,
                "content": f"{type(exc).__name__}: {exc}", "steps": [],
                "reasons": list(reasons), "error": True,
            }
        finally:
            if cleanup is not None:
                cleanup()

    # ── 后台/委派投递 ───────────────────────────────────────────────────────
    def submit(
        self,
        owner,
        name: str,
        inputs,
        *,
        row: Optional[dict] = None,
        writer=None,
        cancel_id: Optional[str] = None,
    ) -> dict:
        """准备并提交后台 Workflow 运行；返回 run_id。"""
        definition, saved_entry = self.resolve(owner, name)
        if has_human_review(definition):
            raise ValueError("该 Workflow 含 human_review 步骤，仅支持交互式前台 /workflow run")
        validated_input = validate_inputs(definition, inputs)
        channels: dict = {}
        reasons: list[str] = []
        changed = set() if self.mode == MODE_WRITE else None
        runnable, cleanup, _definition, _saved, reasons, channels = self.prepare(
            owner, name, reasons=reasons, channels=channels, changed=changed,
            writer=writer, cancel_id=cancel_id,
        )
        if self.background_runner is None or self.background_runner.loop is None:
            if cleanup:
                cleanup()
            raise ValueError("Workflow 后台运行环境未启动")
        row = dict(row or {})
        row.setdefault("kind", "workflow")
        row.setdefault("workflow", name)
        row.setdefault("saved", saved_entry is not None)
        metadata = {**row, "aaa_parent_session_id": owner[1], "aaa_model_channels": channels}
        budget = int(self.settings.get("workflow.summary_max_chars"))
        if writer is not None:
            writer.event("submitted")

        def finish(output):
            content = str(output.content) if output.content is not None else ""
            status = getattr(output.status, "value", output.status).lower()
            if writer is not None:
                writer.event(status, content.split("\n", 1)[0][:200])
            steps = [step_result(step) for step in output.step_results or ()]
            result = {
                **row,
                "status": status,
                "run_id": output.run_id,
                "changed_files": sorted(changed) if changed else [],
                "refusals": list(dict.fromkeys(reasons)),
                "steps": steps,
            }
            spill = Path(LOGS_ROOT) / "workflow" / str(output.run_id or name) / "summary.md"
            result.update(_budgeted_summary(content, budget, spill))
            return result

        run_id = self.background_runner.submit(
            owner, metadata, runnable, validated_input, finish,
            cleanup=cleanup, kind="workflow",
        )
        return {"run_id": run_id, "channels": channels, "saved": saved_entry is not None}


def make_workflow_runtime(
    registry: WorkflowRegistry,
    delegation,
    catalog,
    models,
    default_model,
    build_tools,
    settings,
    *,
    mode: str,
    base,
    parent_policy=None,
    sandbox: Optional[Sandbox] = None,
    sandbox_available: bool = True,
    background_runner=None,
    governance=None,
    secret_default_ref: Optional[ModelRef] = None,
    skills=None,
    approval: str = APPROVAL_NEVER,
    ask_approval=None,
) -> WorkflowRuntime:
    return WorkflowRuntime(
        registry, delegation, catalog, models, default_model, build_tools, settings,
        mode=mode, base=base, parent_policy=parent_policy, sandbox=sandbox,
        sandbox_available=sandbox_available, background_runner=background_runner,
        governance=governance, secret_default_ref=secret_default_ref, skills=skills,
        approval=approval, ask_approval=ask_approval,
    )
