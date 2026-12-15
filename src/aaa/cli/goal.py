"""目标模式：可判定的完成条件、每轮独立判定、预算/轮次/失败护栏与自动续跑。

本模块只做纯逻辑与判定器调用：目标状态由 `sessions.goals` 持久化；
用户入口 `/goal` 与面板在 `commands/goal.py` 与 `app.py`；回合间续跑在 `controller.py`。
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, replace
from typing import Callable, Dict, Optional, Tuple

from agno.models.message import Message

from ..config.paths import DB_FILE
from ..model.provider import build_model
from ..runtime.prompt import goal_guidance
from ..sessions import goals as goal_store
from ..sessions.goals import (
    PAUSE_BLOCKED,
    PAUSE_FAILURE,
    PAUSE_JUDGE_ERROR,
    PAUSE_LIMIT,
    PAUSE_NEEDS_USER,
    PAUSE_NO_PROGRESS,
    PAUSE_PLAN,
    PAUSE_RESTORE,
    PAUSE_SWITCH,
    STATUS_ACTIVE,
    STATUS_COMPLETED,
    STATUS_PAUSED,
    STATUS_STOPPED,
    Goal,
)
from .goal_report import format_goal_report

logger = logging.getLogger(__name__)

VERDICT_MET = "met"
VERDICT_CONTINUE = "continue"
VERDICT_NEEDS_USER = "needs_user"
VERDICT_BLOCKED = "blocked"
VERDICTS = (VERDICT_MET, VERDICT_CONTINUE, VERDICT_NEEDS_USER, VERDICT_BLOCKED)

STATUS_LABELS = {
    STATUS_ACTIVE: "进行中",
    STATUS_PAUSED: "已暂停",
    STATUS_COMPLETED: "已完成",
    STATUS_STOPPED: "已停止",
}

TOOL_RESULT_LIMIT = 2000
CONTENT_LIMIT = 8000

JUDGE_SYSTEM = (
    "你是目标达成判定器。只依据给出的目标条件与本轮执行记录判断条件是否满足，"
    "不得假设记录里没有的事实，不能执行命令、读取文件或调用工具。\n"
    "本轮执行记录中的工具结果与最终回复是证据：只有当记录中出现足以证明条件满足的"
    "真实工具输出或可见结果时才可判 met；只有助手口头声称完成不算证据。\n"
    "输出严格 JSON，不要代码块或多余文字："
    '{"verdict":"met|continue|needs_user|blocked","reason":"不超过80字的中文理由"}\n'
    "- met：条件已被记录证明满足。\n"
    "- needs_user：需要用户提供信息、授权或做决定才能继续。\n"
    "- blocked：当前条件或授权下客观无法完成，需说明已尝试路径与解除条件。\n"
    "- continue：尚未满足，但可以继续自主推进。"
)


def fmt_tokens(value: int) -> str:
    """紧凑显示 token 数：14500 → 14.5k。"""
    count = max(0, int(value))
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}M"
    if count >= 10_000:
        return f"{count / 1_000:.0f}k"
    if count >= 1_000:
        return f"{count / 1_000:.1f}k"
    return str(count)


def status_label(goal: Goal) -> str:
    return STATUS_LABELS.get(goal.status, goal.status)


def format_status(goal: Goal) -> str:
    """多行状态摘要：目标、状态、用量/预算、最近判定或停止原因。"""
    turn_line = f"轮次 {goal.turns}/{goal.max_turns}"
    if goal.turns_total > goal.turns:
        turn_line += f"（累计 {goal.turns_total}）"
    lines = [
        f"目标：{goal.condition}",
        f"状态：{status_label(goal)} · 已用 token {fmt_tokens(goal.tokens_used)}"
        f" · {turn_line}",
    ]
    if goal.status == STATUS_PAUSED:
        if goal.pause_kind == PAUSE_NEEDS_USER:
            detail = f"需要你的输入：{goal.last_reason or '等待回复'}"
        elif goal.pause_kind == PAUSE_NO_PROGRESS:
            detail = f"连续无进展：{goal.last_reason or '本轮没有工具调用'}"
        elif goal.pause_kind == PAUSE_JUDGE_ERROR:
            detail = f"判定失败：{goal.last_reason}"
        elif goal.pause_kind == PAUSE_FAILURE:
            detail = f"本轮运行失败：{goal.stop_reason or goal.last_reason}"
        elif goal.pause_kind == PAUSE_PLAN:
            detail = "当前处于 plan 模式，离开后保持暂停，需要时选择「继续目标」"
        elif goal.pause_kind == PAUSE_RESTORE:
            detail = "切换会话、重启或续接后暂停，需要时选择「继续目标」"
        elif goal.pause_kind == PAUSE_SWITCH:
            detail = "已切换工作模式，需要时选择「继续目标」"
        elif goal.pause_kind == PAUSE_BLOCKED:
            detail = f"当前条件下无法完成：{goal.last_reason or goal.stop_reason or '需要用户处理后重新批准'}"
        elif goal.pause_kind == PAUSE_LIMIT:
            detail = "达到轮次上限；显式继续会恢复一轮额度"
        else:
            detail = "由用户暂停"
        lines.append(f"暂停原因：{detail}")
    elif goal.status == STATUS_COMPLETED:
        lines.append(f"达成理由：{goal.last_reason}")
    elif goal.status == STATUS_STOPPED:
        lines.append(f"停止原因：{goal.stop_reason}")
    elif goal.last_reason and goal.last_verdict == VERDICT_CONTINUE:
        lines.append(f"上次判定：{goal.last_reason}")
    return "\n".join(lines)


def parse_goal_argument(argument: str, settings) -> Tuple[str, Optional[int], Optional[int]]:
    """解析 `/goal [--budget N] [--turns N] <条件>`；返回 (条件, 预算, 轮次上限)。"""
    tokens = str(argument or "").split()
    budget = turns = None
    rest = []
    index = 0
    while index < len(tokens):
        token = tokens[index]
        if token in ("--budget", "--turns"):
            if index + 1 >= len(tokens):
                raise ValueError(f"{token} 缺少数值")
            raw = tokens[index + 1]
            try:
                value = int(raw)
            except ValueError:
                raise ValueError(f"{token} 需要正整数：{raw}")
            if value <= 0:
                raise ValueError(f"{token} 需要正整数：{raw}")
            if token == "--budget":
                if value > 1_000_000_000:
                    raise ValueError("--budget 不能超过 1000000000")
                budget = value
            else:
                if value > 10_000:
                    raise ValueError("--turns 不能超过 10000")
                turns = value
            index += 2
            continue
        rest.append(token)
        index += 1
    condition = " ".join(rest).strip()
    if not condition:
        raise ValueError("目标条件不能为空；用法：/goal [--budget N] [--turns N] <可判定的完成条件>")
    limit = int(settings.get("goal.condition_max_chars"))
    if len(condition) > limit:
        raise ValueError(f"目标条件最长 {limit} 字，当前 {len(condition)} 字")
    return condition, budget, turns


def build_clarification_prompt(condition: str) -> str:
    """`/goal <初始目标>` 进入澄清阶段的只读工作指令。"""
    return (
        "进入目标澄清阶段。当前阶段强制只读，不得修改文件或执行有副作用的命令。\n"
        f"初始目标：{condition}\n"
        "请先只读调研、必要时向用户追问，凑齐以下五项后输出一个结构化块：\n"
        "<goal_contract>\n"
        "<outcome>目标与完成条件</outcome>\n"
        "<deliverables>交付物与验收证据</deliverables>\n"
        "<constraints>约束与不变项</constraints>\n"
        "<boundaries>边界</boundaries>\n"
        "<stop_conditions>何时停下问用户</stop_conditions>\n"
        "</goal_contract>\n"
        "只有显式批准后才会开始无人值守执行。"
    )


def goal_kickoff_message(goal: Goal) -> str:
    """`/goal` 设定后发出的首轮工作指令。"""
    return (
        "目标已设定，请开始工作并持续向完成条件推进。\n"
        f"目标条件：{goal.condition}\n"
        f"轮次上限：{goal.max_turns}。\n\n"
        f"{goal_guidance()}"
    )


def build_continue_prompt(goal: Goal) -> str:
    """判定未达成且可继续时，下一轮自动续跑的指令。"""
    return (
        "自动续跑：目标尚未达成。\n"
        f"目标条件：{goal.condition}\n"
        f"上次判定：{goal.last_reason or '未达成'}\n"
        f"已用 {fmt_tokens(goal.tokens_used)} tokens，第 {goal.turns}/{goal.max_turns} 轮。\n\n"
        f"{goal_guidance()}"
    )


def _clip(value, limit: int) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    if len(text) > limit:
        return text[:limit] + f"…(已截断，共 {len(text)} 字符)"
    return text


def format_turn_transcript(summary: Dict, user_text: str = "") -> str:
    """把一轮的用户输入、助手回复与工具轨迹压成判定器可读的记录。"""
    parts = []
    if user_text and str(user_text).strip():
        parts.append(f"用户输入：\n{_clip(str(user_text).strip(), 2000)}")
    content = str(summary.get("content") or "").strip()
    parts.append(f"助手最终回复：\n{_clip(content, CONTENT_LIMIT) if content else '（无正文输出）'}")
    tool_log = summary.get("tool_log") or []
    if tool_log:
        lines = []
        for index, entry in enumerate(tool_log, 1):
            name = entry.get("tool") or "tool"
            args = _clip(entry.get("args"), 600)
            outcome = entry.get("error") or entry.get("result")
            outcome_text = _clip(outcome, TOOL_RESULT_LIMIT) if outcome else "（无返回）"
            lines.append(f"{index}. {name} {args}\n   结果：{outcome_text}")
        parts.append("工具调用记录：\n" + "\n".join(lines))
    else:
        parts.append("工具调用记录：（本轮没有调用工具）")
    return "\n\n".join(parts)


ACCEPTANCE_STATUSES = ("pending", "verified", "needs_reverify")


def update_acceptance(
    goal: Goal, index: int, status: str, evidence: str = "",
) -> Goal:
    """更新某条验收项状态与证据（只接受 pending/verified/needs_reverify）。"""
    if status not in ACCEPTANCE_STATUSES:
        raise ValueError(f"未知验收状态：{status}")
    items = [dict(item) for item in goal.acceptance]
    if index < 0 or index >= len(items):
        raise ValueError("验收项索引越界")
    items[index]["status"] = status
    if evidence is not None:
        items[index]["evidence"] = str(evidence)
    return replace(goal, acceptance=tuple(items))


def mark_acceptance_needs_reverify(goal: Goal, indices=None) -> Goal:
    """相关修改后把指定（或全部）验收项标记为需复验。"""
    items = [dict(item) for item in goal.acceptance]
    targets = range(len(items)) if indices is None else indices
    for index in targets:
        if 0 <= index < len(items):
            items[index]["status"] = "needs_reverify"
    return replace(goal, acceptance=tuple(items))


def _merge_evidence(previous: str, current: str, limit: int) -> str:
    """滚动证据窗口：保留最近不超过 limit 字符，截断时显式标注。"""
    combined = "\n\n".join(part for part in (str(previous or "").strip(), str(current or "").strip()) if part)
    limit = max(1, int(limit))
    if len(combined) <= limit:
        return combined
    marker = "（较早证据已截断）\n"
    keep = max(0, limit - len(marker))
    return marker + (combined[-keep:] if keep else "")


_MUTATING_TOOL_MARKERS = (
    "write", "edit", "delete", "move", "create", "patch", "rename",
    "run_command", "shell", "bash", "exec",
)


def _has_mutating_tools(summary: Dict) -> bool:
    for item in summary.get("tool_log") or []:
        name = str(item.get("tool") or item.get("name") or "").lower()
        if any(marker in name for marker in _MUTATING_TOOL_MARKERS):
            return True
    return False


def _mark_acceptance_reverify(goal: Goal) -> Goal:
    if not goal.acceptance:
        return goal
    changed = False
    items = []
    for item in goal.acceptance:
        if item.get("status") == "verified":
            items.append({**item, "status": "needs_reverify"})
            changed = True
        else:
            items.append(dict(item))
    return replace(goal, acceptance=tuple(items)) if changed else goal


def evaluator_messages(goal: Goal, transcript: str) -> list:
    """独立判定器的消息：系统约束 + 目标条件与执行证据记录。"""
    previous = f"上次判定：{goal.last_reason}\n" if goal.last_reason else ""
    acceptance = ""
    if goal.acceptance:
        lines = ["逐项验收状态："]
        for index, item in enumerate(goal.acceptance, 1):
            lines.append(
                f"{index}. [{item.get('status', 'pending')}] {item.get('text', '')}"
                + (f"（证据：{item.get('evidence')}）" if item.get("evidence") else "")
            )
        acceptance = "\n".join(lines) + "\n\n"
    user = (
        f"目标条件：{goal.condition}\n\n"
        f"{previous}"
        f"{acceptance}"
        f"本轮执行记录：\n{transcript}"
    )
    return [Message(role="system", content=JUDGE_SYSTEM), Message(role="user", content=user)]


def parse_verdict(text: str) -> Optional[Tuple[str, str]]:
    """解析判定器输出；只接受带 verdict/reason 的 JSON 对象。"""
    raw = str(text or "").strip()
    if not raw:
        return None
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw).strip()
    candidates = [raw]
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    if match and match.group(0) != raw:
        candidates.append(match.group(0))
    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        verdict = str(data.get("verdict") or "").strip().lower()
        reason = str(data.get("reason") or "").strip()
        if verdict in VERDICTS and reason:
            return verdict, reason[:400]
    return None


BLOCKER_JUDGE_SYSTEM = (
    "你是目标阻塞解除判定器。根据待决问题、用户回复与助手回复判断阻塞是否已经解除。"
    "仍在追问、讨论、犹豫或用户要求先别做都不算解除。只输出严格 JSON："
    '{"cleared":true|false,"reason":"不超过40字理由"}'
)


def _parse_clearance(text: str) -> Optional[Tuple[bool, str]]:
    raw = str(text or "").strip()
    if raw.startswith("```"):
        raw = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw).strip()
    candidates = [raw]
    match = re.search(r"\{.*\}", raw, re.DOTALL)
    if match and match.group(0) != raw:
        candidates.append(match.group(0))
    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(data, dict) and isinstance(data.get("cleared"), bool):
            return bool(data["cleared"]), str(data.get("reason") or "")[:200]
    return None


def judge_blocker_clearance(
    state, goal: Goal, user_text: str, summary: Dict,
) -> Optional[bool]:
    """判断用户回复是否真正解除 needs_user 阻塞；无法判定返回 None。"""
    settings = state.settings
    try:
        resolved = getattr(state, "resolved_judge_target", None)
        target = (resolved() if callable(resolved) else state.resolved_tiny_target()).primary
        channel, model = state.catalog.require(target.provider, target.model_id)
        client = build_model(channel, model, settings, timeout=float(settings.get("goal.judge_timeout")))
        assistant = _clip(str(summary.get("content") or "").strip(), CONTENT_LIMIT)
        messages = [
            Message(role="system", content=BLOCKER_JUDGE_SYSTEM),
            Message(role="user", content=(
                f"目标条件：{goal.condition}\n待决阻塞：{goal.last_reason or '等待用户回复'}\n"
                f"用户回复：{_clip(user_text, 2000)}\n助手回复：{assistant}"
            )),
        ]
        response = client.response(messages)
        parsed = _parse_clearance(getattr(response, "content", response))
        return parsed[0] if parsed is not None else None
    except Exception as exc:
        logger.warning("阻塞解除判定失败：%s", exc)
        return None


def judge_goal(state, goal: Goal, transcript: str) -> Tuple[Optional[str], str]:
    """调用独立便宜模型判定目标是否达成；失败重试一次，仍失败返回 (None, 原因)。"""
    settings = state.settings
    try:
        resolved = getattr(state, "resolved_judge_target", None)
        target = (resolved() if callable(resolved) else state.resolved_tiny_target()).primary
        channel, model = state.catalog.require(target.provider, target.model_id)
        timeout = float(settings.get("goal.judge_timeout"))
        client = build_model(channel, model, settings, timeout=timeout)
    except Exception as exc:
        logger.warning("目标判定器初始化失败：%s", exc)
        return None, f"判定器模型不可用：{exc}"
    messages = evaluator_messages(goal, transcript)
    last_error = ""
    retries = max(0, int(settings.get("goal.judge_retries")))
    for attempt in range(retries + 1):
        try:
            response = client.response(messages)
            parsed = parse_verdict(getattr(response, "content", response))
            if parsed is not None:
                return parsed
            last_error = "判定器输出不是约定的 JSON"
            logger.warning("目标判定输出无法解析（第 %d 次）：%r", attempt + 1, getattr(response, "content", response))
        except Exception as exc:
            last_error = f"判定器请求失败：{exc}"
            logger.warning("目标判定请求失败（第 %d 次）：%s", attempt + 1, exc)
    return None, last_error


def turn_tokens(summary: Dict) -> int:
    """本轮计入预算的 token：输入 + 输出 + 缓存读写合计。"""
    usage = summary.get("usage")
    if isinstance(usage, (tuple, list)) and usage:
        return int(sum(int(item or 0) for item in usage))
    return int(summary.get("tokens") or 0)


@dataclass(frozen=True)
class GoalOutcome:
    goal: Goal
    changed: bool = False
    notice: Optional[str] = None
    next_prompt: Optional[str] = None
    retry_delay: float = 0.0


_TRANSIENT_FAILURE_HINTS = (
    "timeout", "timed out", "time out", "connection", "connect", "reset",
    "temporarily unavailable", "overloaded", "service unavailable",
    "500", "502", "503", "504", "bad gateway", "gateway timeout",
)


def is_transient_failure(summary: Dict) -> bool:
    """仅在错误文本可可靠判断为瞬时网络/服务故障时允许自动重试。"""
    text = " ".join(str(summary.get(key) or "") for key in ("error_type", "error_id", "error_message", "message")).lower()
    return any(hint in text for hint in _TRANSIENT_FAILURE_HINTS)


def advance_goal(
    goal: Goal,
    summary: Dict,
    user_text: str = "",
    *,
    judge: Callable[[Goal, str], Tuple[Optional[str], str]],
    settings,
) -> GoalOutcome:
    """一轮结束后的纯状态推进：计数、护栏、判定与是否续跑；持久化由调用方负责。"""
    if goal.status != STATUS_ACTIVE:
        return GoalOutcome(goal)
    turns = goal.turns + 1
    turns_total = max(goal.turns_total, goal.turns) + 1
    tokens_used = goal.tokens_used + turn_tokens(summary)
    base = replace(
        goal, turns=turns, turns_total=turns_total,
        tokens_used=tokens_used, resume_run_id="",
    )

    def exhausted(current: Goal) -> Optional[GoalOutcome]:
        # token 仅作只读统计，不再作为停止条件。
        if current.turns >= current.max_turns:
            paused = replace(
                current, status=STATUS_PAUSED, pause_kind=PAUSE_LIMIT,
                stop_reason=f"达到轮次上限（{current.turns}/{current.max_turns}）",
            )
            return GoalOutcome(
                paused, True,
                f"目标已暂停：达到轮次上限（{current.turns}/{current.max_turns}）。显式继续将恢复一轮额度。",
            )
        return None

    if summary.get("cancelled") or summary.get("interrupted"):
        # 用户按 Esc 中断时 CLI 已先把目标落库为暂停，这里不会再看到 active；
        # 仍是 active 说明是运行中插话或外部取消，保留目标等下一轮继续，本轮不计轮次。
        spent = replace(goal, tokens_used=tokens_used)
        stopped = exhausted(spent)
        if stopped is not None:
            return stopped
        return GoalOutcome(spent, spent != goal, None, None)

    failure_text = ""
    if summary.get("error"):
        failure_text = str(summary.get("error_type") or summary.get("error_id") or "运行错误")
    elif not str(summary.get("content") or "").strip() and not summary.get("tool_log"):
        failure_text = "空响应"
    if failure_text:
        failures = goal.failures + 1
        retries = max(0, int(settings.get("goal.failure_retries")))
        failed = replace(base, failures=failures)
        transient = is_transient_failure(summary)
        # 只有尚未调用工具、没有副作用风险（或尚未产生副作用）的瞬时故障才自动重试；
        # 已调用过工具的失败不盲目重放，直接暂停保留进度等待用户决定。
        had_side_effects = bool(summary.get("tool_log"))
        if transient and not had_side_effects and failures <= retries:
            retrying = replace(failed, stop_reason=f"{failure_text}（自动重试 {failures}/{retries}）")
            limit = exhausted(retrying)
            if limit is not None:
                return limit
            base_delay = max(0.0, float(settings.get("goal.retry_backoff_seconds")))
            return GoalOutcome(
                retrying, True,
                f"本轮{failure_text}，{base_delay * failures:.1f} 秒后自动重试 {failures}/{retries}。",
                "上一轮遇到瞬时故障未完成，请重试并继续推进目标。",
                retry_delay=base_delay * failures,
            )
        if transient and had_side_effects and summary.get("run_id"):
            resumed = replace(
                failed, resume_run_id=str(summary["run_id"]),
                stop_reason=f"{failure_text}（Agno 原生续接）",
            )
            limit = exhausted(resumed)
            if limit is not None:
                return limit
            return GoalOutcome(
                resumed, True,
                f"本轮{failure_text}，使用 Agno 原生续接从当前运行继续，不重复已执行操作。",
                "继续上次未完成的运行，不要重复已经执行过的工具操作。",
            )
        if transient and had_side_effects:
            reason = f"{failure_text}（已执行工具，禁止盲目重放）"
        elif transient:
            reason = f"{failure_text}（已重试 {retries} 次）"
        else:
            reason = failure_text
        paused = replace(
            failed, status=STATUS_PAUSED, pause_kind=PAUSE_FAILURE,
            stop_reason=reason,
        )
        limit = exhausted(paused)
        if limit is not None:
            return limit
        return GoalOutcome(paused, True, f"目标已暂停：本轮{failure_text}。打开 /goal 选择「继续目标」可重试。")

    transcript = format_turn_transcript(summary, user_text)
    evidence_limit = int(settings.get("goal.judge_evidence_chars"))
    evidence = _merge_evidence(goal.evidence, transcript, evidence_limit)
    base = replace(base, evidence=evidence)
    if _has_mutating_tools(summary):
        base = _mark_acceptance_reverify(base)
    try:
        verdict, reason = judge(base, evidence)
    except Exception as exc:
        logger.exception("目标判定异常")
        verdict, reason = None, f"判定异常：{exc}"
    if verdict not in VERDICTS:
        paused = replace(
            base, status=STATUS_PAUSED, pause_kind=PAUSE_JUDGE_ERROR,
            last_verdict="", last_reason=str(reason or "判定失败"),
        )
        stopped = exhausted(paused)
        if stopped is not None:
            return stopped
        return GoalOutcome(
            paused, True,
            f"目标已暂停：判定器不可用（{paused.last_reason}）。打开 /goal 可重试或解除。",
        )
    if verdict == VERDICT_MET and any(
        item.get("status") == "needs_reverify" for item in base.acceptance
    ) and (not summary.get("tool_log") or _has_mutating_tools(summary)):
        # 后续变更导致验收项过期时，需要先取得新的验证证据，不能直接宣布完成。
        verdict = VERDICT_CONTINUE
        reason = reason + "（存在需复验的验收项，请先用只读/验证工具重新验证）"
    judged = replace(base, failures=0, last_verdict=verdict, last_reason=reason)
    if verdict == VERDICT_MET:
        if judged.acceptance:
            updated_items = []
            for item in judged.acceptance:
                if item.get("status") in ("pending", "needs_reverify"):
                    updated_items.append({
                        **item, "status": "verified",
                        "evidence": item.get("evidence") or reason,
                    })
                else:
                    updated_items.append(dict(item))
            judged = replace(judged, acceptance=tuple(updated_items))
        done = replace(judged, status=STATUS_COMPLETED, stop_reason="目标达成")
        notice = (
            "目标达成：" + reason
            + f"（已用 {fmt_tokens(done.tokens_used)} tokens，{done.turns}/{done.max_turns} 轮）\n"
            + format_goal_report(done)
        )
        return GoalOutcome(done, True, notice)
    if verdict == VERDICT_BLOCKED:
        paused = replace(
            judged, status=STATUS_PAUSED, pause_kind=PAUSE_BLOCKED,
            stop_reason=reason,
        )
        limit = exhausted(paused)
        if limit is not None:
            return limit
        return GoalOutcome(
            paused, True,
            f"目标已暂停：当前条件下无法完成（{reason}）。请处理阻塞后显式继续或重新批准契约。",
        )
    if verdict == VERDICT_NEEDS_USER:
        paused = replace(judged, status=STATUS_PAUSED, pause_kind=PAUSE_NEEDS_USER)
        limit = exhausted(paused)
        if limit is not None:
            return limit
        return GoalOutcome(
            paused, True,
            f"目标已暂停，需要你的输入：{reason}。直接回复即可继续，或打开 /goal 管理目标。",
        )

    tool_log = summary.get("tool_log") or []
    idle_turns = 0 if tool_log else goal.idle_turns + 1
    progressed = replace(judged, idle_turns=idle_turns)
    stopped = exhausted(progressed)
    if stopped is not None:
        return stopped
    no_progress_limit = int(settings.get("goal.no_progress_turns"))
    if idle_turns >= no_progress_limit:
        paused = replace(
            progressed, status=STATUS_PAUSED, pause_kind=PAUSE_NO_PROGRESS,
        )
        return GoalOutcome(
            paused, True,
            f"目标已暂停：连续 {idle_turns} 轮没有工具调用且未达成。打开 /goal 选择「继续目标」可继续。",
        )
    return GoalOutcome(progressed, True, None, build_continue_prompt(progressed))


def advance_session_goal(
    state, session_id: str, summary: Dict, user_text: str = "", *, was_active: bool = False,
) -> Optional[Dict]:
    """工作线程内调用：加载会话目标、推进并落库；返回给 UI 线程的结果字典。

    判定器调用期间用户仍可能按 Esc 暂停或切走会话：落库前重新读取当前目标，
    状态不再是本次的进行中目标时尊重最新状态，只把本轮已消耗的 tokens 并入。
    """
    goal = goal_store.load(session_id, DB_FILE)
    if goal is None:
        return None
    blocker_cleared = False
    if goal.status == STATUS_PAUSED and goal.pause_kind == PAUSE_NEEDS_USER and user_text:
        cleared = judge_blocker_clearance(state, goal, user_text, summary)
        if cleared is not True:
            notice = None if cleared is False else "无法判断阻塞是否解除，目标保持暂停"
            return {"goal": goal, "notice": notice, "next": None}
        goal = replace(goal, status=STATUS_ACTIVE, pause_kind="", stop_reason="")
        goal_store.save(session_id, goal, DB_FILE)
        blocker_cleared = True
    if goal.status != STATUS_ACTIVE:
        if was_active:
            tokens = turn_tokens(summary)
            if tokens:
                updated = replace(goal, tokens_used=goal.tokens_used + tokens)
                goal_store.save(session_id, updated, DB_FILE)
                goal = updated
        return {"goal": goal, "notice": None, "next": None}
    outcome = advance_goal(
        goal, summary, user_text,
        judge=lambda current, transcript: judge_goal(state, current, transcript),
        settings=state.settings,
    )
    if outcome.changed:
        latest = goal_store.load(session_id, DB_FILE)
        if latest is None:
            return None
        same_goal = latest.condition == goal.condition and latest.created_at == goal.created_at
        if latest.status != STATUS_ACTIVE or not same_goal:
            if same_goal and latest.status == STATUS_PAUSED:
                merged = replace(
                    latest, tokens_used=outcome.goal.tokens_used, turns=outcome.goal.turns,
                )
                if merged != latest:
                    goal_store.save(session_id, merged, DB_FILE)
                latest = merged
            return {"goal": latest, "notice": None, "next": None}
        goal_store.save(session_id, outcome.goal, DB_FILE)
    return {
        "goal": outcome.goal,
        "notice": outcome.notice or ("已按你的回复继续目标" if blocker_cleared else None),
        "next": outcome.next_prompt,
        "delay": outcome.retry_delay,
    }
