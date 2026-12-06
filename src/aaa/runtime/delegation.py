"""Bind local delegation tools to a host's model and permission scope."""

import asyncio
import logging
import re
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
from agno.workflow import Condition, Parallel, Step, Workflow

from ..boundary.policy import (
    APPROVAL_NEVER,
    JUDGE_ALLOW,
    JUDGED_TOOLS,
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
    ModelGovernance,
    ModelTargetUnavailableError,
    ResolvedTarget,
    TableEntry,
    default_governance,
    resolve_role,
    resolve_table,
)
from ..model.provider import MODEL_KIND_CHAT
from .delegation_live_log import create_live_transcripts
from .delegation_registry import DelegationRegistry, encode, validate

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


def _condition(after, expected):
    def evaluate(step_input):
        return step_input.get_step_content(after) == expected
    return evaluate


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
    *, parent_policy: SandboxPolicy | None = None, sandbox_available: bool = True,
    governance: Optional[Union[ModelGovernance, Callable[[], ModelGovernance]]] = None,
    secret_default_ref: Optional[ModelRef] = None,
):
    effective_base = Path(base).resolve() if base is not None else Path.cwd().resolve()
    effective_parent = parent_policy or sandbox_policy(mode, effective_base)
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
        resolved = resolve_of(catalog, raw_model, models, kind=MODEL_KIND_CHAT)
        if not isinstance(resolved, Resolved):
            raise ValueError(f"委派模型不在可用 chat 范围或名称不唯一：{spec['model']}")
        return ResolvedTarget(
            role_id=ROLE_SUBAGENT,
            kind=MODEL_KIND_CHAT,
            service_type=SERVICE_AGENT,
            requested_table=None,
            effective_table=None,
            primary=TableEntry(resolved.ref.provider, resolved.ref.model_id),
            fallbacks=(),
        )

    names = _functions(build_tools()).keys()

    def check_actor(spec, parent_mode=None):
        resolve_actor_target(spec)
        enclosing = (
            narrow_sandbox_policy(effective_parent, parent_mode, base=effective_base)
            if parent_mode is not None
            else effective_parent
        )
        narrow_sandbox_policy(enclosing, spec.get("sandbox_mode"), base=effective_base)
        unknown = set(spec.get("tools", ())) - names
        if unknown:
            raise ValueError(f"委派工具不可用：{', '.join(sorted(unknown))}")

    def prepare(owner, ref, reasons, changed, writer=None):
        bundle = registry.resolve(owner, ref)
        public = validate(bundle, registry.public, check_actor)

        def build(package, name, active_parent):
            spec = package["definitions"][name]
            kind = spec["kind"]

            def build_ref(ref, next_parent):
                if ref.startswith("public:"):
                    target = ref.removeprefix("public:")
                    return build(public[target], target, next_parent)
                return build(package, ref, next_parent)

            def step(spec):
                shape = spec["kind"]
                label = spec["name"]
                if shape == "parallel":
                    return Parallel(*(step(child) for child in spec["steps"]), name=label)
                if shape == "condition":
                    return Condition(name=label, evaluator=_condition(spec["after"], spec["equals"]),
                                     steps=[step(child) for child in spec["then"]],
                                     else_steps=[step(child) for child in spec.get("else", ())])
                return Step(name=label, **{shape: build_ref(spec["ref"], active_parent)})

            if kind == "workflow":
                return Workflow(name=name, steps=[step(item) for item in spec["steps"]], telemetry=False)
            target = resolve_actor_target(spec)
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

        return build(bundle, bundle["entry"], effective_parent)

    def register_delegation(definition: dict, run_context: RunContext) -> str:
        """Register an Agent, Team or Workflow bundle {entry, definitions} in this session. Definitions are keyed by name; use public:name for saved dependencies. Prefer table names (fast/default/deep) for model to keep saved definitions portable."""
        try:
            registry.register(_owner(run_context), definition, check_actor)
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
        return encode({
            "entries": registry.discover(_owner(run_context)),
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
            runnable = prepare(owner, task["ref"], reasons, changed, writer)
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

            return background_runner.submit(owner, row, runnable, task["input"], finish)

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
            return encode({"ref": definition["entry"], "saved": True})
        except (ValueError, OSError, KeyError, TypeError, RecursionError) as exc:
            return encode({"error": str(exc)})

    save = Function.from_callable(save_delegation)
    save.requires_confirmation = True
    delegate_fn = Function.from_callable(delegate_task)
    # 始终挂暂停，交由外层按主会话交互偏好轴与沙箱可用性判定（沙箱可用且静默档零弹窗直放，HITL 或降级态批确认）。
    delegate_fn.requires_confirmation = True
    # Agno Function 是 pydantic 模型，非字段属性必须走 object.__setattr__。
    object.__setattr__(delegate_fn, "batch_describer", _make_describer(registry))
    return [register_delegation, list_delegations, delegate_fn, wait_agent, save]


def describe_batch(registry: DelegationRegistry, tasks, detail: bool = False) -> str:
    """委派确认概览：入口名、任务数、声明的工具名与每任务输入的有限摘录。"""
    owner = batch_owner.get()
    limit = 240 if detail else 80
    lines = [f"共 {len(tasks)} 个子任务；批准后本批子代理按主会话的拦截规则执行，需要拦截的动作直接拒绝"]
    for item in tasks:
        item = item if isinstance(item, dict) else {}
        ref = str(item.get("ref") or "?")
        text = str(item.get("input") or "")
        entry, tools = ref, []
        if owner is not None:
            try:
                bundle = registry.resolve(owner, ref)
                entry = getattr(bundle, "entry", ref) or ref
                defs = bundle.get("definitions") or {} if hasattr(bundle, "get") else {}
                for spec in defs.values():
                    tools.extend(spec.get("tools") or ())
            except Exception:
                pass
        declared = "、".join(sorted(set(tools))) or "无工具声明"
        ellipsis = "…" if len(text) > limit else ""
        lines.append(f"- {entry}：{declared}；输入：{text[:limit]}{ellipsis}")
    return "\n".join(lines)


def _make_describer(registry: DelegationRegistry):
    def describe(args, detail: bool = False) -> str:
        tasks = (args or {}).get("tasks") or []
        return describe_batch(registry, tasks, detail)
    return describe
