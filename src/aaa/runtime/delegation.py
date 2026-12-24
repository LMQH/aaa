"""Bind local Agent/Team delegation tools to a host's model and permission scope."""

import logging
import re
from contextvars import ContextVar
from pathlib import Path
from typing import Callable, Optional, Union

from agno.run import RunContext
from agno.run.cancel import is_cancelled
from agno.tools.function import Function

from .. import roles as role_lib
from ..boundary.policy import (
    APPROVAL_NEVER,
    MODE_WRITE,
    SandboxPolicy,
    sandbox_policy,
    signature,
)
from ..config.paths import LOG_DIR
from ..model.catalog import ModelRef
from ..model.governance import (
    CHAT_TABLES,
    ROLE_CHAT,
    ModelGovernance,
    ModelTargetUnavailableError,
)
from ..model.provider import MODEL_KIND_LLM
from ..sandbox import Sandbox
from ..workflow.definition import iter_command_steps as iter_workflow_command_steps
from .actors import ActorFactory
from .delegation_live_log import create_live_transcripts
from .delegation_registry import DelegationRegistry, encode, validate
from .roles import role_skill_text

SAVE_TOOL = "save_delegation"
DELEGATE_TOOL = "delegate_task"
WAIT_TOOL = "wait_agent"
RUN_WORKFLOW_TOOL = "run_workflow"
LOGS_ROOT = LOG_DIR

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


def make_delegation_tools(
    registry: DelegationRegistry, catalog, models, default_model, build_tools, settings,
    mode: str = "read-only", base=None, background_runner=None,
    *, parent_policy: SandboxPolicy | None = None, sandbox: Sandbox | None = None,
    sandbox_available: bool = True,
    governance: Optional[Union[ModelGovernance, Callable[[], ModelGovernance]]] = None,
    secret_default_ref: Optional[ModelRef] = None,
    skills=None,
    workflows=None,
):
    effective_base = Path(base).resolve() if base is not None else Path.cwd().resolve()
    effective_parent = parent_policy or sandbox_policy(mode, effective_base)
    actor_factory = ActorFactory(
        catalog, models, default_model, build_tools, settings,
        mode=mode, base=effective_base, parent_policy=effective_parent,
        sandbox=sandbox, sandbox_available=sandbox_available,
        governance=governance, secret_default_ref=secret_default_ref,
        skills=skills, approval=APPROVAL_NEVER,
    )
    binder = actor_factory.binder
    names = actor_factory.names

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
        public = validate(bundle, registry.public, actor_factory.check_actor, check_sandbox=actor_factory.check_sandbox)

        def build(package, name, active_parent, saved_entry):
            spec = package["definitions"][name]
            kind = spec["kind"]

            def build_ref(ref, next_parent):
                if ref.startswith("public:"):
                    target = ref.removeprefix("public:")
                    return build(public[target], target, next_parent, target)
                return build(package, ref, next_parent, saved_entry)

            if kind == "agent":
                return actor_factory.build_agent(
                    name, spec, active_parent, channels, changed, reasons=reasons, writer=writer,
                )
            if kind == "team":
                def build_member(member_ref, next_parent):
                    return build_ref(member_ref, next_parent)

                return actor_factory.build_team(
                    name, spec, active_parent, channels, build_member, changed,
                    reasons=reasons, writer=writer,
                )
            raise ValueError(f"不支持的委派对象类型：{kind}")

        runnable = build(bundle, bundle["entry"], effective_parent, root_saved)
        return runnable, None

    def register_delegation(definition: dict, run_context: RunContext) -> str:
        """Register an Agent or Team bundle {entry, definitions} in this session. Definitions are keyed by name; use public:name for saved dependencies. Prefer table names (fast/default/deep) for model to keep saved definitions portable."""
        try:
            registry.register(_owner(run_context), definition, actor_factory.check_actor, check_sandbox=actor_factory.check_sandbox)
            return encode({"ref": definition["entry"], "saved": False})
        except (ValueError, OSError, KeyError, TypeError, RecursionError) as exc:
            return encode({"error": str(exc)})

    def list_delegations(run_context: RunContext) -> str:
        """List visible Agent/Team delegation entries, available chat model tables (fast/default/deep), selectable child models and tools."""
        tables_info = {}
        for table_name in CHAT_TABLES:
            try:
                resolved = binder.table(table_name, role_id=ROLE_CHAT)
                tables_info[table_name] = {
                    "available": True,
                    "primary": resolved.primary.display,
                    "thinking": resolved.primary.thinking,
                    "fallbacks": len(resolved.fallbacks),
                }
            except (ModelTargetUnavailableError, ValueError):
                tables_info[table_name] = {"available": False, "reason": "未配置"}
        llm_models = [
            ref.display for ref in models
            if not hasattr(catalog, "kind") or catalog.kind(ref.provider, ref.model_id) == MODEL_KIND_LLM
        ]
        try:
            entries = registry.discover(_owner(run_context))
        except ValueError as exc:
            return encode({"error": str(exc)})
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
            "models": llm_models,
            "tools": sorted(names),
        })

    def delegate_task(tasks: list[dict], run_context: RunContext) -> str:
        """Start registered Agent/Team entries or workflow:<name> assets in the background. Each item needs ref and full input; returns run IDs, not results."""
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

        def submit_agent(index, task, row, writer, reasons, changed, channels):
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
                return {
                    **row, "status": status, "run_id": output.run_id,
                    "changed_files": sorted(changed) if changed else [],
                    "refusals": list(dict.fromkeys(reasons)),
                    **_budgeted_summary(content, budget, directory / f"task-{index}.summary.md"),
                }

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
                ref = task["ref"]
                if isinstance(ref, str) and ref.startswith("workflow:"):
                    if workflows is None:
                        raise ValueError("Workflow 运行环境未初始化")
                    name = ref.removeprefix("workflow:")
                    info = workflows.submit(
                        owner, name, task["input"], row=row, writer=writer, cancel_id=parent_id,
                    )
                    rows.append({
                        **row, "run_id": info["run_id"], "status": "submitted",
                        "kind": "workflow", "workflow": name, "saved": info["saved"],
                    })
                    continue
                reasons: list[str] = []
                changed = set() if mode == MODE_WRITE else None
                channels: dict = {}
                run_id = submit_agent(index, task, row, writer, reasons, changed, channels)
                rows.append({**row, "run_id": run_id, "status": "submitted"})
            except ValueError as exc:
                rows.append({**row, "status": "error", "reason": str(exc)})
            except Exception:
                _logger.exception("后台委派派发失败")
                rows.append({**row, "status": "error", "reason": "派发失败；详见本地日志"})
        status = "submitted" if any(row["status"] == "submitted" for row in rows) else "error"
        return encode({"status": status, "batch_id": directory.name, "tasks": rows})

    def wait_agent(run_context: RunContext, timeout_ms: int | None = None) -> str:
        """Wait for this session's next background delegation or workflow results, a user interrupt, or timeout. Timeout does not cancel work."""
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
        """Propose saving this exact registered Agent/Team bundle {entry, definitions} after review. One-offs stay temporary; user confirmation is mandatory."""
        defs = definition.get("definitions") if isinstance(definition, dict) else None
        if isinstance(defs, dict) and any(
            isinstance(spec, dict) and spec.get("kind") == "workflow"
            for spec in defs.values()
        ):
            entry = str(definition.get("entry") or "?")
            return encode({"error": f"旧 Workflow 委派包不再支持：{entry}；请改用独立 Workflow 资产"})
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
    delegate_fn.requires_confirmation = True
    object.__setattr__(delegate_fn, "batch_describer", _make_describer(registry, workflows))
    return [register_delegation, list_delegations, delegate_fn, wait_agent, save]


def describe_save(definition: dict, detail: bool = False) -> str:
    """`save_delegation` 的人工审阅摘要：入口、类型与成员定义。"""
    if not isinstance(definition, dict):
        return "保存委派定义（格式异常，请按 Ctrl-O 查看参数）"
    entry = str(definition.get("entry") or "?")
    defs = definition.get("definitions") if isinstance(definition.get("definitions"), dict) else {}
    entry_spec = defs.get(entry) if isinstance(defs.get(entry), dict) else {}
    kind = str(entry_spec.get("kind") or "?")
    lines = [f"保存委派资产：{entry}（{kind}，共 {len(defs)} 个定义）；批准后落盘至 ~/.aaa/data/delegations/"]
    for name, spec in defs.items():
        if not isinstance(spec, dict):
            continue
        spec_kind = str(spec.get("kind") or "?")
        desc = str(spec.get("description") or "").strip()
        lines.append(f"- {name}（{spec_kind}）" + (f"：{desc}" if desc else ""))
    if detail:
        import json

        lines.append(json.dumps(definition, ensure_ascii=False, indent=2)[:4000])
    return "\n".join(lines)


def _describe_save_args(args, detail: bool = False) -> str:
    definition = (args or {}).get("definition") if isinstance(args, dict) else None
    return describe_save(definition, detail=detail)


def _describe_workflow_task(workflows, owner, name: str) -> tuple[str, list[str], list[str]]:
    """返回 (显示名, 工具名列表, 命令步骤标签)。"""
    if workflows is None:
        return f"workflow:{name}", [], []
    try:
        definition = workflows.registry.resolve(owner, name) if owner is not None else None
    except Exception:
        definition = None
    if not isinstance(definition, dict):
        return f"workflow:{name}", [], []
    tools: list[str] = []
    for spec in (definition.get("actors") or {}).values():
        if isinstance(spec, dict) and spec.get("kind") in ("agent", "team"):
            tools.extend(spec.get("tools") or ())
    commands: list[str] = []

    def collect(steps):
        for step in iter_workflow_command_steps(steps):
            if "script" in step:
                commands.append(f"script:{step['script']}")
            elif "command" in step:
                commands.append(f"cmd:{str(step['command'])[:40]}")

    collect(definition.get("steps"))
    for spec in (definition.get("actors") or {}).values():
        if isinstance(spec, dict) and spec.get("kind") == "workflow":
            collect(spec.get("steps"))
    return f"workflow:{name}", tools, commands


def describe_batch(registry: DelegationRegistry, tasks, detail: bool = False, *, workflows=None) -> str:
    """委派确认概览：入口名、任务数、声明的工具名、命令步骤与每任务输入的有限摘录。"""
    owner = batch_owner.get()
    limit = 240 if detail else 80
    lines = [f"共 {len(tasks)} 个子任务；批准后本批子代理按主会话的拦截规则执行，需要拦截的动作直接拒绝"]
    for item in tasks:
        item = item if isinstance(item, dict) else {}
        ref = str(item.get("ref") or "?")
        text = str(item.get("input") or "")
        entry, tools, commands = ref, [], []
        if ref.startswith("workflow:"):
            entry, tools, commands = _describe_workflow_task(workflows, owner, ref.removeprefix("workflow:"))
        elif owner is not None:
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
        declared_parts = []
        if tools:
            declared_parts.append("、".join(sorted(set(tools))))
        if commands:
            declared_parts.append("命令步骤：" + "、".join(commands[:6]) + ("…" if len(commands) > 6 else ""))
        declared = "；".join(declared_parts) or "无工具声明"
        ellipsis = "…" if len(text) > limit else ""
        lines.append(f"- {entry}：{declared}；输入：{text[:limit]}{ellipsis}")
    return "\n".join(lines)


def _make_describer(registry: DelegationRegistry, workflows=None):
    def describe(args, detail: bool = False) -> str:
        tasks = (args or {}).get("tasks") or []
        return describe_batch(registry, tasks, detail, workflows=workflows)
    return describe
