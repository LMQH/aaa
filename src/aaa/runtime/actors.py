"""共享的 Agent / Team 装配：模型绑定、工具权限钩子与沙箱策略收窄。"""

from __future__ import annotations

import asyncio
import logging
from functools import wraps
from inspect import iscoroutinefunction
from pathlib import Path
from typing import Callable, Optional, Union

from agno.agent import Agent
from agno.team import Team, TeamMode
from agno.tools.function import Function

from ..boundary.policy import (
    APPROVAL_NEVER,
    JUDGE_ALLOW,
    JUDGE_CONFIRM,
    JUDGED_TOOLS,
    get_tool_meta,
    judge,
    narrow_sandbox_policy,
    sandbox_policy,
)
from ..model.binding import ModelBinder
from ..model.catalog import ModelRef, Resolved, resolve_of, vision_of
from ..model.governance import (
    CHAT_TABLES,
    ROLE_CHAT,
    THINKING_DEFAULT,
    THINKING_LEVELS,
    ModelGovernance,
    ResolvedTarget,
    TableEntry,
    merge_model_channels,
)
from ..model.provider import MODEL_KIND_LLM
from ..sandbox import Sandbox, default_sandbox

logger = logging.getLogger(__name__)


def functions_by_name(tools):
    return {fn.name: fn for tool in tools for fn in (
        tool.functions.values() if hasattr(tool, "functions") else
        (tool if isinstance(tool, Function) else Function.from_callable(tool),)
    )}


def _guard(
    name, child_policy, base, reasons, *,
    sandbox_available=True, read_only_tool=None, always_ask=False,
    approval=APPROVAL_NEVER, ask_approval=None,
):
    """子任务/前台 Workflow 的工具拦截：调用前按双轴策略判定，越界与危险动作拒绝并回填理由。"""

    def check(function_call, arguments):
        verdict, reason = judge(
            name, arguments, base, child_policy.mode,
            approval=approval,
            sandbox_available=sandbox_available,
            policy=child_policy,
            read_only_tool=read_only_tool,
            always_ask=always_ask,
        )
        if verdict == JUDGE_ALLOW:
            return function_call(**arguments)
        if verdict == JUDGE_CONFIRM and ask_approval is not None:
            if ask_approval(name, arguments, reason):
                return function_call(**arguments)
            reason = reason or "用户拒绝"
        text = f"{name} 未执行（子任务没有审批通道）：{reason}" if approval == APPROVAL_NEVER else (
            f"{name} 未执行：{reason}"
        )
        reasons.append(text)
        return text

    return check


def _unavailable(name, reasons, *, approval=APPROVAL_NEVER, ask_approval=None):
    """需要用户确认的非判定类工具。"""

    def check(function_call, arguments):
        if approval != APPROVAL_NEVER and ask_approval is not None:
            if ask_approval(name, arguments, f"{name} 需要用户确认"):
                return function_call(**arguments)
            reason = f"{name} 未执行：用户拒绝"
        else:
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


class ActorFactory:
    """把定义里的 agent/team spec 装配成 Agno 对象。模型绑定、工具与边界由宿主注入。"""

    def __init__(
        self,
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
        governance: Optional[Union[ModelGovernance, Callable[[], ModelGovernance]]] = None,
        secret_default_ref: Optional[ModelRef] = None,
        skills=None,
        approval: str = APPROVAL_NEVER,
        ask_approval=None,
    ):
        self.catalog = catalog
        self.models = models
        self.default_model = default_model
        self.build_tools = build_tools
        self.settings = settings
        self.mode = mode
        self.base = Path(base).resolve() if base is not None else Path.cwd().resolve()
        self.parent_policy = parent_policy or sandbox_policy(mode, self.base)
        self.sandbox = sandbox if sandbox is not None else default_sandbox()
        self.sandbox_available = sandbox_available
        self.skills = skills
        self.approval = approval
        self.ask_approval = ask_approval
        self.binder = ModelBinder(catalog, governance, secret_default_ref or default_model)
        self.names = functions_by_name(build_tools()).keys()

    def resolve_actor_target(self, spec) -> ResolvedTarget:
        if "model" not in spec:
            if self.binder.current_governance() is not None:
                return self.binder.role(ROLE_CHAT)
            return self.binder.unpinned(
                TableEntry(self.default_model.provider, self.default_model.model_id),
                role_id=ROLE_CHAT,
            )
        raw_model = str(spec["model"]).strip()
        lowered = raw_model.lower()
        if lowered in CHAT_TABLES:
            return self.binder.table(lowered, role_id=ROLE_CHAT)
        thinking = THINKING_DEFAULT
        resolved = resolve_of(self.catalog, raw_model, self.models, kind=MODEL_KIND_LLM)
        if not isinstance(resolved, Resolved) and ":" in raw_model:
            head, suffix = raw_model.rsplit(":", 1)
            if suffix in THINKING_LEVELS:
                candidate = resolve_of(self.catalog, head, self.models, kind=MODEL_KIND_LLM)
                if isinstance(candidate, Resolved):
                    resolved, thinking = candidate, suffix
        if not isinstance(resolved, Resolved):
            raise ValueError(f"委派模型不在可用 chat 范围或名称不唯一：{spec['model']}")
        return self.binder.unpinned(
            TableEntry(resolved.ref.provider, resolved.ref.model_id, thinking),
            role_id=ROLE_CHAT,
        )

    def check_sandbox(self, child_mode, parent_mode=None):
        enclosing = (
            narrow_sandbox_policy(self.parent_policy, parent_mode, base=self.base)
            if parent_mode is not None
            else self.parent_policy
        )
        narrow_sandbox_policy(enclosing, child_mode, base=self.base)

    def check_actor(self, spec, parent_mode=None):
        self.resolve_actor_target(spec)
        self.check_sandbox(spec.get("sandbox_mode"), parent_mode)
        unknown = set(spec.get("tools", ())) - self.names
        if unknown:
            raise ValueError(f"委派工具不可用：{', '.join(sorted(unknown))}")

    def _build_options(self, name, spec, parent_policy, channels, changed, reasons, writer):
        target = self.resolve_actor_target(spec)
        if channels is not None:
            merge_model_channels(channels, target)
        child_policy = narrow_sandbox_policy(parent_policy, spec.get("sandbox_mode"), base=self.base)
        selection = target.primary
        tools = []
        if selected := spec.get("tools"):
            available = functions_by_name(
                self.build_tools(
                    changed=changed,
                    vision=vision_of(self.catalog, selection.provider, selection.model_id),
                    child_policy=child_policy,
                )
            )
            for tool_name in dict.fromkeys(selected):
                fn = available[tool_name]
                hooks = fn.tool_hooks or ()
                read_only_tool, always_ask = get_tool_meta(fn)
                if tool_name in JUDGED_TOOLS:
                    fn.requires_confirmation = False
                    hooks = [
                        _guard(
                            tool_name, child_policy, self.base, reasons,
                            sandbox_available=self.sandbox_available,
                            approval=self.approval, ask_approval=self.ask_approval,
                        ),
                        *hooks,
                    ]
                elif read_only_tool is not None or always_ask or tool_name.startswith("mcp_"):
                    fn.requires_confirmation = False
                    hooks = [
                        _guard(
                            tool_name, child_policy, self.base, reasons,
                            sandbox_available=self.sandbox_available,
                            read_only_tool=read_only_tool, always_ask=always_ask,
                            approval=self.approval, ask_approval=self.ask_approval,
                        ),
                        *hooks,
                    ]
                elif fn.requires_confirmation:
                    fn.requires_confirmation = False
                    hooks = [
                        _unavailable(
                            tool_name, reasons,
                            approval=self.approval, ask_approval=self.ask_approval,
                        ),
                        *hooks,
                    ]
                fn.tool_hooks = [_log_tool(tool_name, writer), *hooks]
                if fn.entrypoint is not None and not iscoroutinefunction(fn.entrypoint):
                    fn.entrypoint = _offload(fn.entrypoint)
                tools.append(fn)
        child_model = self.binder.build(target, http_mode="async")
        child_fallbacks = self.binder.build_fallbacks(target, http_mode="async")
        options = dict(
            name=name,
            model=child_model,
            tools=tools,
            instructions=spec["instructions"],
            telemetry=False,
        )
        return child_policy, options, target, child_fallbacks

    def build_agent(
        self, name, spec, parent_policy, channels=None, changed=None,
        *, reasons=None, writer=None,
    ) -> Agent:
        child_policy, options, _target, child_fallbacks = self._build_options(
            name, spec, parent_policy, channels, changed, reasons if reasons is not None else [], writer,
        )
        return Agent(id=name, fallback_models=child_fallbacks or None, **options)

    def build_team(
        self, name, spec, parent_policy, channels, build_member, changed=None,
        *, reasons=None, writer=None,
    ) -> Team:
        child_policy, options, _target, child_fallbacks = self._build_options(
            name, spec, parent_policy, channels, changed, reasons if reasons is not None else [], writer,
        )
        members = [build_member(member, child_policy) for member in spec["members"]]
        if spec["mode"] == "tasks":
            # Agno 3.1.12's execute_task sets status without refreshing dependencies.
            options["instructions"] += (
                "\nFor dependent tasks: after a member actually completes a prerequisite, "
                "call the native update_task_status with its task ID and status completed "
                "before executing the dependent task. Never mark a failed task completed."
            )
        return Team(mode=TeamMode(spec["mode"]), members=members, **options)
