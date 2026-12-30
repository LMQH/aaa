"""一轮运行的装配：从 AppState 投影出 stream_run / stream_continue 共用的运行参数。

调用点只补本轮独有的参数（文本、图片、审批句柄、用量回调、续跑 id 等）。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Set

from ..boundary.policy import (
    APPROVAL_ON_REQUEST,
    MODE_READ,
    OverrideScope,
    SandboxPolicy,
    sandbox_policy,
)
from ..memory import MemoryHost


def user_id(state) -> str:
    return str(state.settings.get("memory.user_id"))


def judge_scope(state) -> tuple:
    """拦截判定的相对路径起点、当前权限模式、交互偏好、沙箱可用性与策略值对象。"""
    mode = state.effective_sandbox_mode() if hasattr(state, "effective_sandbox_mode") else getattr(state, "mode", MODE_READ)
    base = Path.cwd().resolve()
    approval = getattr(state, "approval", APPROVAL_ON_REQUEST)
    sb = getattr(state, "sandbox", None)
    sandbox_available = bool(sb.probe().available) if sb is not None else True
    return base, mode, approval, sandbox_available, sandbox_policy(mode, base)


@dataclass(frozen=True)
class TurnContext:
    agent: Any
    session_id: str
    user_id: str
    judge_base: Path
    judge_mode: str
    approval: str
    sandbox_available: bool
    sandbox_policy_obj: SandboxPolicy
    confirm_detail: bool
    channel: str
    attribution: Optional[Dict[str, Any]]
    memory: Optional[MemoryHost]
    tool_allows: Optional[Set[str]]
    work_mode: str = "default"
    run_kind: str = "non_interactive"
    override_scope: Optional[OverrideScope] = None
    unsandboxed_session_trusted: Optional[Callable[[str, Path], bool]] = None
    grant_unsandboxed_session: Optional[Callable[[str, Path], bool]] = None

    @classmethod
    def from_state(
        cls,
        state,
        *,
        approval: Optional[str] = None,
        interactive: bool = False,
    ) -> "TurnContext":
        judge_base, judge_mode, state_approval, sandbox_available, policy_obj = judge_scope(state)
        effective_approval = state_approval if approval is None else approval
        work_mode = str(getattr(state, "work_mode", "default") or "default")
        run_kind = "main_interactive" if interactive else "non_interactive"
        scope = OverrideScope(
            session_id=state.session_id,
            cwd=str(judge_base.resolve()),
            run_kind=run_kind,
            work_mode=work_mode,
            mode=judge_mode,
            approval=effective_approval,
            sandbox_available=sandbox_available,
        )
        trusted_cb = (
            getattr(state, "has_unsandboxed_session_grant", None)
            if interactive and callable(getattr(state, "has_unsandboxed_session_grant", None))
            else None
        )
        grant_cb = (
            getattr(state, "grant_unsandboxed_session", None)
            if interactive and callable(getattr(state, "grant_unsandboxed_session", None))
            else None
        )
        return cls(
            agent=state.runnable,
            session_id=state.session_id,
            user_id=user_id(state),
            judge_base=judge_base,
            judge_mode=judge_mode,
            approval=effective_approval,
            sandbox_available=sandbox_available,
            sandbox_policy_obj=policy_obj,
            confirm_detail=bool(state.settings.get("cli.confirm_detail")),
            channel=state.provider,
            attribution=state.run_attribution() if hasattr(state, "run_attribution") else None,
            memory=state.memory if isinstance(state.memory, MemoryHost) else None,
            tool_allows=getattr(state, "tool_allows", None),
            work_mode=work_mode,
            run_kind=run_kind,
            override_scope=scope,
            unsandboxed_session_trusted=trusted_cb,
            grant_unsandboxed_session=grant_cb,
        )

    def kwargs(self) -> Dict[str, Any]:
        """stream_run / stream_continue 共用的关键字参数（不含 agent、session_id、approved）。"""
        return {
            "user_id": self.user_id,
            "judge_base": self.judge_base,
            "judge_mode": self.judge_mode,
            "confirm_detail": self.confirm_detail,
            "channel": self.channel,
            "attribution": self.attribution,
            "memory": self.memory,
            "tool_allows": self.tool_allows,
            "approval": self.approval,
            "sandbox_available": self.sandbox_available,
            "sandbox_policy_obj": self.sandbox_policy_obj,
            "work_mode": self.work_mode,
            "run_kind": self.run_kind,
            "override_scope": self.override_scope,
            "unsandboxed_session_trusted": self.unsandboxed_session_trusted,
            "grant_unsandboxed_session": self.grant_unsandboxed_session,
        }
