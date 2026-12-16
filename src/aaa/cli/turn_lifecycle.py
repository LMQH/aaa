"""一轮对话的目标与工作模式生命周期：轮前准备、轮末推进与主线程收尾。

UI 只负责把最终的通知、契约卡片与续跑指令渲染出来，不再判断
「这轮算不算目标轮」「哪一步失败降级成 notice」。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from typing import Any, Dict, List, Optional, Tuple

from ..sessions import goals as goal_store
from ..sessions.goals import PAUSE_NEEDS_USER, STATUS_ACTIVE, STATUS_PAUSED
from .goal import advance_session_goal, invalidated_acceptance
from .render import sanitize
from .work_mode_runtime import advance_work_mode_runtime, prepare_work_mode_turn

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TurnNotice:
    """一行提示：kind 对应 ui.GLYPH 的键（dot / fail），text 已可直接打印。"""

    kind: str
    text: str


@dataclass(frozen=True)
class PreparedTurn:
    """轮前准备结果：本轮文本、待显示通知，以及是否允许启动。"""

    text: str
    notices: Tuple[TurnNotice, ...] = ()
    allowed: bool = True


@dataclass(frozen=True)
class TurnRender:
    """主线程轮末要渲染的结果：通知、契约草案与自动续跑指令。"""

    notices: Tuple[TurnNotice, ...] = ()
    contract: Optional[Any] = None
    next_prompt: Optional[str] = None
    next_mode: str = ""
    delay: float = 0.0


class TurnLifecycle:
    """一次交互轮的生命周期：prepare（轮前）→ advance（worker 线程）→ finalize（主线程）。"""

    def __init__(self, state, session_id: str, *, user_text: str,
                 auto_goal: bool, background_wake: bool) -> None:
        self.state = state
        self.session_id = session_id
        self.user_text = user_text
        self.auto_goal = auto_goal
        self.prepared: Optional[Dict] = None
        goal = getattr(state, "goal", None)
        self.goal_turn = state.work_mode == "goal" and not state.goal_clarifying and goal is not None
        self.goal_was_active = self.goal_turn and goal.status == STATUS_ACTIVE
        self.goal_reply_turn = bool(
            self.goal_turn and not auto_goal and not background_wake and user_text
            and goal.status == STATUS_PAUSED and goal.pause_kind == PAUSE_NEEDS_USER
        )

    def prepare(self, text: str) -> PreparedTurn:
        """轮前：准备自定义工作模式，返回本轮文本与需要展示的通知。"""
        prepared = prepare_work_mode_turn(self.state, self.session_id, self.user_text)
        self.prepared = prepared
        if prepared is None:
            return PreparedTurn(text=text)
        notices: List[TurnNotice] = []
        item = prepared["state"]
        if prepared.get("notice"):
            notices.append(TurnNotice("dot", sanitize(prepared["notice"])))
        if item.status != STATUS_ACTIVE or not item.run_authorized or item.blockers:
            if item.data.get("_pending_contract"):
                notices.append(TurnNotice("dot", "输入 /work 审阅契约，批准后才会开始。"))
            elif not prepared.get("notice"):
                notices.append(TurnNotice("dot", "模式任务未运行，请用 /work 管理。"))
            return PreparedTurn(text=text, notices=tuple(notices), allowed=False)
        if prepared.get("next"):
            text = f"{text}\n\n{prepared['next']}"
        return PreparedTurn(text=text, notices=tuple(notices))

    def resume_run_id(self) -> Optional[str]:
        """自动续跑目标时，接续上一轮因瞬时故障停下的 Agno 原生运行。"""
        if self.auto_goal and self.goal_was_active:
            return getattr(self.state.goal, "resume_run_id", "") or None
        return None

    def advance(self, summary: Dict, *, started_at: Optional[float] = None,
                cancelled: bool = False) -> None:
        """worker 线程轮末：捕捉澄清契约、推进目标与工作模式，结果写入 summary。"""
        state, session_id = self.state, self.session_id
        if (state.work_mode == "goal" and state.goal_clarifying
                and not summary.get("error") and not summary.get("cancelled")
                and not summary.get("interrupted")):
            contract = state.receive_goal_clarification(str(summary.get("content") or ""))
            if contract is not None:
                summary["goal_contract"] = contract
        work_started = started_at if (self.goal_was_active or self.goal_reply_turn) else None
        try:
            goal_info = advance_session_goal(
                state, session_id, summary, self.user_text, was_active=self.goal_was_active,
                started_at=work_started,
            ) if self.goal_turn else None
        except Exception as exc:
            logger.exception("advancing goal failed")
            goal_info = {"notice": f"目标状态处理失败：{exc}"}
        if goal_info is not None:
            summary["goal"] = goal_info
        try:
            mode_info = advance_work_mode_runtime(
                state, session_id, summary, self.user_text,
            ) if self.prepared is not None and not cancelled else None
        except Exception as exc:
            logger.exception("advancing work mode runtime failed")
            mode_info = {"notice": f"工作模式运行处理失败：{exc}", "next": None}
        if mode_info is not None:
            summary["work_mode_runtime"] = mode_info


def finalize_turn(state, summary: Dict, *, cancelled: bool) -> TurnRender:
    """主线程轮末：合并取消竞态、应用目标状态，整理要显示的通知与自动续跑指令。"""
    notices: List[TurnNotice] = []
    next_prompt: Optional[str] = None
    next_mode = ""
    delay = 0.0
    goal_info = summary.get("goal")
    if isinstance(goal_info, dict):
        goal = goal_info.get("goal")
        if cancelled and goal and state.goal and state.goal.status == STATUS_PAUSED:
            # Esc 可发生在工作线程落库与 UI 消费结果之间。
            if goal.status != STATUS_PAUSED or goal.pause_kind != state.goal.pause_kind:
                goal = replace(
                    state.goal, tokens_used=goal.tokens_used, turns=goal.turns,
                    turns_total=goal.turns_total, elapsed_ms=goal.elapsed_ms,
                    acceptance=invalidated_acceptance(state.goal, summary),
                )
                goal_store.save(state.session_id, goal)
            goal_info = {}
        if goal is not None:
            try:
                state.apply_goal(goal)
            except Exception as exc:
                logger.exception("applying goal state failed")
                notices.append(TurnNotice("fail", f"更新目标执行体失败：{exc}"))
        notice = goal_info.get("notice")
        if notice:
            notices.append(TurnNotice("dot", notice))
        next_prompt = goal_info.get("next")
        if next_prompt:
            next_mode = "goal"
            delay = float(goal_info.get("delay") or 0.0)
    mode_info = summary.get("work_mode_runtime")
    if isinstance(mode_info, dict) and not cancelled:
        notice = mode_info.get("notice")
        if notice:
            notices.append(TurnNotice("dot", sanitize(notice)))
        if mode_info.get("next"):
            next_prompt = mode_info["next"]
            next_mode = state.work_mode
    return TurnRender(
        notices=tuple(notices),
        contract=summary.get("goal_contract"),
        next_prompt=next_prompt,
        next_mode=next_mode,
        delay=delay,
    )
