"""`/workflow`：列出、查看、前台运行与查看运行记录独立 Workflow 资产。"""

from __future__ import annotations

import asyncio
import json
import threading
from pathlib import Path

from agno.db.sqlite import SqliteDb

from ...boundary.policy import APPROVAL_NEVER, sandbox_policy
from ...config.paths import WORKFLOW_RUNS_FILE
from ...runtime.agent import tools_for_policy
from ...runtime.workflow_runtime import make_workflow_runtime
from ...workflow.definition import (
    describe_definition,
    has_human_review,
    validate_inputs,
)
from ..render import sanitize
from ..run import HumanEmitter, PlainEmitter
from ..state import AppState
from ..ui import GLYPH, ellipsize

_STATUS = {
    "completed": "已完成",
    "error": "失败",
    "cancelled": "已取消",
    "paused": "已暂停",
    "running": "运行中",
    "pending": "排队中",
}


def _owner(state: AppState):
    try:
        return state.delegation_owner
    except Exception:
        return (str(state.settings.get("memory.user_id")), state.session_id)


def _status(value) -> str:
    key = getattr(value, "value", value)
    return _STATUS.get(str(key).lower(), str(key))


def _list(state: AppState) -> None:
    entries = state.workflows.discover(_owner(state))
    if not entries:
        print("暂无 Workflow。可用 /workflow show <名称> 查看，或让主 Agent 注册并运行。")
        return
    print(f"Workflow（{len(entries)}）：")
    for entry in entries:
        saved = "已保存" if entry.get("saved") else "临时"
        desc = sanitize(str(entry.get("description") or "").strip())
        print(f"- {entry['name']}（{saved}）" + (f"：{desc}" if desc else ""))


def _show(state: AppState, argument: str) -> None:
    name = argument.strip()
    if not name:
        print("用法：/workflow show <名称>")
        return
    try:
        definition = state.workflows.resolve(_owner(state), name)
    except ValueError as exc:
        print(f"{GLYPH['fail']} {exc}")
        return
    print(sanitize(describe_definition(definition, detail=True)))


def _format_steps(steps, indent: int = 0) -> list[str]:
    lines: list[str] = []
    pad = "  " * indent
    for step in steps or ():
        if isinstance(step, list):
            lines.extend(_format_steps(step, indent))
            continue
        name = getattr(step, "step_name", None) or (step.get("name") if isinstance(step, dict) else "?")
        ok = getattr(step, "success", None) if not isinstance(step, dict) else step.get("success")
        content = getattr(step, "content", None) if not isinstance(step, dict) else step.get("content")
        error = getattr(step, "error", None) if not isinstance(step, dict) else step.get("error")
        mark = GLYPH["ok"] if ok else GLYPH["fail"]
        preview = str(content or "").split("\n", 1)[0]
        suffix = f" · {error}" if error else (f" · {preview[:100]}" if preview else "")
        lines.append(f"{pad}- {mark} {name}{suffix}")
        children = getattr(step, "steps", None) if not isinstance(step, dict) else step.get("steps")
        if children:
            lines.extend(_format_steps(children, indent + 1))
    return lines


def _runs(state: AppState, argument: str) -> None:
    background = getattr(state, "background_delegation", None)
    if background is None:
        print("本会话没有 Workflow 运行记录。")
        return
    limit = int(state.settings.get("workflow.run_list_limit"))
    runs = background.workflow_results(_owner(state), limit=max(limit, 1) if argument else limit)
    if not runs:
        print("本会话没有 Workflow 运行记录。")
        return
    arg = argument.strip()
    if arg:
        detail = next((run for run in runs if str(getattr(run, "run_id", "")) == arg or str(getattr(run, "run_id", "")).startswith(arg)), None)
        if detail is not None:
            metadata = getattr(detail, "metadata", None) or {}
            print(f"Workflow：{metadata.get('workflow') or detail.workflow_name or '?'}")
            print(f"运行：{detail.run_id} · {_status(detail.status)}")
            if getattr(detail, "content", None) is not None:
                print("内容：")
                print(sanitize(str(detail.content)))
            step_lines = _format_steps(getattr(detail, "step_results", None) or ())
            if step_lines:
                print("步骤：")
                print("\n".join(sanitize(line) for line in step_lines))
            return
        runs = [run for run in runs if str((getattr(run, "metadata", None) or {}).get("workflow") or "") == arg]
        if not runs:
            print("没有匹配的 Workflow 运行记录。")
            return
    for run in runs:
        metadata = getattr(run, "metadata", None) or {}
        content = str(getattr(run, "content", None) or "").split("\n", 1)[0]
        print(sanitize(
            f"- {_status(run.status)} · {metadata.get('workflow') or getattr(run, 'workflow_name', '?')}"
            f" · {str(run.run_id)[:8]} · {ellipsize(content, 80)}"
        ))


def _build_runtime(state: AppState, emitter, ask_callback):
    base = Path.cwd()
    mode = state.effective_sandbox_mode() if hasattr(state, "effective_sandbox_mode") else state.mode
    policy = sandbox_policy(mode, base)
    settings = state.settings
    sandbox = state.sandbox
    sandbox_ok = sandbox.probe().available
    models = state.scope() if hasattr(state, "scope") else ()
    default_model = state.model_ref if hasattr(state, "model_ref") else None
    governance = settings.governance
    secret_default = state.secret_default_ref() if hasattr(state, "secret_default_ref") else default_model

    def build_tools(changed=None, vision=None, child_policy=None):
        return tools_for_policy(
            child_policy or policy, settings, cwd=base, sandbox=sandbox,
            changed=changed, vision=vision,
        )

    return make_workflow_runtime(
        state.workflows,
        state.delegation,
        state.catalog,
        models,
        default_model,
        build_tools,
        settings,
        mode=mode,
        base=base,
        parent_policy=policy,
        sandbox=sandbox,
        sandbox_available=sandbox_ok,
        governance=governance,
        secret_default_ref=secret_default,
        skills=getattr(state, "plugin_skills", None),
        approval=getattr(state, "approval", APPROVAL_NEVER),
        ask_approval=ask_callback,
    )


def _ask_user_input(requirement):
    fields = getattr(requirement, "user_input_schema", None) or []
    values = {}
    try:
        if not fields:
            text = input(f"{getattr(requirement, 'user_input_message', None) or '请输入步骤输入'}：").strip()
            values["input"] = text
        else:
            for field in fields:
                name = getattr(field, "name", None) or (field.get("name") if isinstance(field, dict) else None)
                if not name:
                    continue
                desc = getattr(field, "description", None) or (field.get("description") if isinstance(field, dict) else "")
                prompt = f"{name}" + (f"（{desc}）" if desc else "") + "："
                value = input(prompt)
                if value == "" and not (getattr(field, "required", True) if not isinstance(field, dict) else field.get("required", True)):
                    continue
                values[name] = value
    except (EOFError, KeyboardInterrupt):
        return None
    return values


def _ask_route(requirement):
    choices = list(getattr(requirement, "available_choices", None) or ())
    print("可选分支：" + "、".join(str(item) for item in choices))
    try:
        value = input("选择分支：" if not getattr(requirement, "allow_multiple_selections", False) else "选择分支（逗号分隔）：").strip()
    except (EOFError, KeyboardInterrupt):
        return None
    if getattr(requirement, "allow_multiple_selections", False):
        selected = [item.strip() for item in value.split(",") if item.strip() in choices]
        return selected or None
    return value if value in choices else None


def _render_event(emitter, event) -> None:
    kind = getattr(event, "event", type(event).__name__)
    guide = getattr(emitter, "_guide_line", None)
    if guide is None:
        return
    if kind == "StepStarted":
        guide("  ", GLYPH["title"], f"步骤 {getattr(event, 'step_name', None) or '?'}")
    elif kind == "StepCompleted":
        response = getattr(event, "step_response", None)
        ok = getattr(response, "success", True) if response is not None else True
        mark = GLYPH["ok"] if ok else GLYPH["fail"]
        content = str(getattr(event, "content", None) or "").split("\n", 1)[0]
        suffix = f" · {ellipsize(content, 72)}" if content else ""
        guide("    ", GLYPH["branch"], f"{mark} {getattr(event, 'step_name', None) or '?'}{suffix}")
    elif kind == "StepProgress":
        content = str(getattr(event, "content", None) or "").split("\n", 1)[0]
        if content:
            guide("    ", GLYPH["mark"], f"{getattr(event, 'step_name', None) or '?'} · {ellipsize(content, 72)}")
    elif kind in ("StepPaused", "RouterPaused"):
        guide("  ", GLYPH["warn"], f"步骤 {getattr(event, 'step_name', None) or '?'} 等待确认")
    elif kind == "StepError":
        guide("    ", GLYPH["fail"], f"{getattr(event, 'step_name', None) or '?'} · {getattr(event, 'error', '') or getattr(event, 'content', '')}")


def _run_in_thread(factory):
    async def runner():
        return await factory()

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(runner())
    result = []
    errors = []

    def target():
        try:
            result.append(asyncio.run(runner()))
        except BaseException as exc:  # pragma: no cover - 由调用方上报
            errors.append(exc)

    thread = threading.Thread(target=target, name="aaa-workflow", daemon=False)
    thread.start()
    thread.join()
    if errors:
        raise errors[0]
    return result[0] if result else None


def _run(state: AppState, argument: str) -> None:
    parts = argument.strip().split(None, 1)
    if not parts:
        print("用法：/workflow run <名称> [输入]")
        return
    name = parts[0]
    rest = parts[1] if len(parts) > 1 else ""
    owner = _owner(state)
    try:
        definition = state.workflows.resolve(owner, name)
    except ValueError as exc:
        print(f"{GLYPH['fail']} {exc}")
        return
    if isinstance(definition, dict) and "inputs" in definition:
        if not rest.strip():
            print("该 Workflow 需要 JSON 对象输入；用法：/workflow run <名称> '{\"key\": \"value\"}'")
            return
        try:
            parsed = json.loads(rest)
        except ValueError as exc:
            print(f"{GLYPH['fail']} 输入不是合法 JSON：{exc}")
            return
        try:
            input_value = validate_inputs(definition, parsed)
        except ValueError as exc:
            print(f"{GLYPH['fail']} {exc}")
            return
    else:
        input_value = rest

    interactive = bool(getattr(state, "interactive", False))
    if has_human_review(definition) and not interactive:
        print(f"{GLYPH['fail']} 该 Workflow 含 human_review 步骤，仅支持交互式前台 /workflow run")
        return
    settings = state.settings
    if interactive:
        emitter = HumanEmitter(
            theme=lambda: str(settings.get("ui.theme")),
            settings_get=settings.get,
        )
    else:
        emitter = PlainEmitter()

    def ask_callback(name_: str, args, description=None):
        return bool(emitter.ask_approval(
            name_, args, description=description, allow_always=False, mandatory=True,
        ))

    runtime = _build_runtime(state, emitter, ask_callback)
    db_path = WORKFLOW_RUNS_FILE

    async def execute():
        db = SqliteDb(db_file=str(db_path))
        try:
            return await runtime.run_foreground(
                owner, name, input_value, db=db,
                on_event=lambda event: _render_event(emitter, event),
                ask_approval=ask_callback,
                ask_user_input=_ask_user_input,
                ask_route_selection=_ask_route,
            )
        finally:
            try:
                db.db_engine.dispose()
            except Exception:
                pass

    try:
        result = _run_in_thread(execute)
    except KeyboardInterrupt:
        print(f"\n{GLYPH['fail']} Workflow 已中断")
        return
    except Exception as exc:
        print(f"{GLYPH['fail']} Workflow 运行失败：{exc}")
        return
    finally:
        try:
            emitter.close()
        except Exception:
            pass
    if result is None:
        print(f"{GLYPH['fail']} Workflow 运行失败")
        return
    content = str(result.get("content") or "")
    if result.get("error"):
        if content:
            print(sanitize(content))
        print(f"{GLYPH['fail']} Workflow {name} {_status(result.get('status'))} · run_id {result.get('run_id')}")
    else:
        if content:
            print(sanitize(content))
        refusals = result.get("reasons") or []
        for reason in refusals:
            print(sanitize(f"{GLYPH['warn']} {reason}"))
        print(f"{GLYPH['ok']} Workflow {name} 已完成 · run_id {result.get('run_id')}")


def _workflow_command(state: AppState, argument: str) -> None:
    """`/workflow [list|show <名>|run <名> [输入]|runs [名称|run_id]]`。"""
    parts = argument.strip().split(None, 1)
    sub = parts[0] if parts else ""
    rest = parts[1] if len(parts) > 1 else ""
    if sub in ("", "list"):
        _list(state)
    elif sub in ("show", "view"):
        _show(state, rest)
    elif sub == "run":
        _run(state, rest)
    elif sub == "runs":
        _runs(state, rest)
    else:
        print("用法：/workflow [list | show <名称> | run <名称> [输入] | runs [名称|run_id]]")
