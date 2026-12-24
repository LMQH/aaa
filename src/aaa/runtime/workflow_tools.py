"""主 Agent 的独立 Workflow 工具族：发现、注册、保存与后台运行。"""

from __future__ import annotations

import json
from contextvars import ContextVar

from agno.run import RunContext
from agno.run.cancel import is_cancelled
from agno.tools.function import Function

from ..boundary.policy import signature
from ..workflow.definition import describe_definition, describe_save_workflow
from .delegation import batch_owner, parent_run_id
from .delegation_registry import encode

SAVE_WORKFLOW_TOOL = "save_workflow"
LIST_WORKFLOW_TOOL = "list_workflows"
REGISTER_WORKFLOW_TOOL = "register_workflow"
RUN_WORKFLOW_TOOL = "run_workflow"

workflow_save_approvals: ContextVar[dict[str, int] | None] = ContextVar(
    "workflow_save_approvals", default=None,
)


def _owner(context):
    return (context.user_id or "", context.session_id)


def _describe_run(runtime, args: dict, detail: bool = False) -> str:
    name = str((args or {}).get("name") or "?")
    inputs = (args or {}).get("inputs")
    owner = batch_owner.get()
    definition = None
    if owner is not None:
        try:
            definition = runtime.registry.resolve(owner, name)
        except Exception:
            definition = None
    lines = [f"运行 Workflow：{name}"]
    if isinstance(definition, dict):
        desc = str(definition.get("description") or "").strip()
        if desc:
            lines.append(f"说明：{desc}")
        lines.append(describe_definition(definition, detail=detail).split("\n", 1)[-1])
    rendered = inputs if isinstance(inputs, str) else json.dumps(inputs, ensure_ascii=False, default=str)
    limit = 240 if detail else 80
    ellipsis = "…" if len(rendered) > limit else ""
    lines.append(f"输入：{rendered[:limit]}{ellipsis}")
    return "\n".join(lines)


def make_workflow_tools(runtime):
    def register_workflow(definition: dict, run_context: RunContext) -> str:
        """Register a standalone Workflow definition {name, description?, inputs?, actors?, scripts?, steps, sandbox_mode?} in this session. Use public:<name> for saved Agent/Team assets and private actor names for nested workflows. Prefer table names (fast/default/deep) for models."""
        try:
            name = runtime.register(_owner(run_context), definition)
            return encode({"ref": name, "name": name, "saved": False})
        except (ValueError, OSError, KeyError, TypeError, RecursionError) as exc:
            return encode({"error": str(exc)})

    def list_workflows(run_context: RunContext) -> str:
        """List visible standalone Workflow assets (saved and session-local). Use list_delegations for available models and tools."""
        try:
            entries = runtime.registry.discover(_owner(run_context))
        except (ValueError, OSError) as exc:
            return encode({"error": str(exc)})
        return encode({"entries": entries})

    def run_workflow(name: str, inputs=None, run_context: RunContext = None) -> str:
        """Start a registered Workflow in the background with structured inputs (or text when no input schema). Returns run_id, not results; use wait_agent to collect results."""
        if not isinstance(name, str) or not name.strip():
            return encode({"error": "name 必须为 Workflow 名称"})
        owner = _owner(run_context)
        parent_id = parent_run_id.get() or run_context.run_id
        if not all(owner) or not parent_id or is_cancelled(parent_id):
            return encode({"error": "主会话不可继续运行 Workflow"})
        try:
            info = runtime.submit(owner, name, inputs, cancel_id=parent_id)
        except (ValueError, OSError, KeyError, TypeError, RecursionError) as exc:
            return encode({"error": str(exc)})
        return encode({
            "status": "submitted",
            "run_id": info["run_id"],
            "name": name,
            "workflow": name,
            "saved": info["saved"],
        })

    def save_workflow(definition: dict, run_context: RunContext) -> str:
        """Propose saving this exact registered Workflow definition after review. One-offs stay temporary; user confirmation is mandatory."""
        approvals = workflow_save_approvals.get()
        key = signature(SAVE_WORKFLOW_TOOL, {"definition": definition})
        if approvals is None or not approvals.get(key) or is_cancelled(parent_run_id.get() or run_context.run_id):
            return encode({"error": "未获得本次定义保存确认"})
        approvals[key] -= 1
        try:
            runtime.validate_registration(definition)
            name = runtime.registry.save(_owner(run_context), definition)
            return encode({"ref": name, "name": name, "saved": True})
        except (ValueError, OSError, KeyError, TypeError, RecursionError) as exc:
            return encode({"error": str(exc)})

    run_fn = Function.from_callable(run_workflow)
    run_fn.requires_confirmation = True
    object.__setattr__(run_fn, "run_describer", lambda args, detail=False: _describe_run(runtime, args, detail))
    save = Function.from_callable(save_workflow)
    save.requires_confirmation = True
    object.__setattr__(
        save, "save_describer",
        lambda args, detail=False: describe_save_workflow(
            (args or {}).get("definition") if isinstance(args, dict) else None, detail=detail,
        ),
    )
    return [register_workflow, list_workflows, run_fn, save]


def describe_run_workflow(runtime, args: dict, detail: bool = False) -> str:
    return _describe_run(runtime, args, detail)
