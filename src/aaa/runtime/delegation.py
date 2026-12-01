"""Bind local delegation tools to a host's model and permission scope."""

import logging
import re
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextvars import ContextVar
from pathlib import Path
from time import monotonic
from uuid import uuid4

from agno.agent import Agent
from agno.run import RunContext
from agno.run.cancel import is_cancelled
from agno.team import Team, TeamMode
from agno.tools.function import Function
from agno.workflow import Condition, Parallel, Step, Workflow

from ..boundary.policy import (
    JUDGE_ALLOW,
    JUDGED_TOOLS,
    MODE_READ,
    MODE_WRITE,
    judge,
    signature,
)
from ..config.paths import LOG_DIR
from ..model.catalog import Resolved, vision_of
from .delegation_live_log import create_live_transcripts
from .delegation_registry import DelegationRegistry, encode, validate

SAVE_TOOL = "save_delegation"
DELEGATE_TOOL = "delegate_task"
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


def _guard(name, mode, base, reasons):
    """子任务工具的拦截钩子：同步委派没有审批通道，需要拦截的动作直接拒绝并把理由回填。"""
    def check(function_call, arguments):
        verdict, reason = judge(name, arguments, base, mode)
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
    def check(function_call, arguments):
        if writer is None:
            return function_call(**arguments)
        writer.tool_call(name, arguments)
        result = function_call(**arguments)
        writer.tool_result(result)
        return result
    return check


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
    return {"content": head + tail + footer, "summary_spill": str(spill) if spill else None}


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


def _run_batch(tasks, parent_id, settings, prepare, logs_root: Path):
    if not tasks:
        raise ValueError("tasks 不可为空")
    workers = int(settings.get("delegation.max_parallel"))
    timeout = float(settings.get("delegation.timeout"))
    poll = float(settings.get("delegation.cancel_poll"))
    budget = int(settings.get("delegation.summary_max_chars"))
    results = [None] * len(tasks)
    queue = iter(enumerate(tasks))
    active = {}
    directory, writers = create_live_transcripts(tasks, logs_root)

    def result(index, status, **extra):
        task = tasks[index]
        results[index] = {"index": index, "ref": task.get("ref") if isinstance(task, dict) else None,
                          "status": status, **extra}

    def execute(index, runnable, run_id, reasons):
        writer = writers[index]
        if is_cancelled(parent_id):
            result(index, "not_started", reason="主会话已请求取消")
            return
        task = tasks[index]
        if writer is not None:
            writer.event("start", task["input"][:120])
        output = runnable.run(task["input"], run_id=run_id, session_id=run_id)
        content = output.content
        if writer is not None:
            writer.event("finish", str(content)[:200] if content is not None else "")
        extra = {"steps": [_step_result(step) for step in output.step_results]} if isinstance(runnable, Workflow) else {}
        entry = _budgeted_summary(str(content) if content is not None else "", budget,
                                  directory / f"task-{index}.summary.md")
        if entry.get("summary_spill"):
            extra["summary_spill"] = entry["summary_spill"]
        result(index, output.status.value.lower(), run_id=run_id, content=entry["content"],
               refusals=list(dict.fromkeys(reasons)), **extra)

    try:
        with ThreadPoolExecutor(max_workers=min(workers, len(tasks)), thread_name_prefix="aaa-delegate") as pool:
            while True:
                cancelled = is_cancelled(parent_id)
                while len(active) < workers and not cancelled:
                    item = next(queue, None)
                    if item is None:
                        break
                    index, task = item
                    try:
                        if (not isinstance(task, dict) or task.keys() != {"ref", "input"}
                                or not isinstance(task["input"], str)):
                            raise ValueError("每项须包含 ref 与文本 input")
                        reasons = []
                        runnable = prepare(task["ref"], reasons, writers[index])
                        run_id = uuid4().hex
                        future = pool.submit(execute, index, runnable, run_id, reasons)
                        active[future] = (index, runnable, run_id, monotonic() + timeout, None)
                    except Exception as exc:
                        _logger.warning("委派项准备失败（ref=%s）：%s", task.get("ref") if isinstance(task, dict) else "?", type(exc).__name__)
                        result(index, "error", reason=str(exc) or type(exc).__name__)
                    cancelled = is_cancelled(parent_id)
                if cancelled:
                    for index, _ in queue:
                        result(index, "not_started", reason="主会话已请求取消")
                if not active:
                    break
                done, _ = wait(active, timeout=poll, return_when=FIRST_COMPLETED)
                now = monotonic()
                for future, (index, runnable, run_id, deadline, stop) in list(active.items()):
                    if future in done:
                        del active[future]
                        try:
                            future.result()
                        except Exception:
                            _logger.exception("delegation run failed: %s", run_id)
                            result(index, "error", run_id=run_id, reason="子任务运行失败；详见本地日志")
                        if stop:
                            results[index]["stop_requested"] = stop
                    elif stop is None:
                        stop = "parent_cancelled" if is_cancelled(parent_id) else "timeout" if now >= deadline else None
                        if stop:
                            runnable.cancel_run(run_id)
                            active[future] = (index, runnable, run_id, deadline, stop)
    except BaseException:
        # Ctrl-C 等中断穿出等待循环时，先对已启动的子任务补发取消，再向上抛。
        for future, (index, runnable, run_id, _deadline, _stop) in active.items():
            try:
                runnable.cancel_run(run_id)
            except Exception:
                _logger.warning("中断补发取消失败：%s", run_id)
            result(index, "cancelled", run_id=run_id, stop_requested="interrupted")
        raise
    for index, row in enumerate(results):
        if row is not None and writers[index] is not None:
            row["live_log"] = str(writers[index].path)
    return results


def make_delegation_tools(
    registry: DelegationRegistry, catalog, models, default_model, build_tools, settings,
    mode: str = MODE_READ, base=None, background_runner=None,
):
    def model_ref(spec):
        if "model" not in spec:
            return default_model
        resolved = catalog.resolve(spec["model"], models)
        if not isinstance(resolved, Resolved):
            raise ValueError(f"委派模型不在可用范围或名称不唯一：{spec['model']}")
        return resolved.ref

    names = _functions(build_tools()).keys()

    def check_actor(spec):
        model_ref(spec)
        unknown = set(spec.get("tools", ())) - names
        if unknown:
            raise ValueError(f"委派工具不可用：{', '.join(sorted(unknown))}")

    def prepare(owner, ref, reasons, changed, writer=None):
        bundle = registry.resolve(owner, ref)
        public = validate(bundle, registry.public, check_actor)

        def build(package, name):
            spec = package["definitions"][name]
            kind = spec["kind"]

            def build_ref(ref):
                if ref.startswith("public:"):
                    target = ref.removeprefix("public:")
                    return build(public[target], target)
                return build(package, ref)

            def step(spec):
                shape = spec["kind"]
                label = spec["name"]
                if shape == "parallel":
                    return Parallel(*(step(child) for child in spec["steps"]), name=label)
                if shape == "condition":
                    return Condition(name=label, evaluator=_condition(spec["after"], spec["equals"]),
                                     steps=[step(child) for child in spec["then"]],
                                     else_steps=[step(child) for child in spec.get("else", ())])
                return Step(name=label, **{shape: build_ref(spec["ref"])})

            if kind == "workflow":
                return Workflow(name=name, steps=[step(item) for item in spec["steps"]], telemetry=False)
            selection = model_ref(spec)
            tools = []
            if selected := spec.get("tools"):
                available = _functions(build_tools(
                    changed=changed,
                    vision=vision_of(catalog, selection.provider, selection.model_id),
                ))
                for tool_name in dict.fromkeys(selected):
                    fn = available[tool_name]
                    hooks = fn.tool_hooks or ()
                    if tool_name in JUDGED_TOOLS:
                        # 写类与命令类沿用主会话的判定；子任务没有审批通道，需拦截的直接拒绝。
                        fn.requires_confirmation = False
                        hooks = [_guard(tool_name, mode, base, reasons), *hooks]
                    elif fn.requires_confirmation:
                        fn.requires_confirmation = False
                        hooks = [_unavailable(tool_name, reasons), *hooks]
                    # 实时日志挂在拦截之外一层：被拒绝的调用同样留下记录。
                    fn.tool_hooks = [_log_tool(tool_name, writer), *hooks]
                    tools.append(fn)
            options = dict(name=name, model=catalog.build(selection.provider, selection.model_id),
                           tools=tools, instructions=spec["instructions"], telemetry=False)
            if kind == "team":
                members = [build_ref(member) for member in spec["members"]]
                if spec["mode"] == "tasks":
                    # Agno 3.1.12's execute_task sets status without refreshing dependencies.
                    options["instructions"] += (
                        "\nFor dependent tasks: after a member actually completes a prerequisite, "
                        "call the native update_task_status with its task ID and status completed "
                        "before executing the dependent task. Never mark a failed task completed."
                    )
                return Team(mode=TeamMode(spec["mode"]), members=members, **options)
            return Agent(id=name, **options)

        return build(bundle, bundle["entry"])

    def register_delegation(definition: dict, run_context: RunContext) -> str:
        """Register an Agent, Team or Workflow bundle {entry, definitions} in this session. Definitions are keyed by name; use public:name for saved dependencies."""
        try:
            registry.register(_owner(run_context), definition, check_actor)
            return encode({"ref": definition["entry"], "saved": False})
        except (ValueError, OSError, KeyError, TypeError, RecursionError) as exc:
            return encode({"error": str(exc)})

    def list_delegations(run_context: RunContext) -> str:
        """List visible delegation entries and the host's selectable child models and tools."""
        return encode({"entries": registry.discover(_owner(run_context)),
                       "models": [ref.display for ref in models], "tools": sorted(names)})

    def delegate_task(tasks: list[dict], run_context: RunContext, background: bool = False) -> str:
        """Run registered entries supplied as {ref, input}. By default wait for results in input order. In an interactive session, background=true returns native run IDs without waiting for completion."""
        owner = _owner(run_context)
        if not isinstance(tasks, list) or not tasks:
            return encode({"error": "tasks 必须是非空数组"})
        gate = _validate_batch_tasks(tasks)
        if gate:
            return encode({"error": f"批量派发被质量门拒绝：{gate}"})
        parent_id = parent_run_id.get() or run_context.run_id
        if background:
            if background_runner is None or background_runner.loop is None:
                return encode({"error": "后台委派仅在交互会话可用"})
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
                        writer.event(status, content[:200])
                    return {
                        **row, "status": status, "run_id": output.run_id,
                        "changed_files": sorted(changed) if changed else [],
                        "refusals": list(dict.fromkeys(reasons)),
                        **_budgeted_summary(content, budget, directory / f"task-{index}.summary.md"),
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
        changed: set[str] = set() if mode == MODE_WRITE else None
        try:
            # 结果保持「任务行」语义；批级字段（改动汇总/批摘要/实时日志）挂在外层，不挤进行行。
            results = _run_batch(
                tasks, parent_id, settings,
                lambda ref, reasons, writer: prepare(owner, ref, reasons, changed, writer),
                logs_root=LOGS_ROOT,
            )
            payload = {
                "tasks": results,
                "changed_files": sorted(changed) if changed else [],
                "batch_summary": describe_batch(registry, tasks).splitlines()[0],
            }
            live_logs = [row["live_log"] for row in results if row and row.get("live_log")]
            if live_logs:
                payload["live_logs"] = live_logs
            return encode(payload)
        except Exception:
            _logger.exception("delegate_task 批次失败")
            return encode({"error": "委派批次执行失败；详见本地日志"})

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
    # workspace-write 的批内授权：每次 delegate_task 暂停一次，批准即本批有效。
    delegate_fn.requires_confirmation = mode == MODE_WRITE
    # Agno Function 是 pydantic 模型，非字段属性必须走 object.__setattr__。
    object.__setattr__(delegate_fn, "batch_describer", _make_describer(registry))
    return [register_delegation, list_delegations, delegate_fn, save]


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
        if (args or {}).get("background"):
            return "后台派发（批次提交后继续对话）\n" + describe_batch(registry, tasks, detail)
        return describe_batch(registry, tasks, detail)
    return describe
