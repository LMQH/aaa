"""目标结束报告：达成时输出验收报告，停止时输出阶段报告。

报告只读取已持久化的目标状态与滚动证据，不执行额外工具，也不自动写入项目文件。
"""

from __future__ import annotations

from typing import List

from ..sessions.goals import STATUS_COMPLETED, STATUS_STOPPED, Goal

_REPORT_EVIDENCE_LIMIT = 1200


def format_elapsed(elapsed_ms: int) -> str:
    """按累计运行的整秒显示，小时位按需展开。"""
    minutes, seconds = divmod(elapsed_ms // 1000, 60)
    hours, minutes = divmod(minutes, 60)
    return (f"{hours}:" if hours else "") + f"{minutes:02d}:{seconds:02d}"


def _excerpt(text: str, limit: int = _REPORT_EVIDENCE_LIMIT) -> str:
    raw = str(text or "").strip()
    if len(raw) <= limit:
        return raw
    return "…（较早内容已截断）\n" + raw[-limit:]


def goal_report_lines(goal: Goal, *, phase: bool = False) -> List[str]:
    """渲染验收报告（达成）或阶段报告（停止）的纯文本行。"""
    title = "阶段报告" if phase or goal.status == STATUS_STOPPED else "验收报告"
    if goal.status == STATUS_COMPLETED:
        conclusion = "目标达成"
        reason = goal.last_reason or goal.stop_reason or "判定器未给出理由"
    elif goal.status == STATUS_STOPPED:
        conclusion = "已停止（未达成目标）"
        reason = goal.stop_reason or goal.last_reason or "用户停止"
    else:
        conclusion = "未结束"
        reason = goal.last_reason or "尚无判定"
    total_turns = max(goal.turns_total, goal.turns)
    lines = [
        f"{title}：{goal.condition}",
        f"结论：{conclusion}",
        f"验收理由：{reason}",
        f"累计运行轮次：{total_turns}（当前额度轮次 {goal.turns}/{goal.max_turns}）",
        f"累计 token：{goal.tokens_used}",
        f"累计运行耗时：{format_elapsed(goal.elapsed_ms)}",
    ]
    if goal.acceptance:
        status_text = {"pending": "待验证", "verified": "已验证", "needs_reverify": "需复验"}
        lines.append("逐项验收：")
        for index, item in enumerate(goal.acceptance, 1):
            status = status_text.get(str(item.get("status") or "pending"), "待验证")
            evidence = str(item.get("evidence") or "").strip()
            label = "过期证据" if item.get("status") == "needs_reverify" else "证据"
            suffix = f"（{label}：{evidence}）" if evidence else ""
            lines.append(f"{index}. {item.get('text', '')}：{status}{suffix}")
    evidence = _excerpt(goal.evidence)
    if evidence:
        lines.append("证据摘要：")
        lines.extend(evidence.splitlines())
    else:
        lines.append("证据摘要：（无）")
    if goal.status == STATUS_COMPLETED:
        lines.append("遗留事项：无（以最近一次判定及证据为准）")
    elif goal.status == STATUS_STOPPED:
        lines.append("未完成事项：目标未达成；请查看上方停止原因与证据决定是否重新设定目标")
    return lines


def format_goal_report(goal: Goal, *, phase: bool = False) -> str:
    return "\n".join(goal_report_lines(goal, phase=phase))
