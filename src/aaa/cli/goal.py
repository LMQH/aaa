"""goal 模式的三个标签：`<goal_proposal>` 解析与有效性、`<goal_check>` 与 `<goal_close>` 识别。

与 `<proposed_plan>` 共用 `tagged_blocks` 的容错：只在回合正常结束后对助手最终文本
解析一次。`review_goal_turn` 是回合末的纯判定，副作用（解除目标、打印提示）由调用方执行。
"""

import re
from dataclasses import dataclass
from typing import Optional, Tuple

from .plan import tagged_blocks

PROPOSAL_TAG = "goal_proposal"
CHECK_TAG = "goal_check"
# `<goal_close>` 须独占一行才生效：正文里顺带提到（如解释流程）不算解除。
CLOSE_LINE = re.compile(r"(?m)^\s*<goal_close>(?:</goal_close>)?\s*$")
SECTION_TAGS = ("goal", "deliverables", "acceptance")
SECTION_LABELS = {"goal": "目标", "deliverables": "交付物", "acceptance": "验收"}


@dataclass(frozen=True)
class GoalProposal:
    """待批准或已批准的三行：目标是背景，交付物是批准对象，验收是完成判据。"""

    goal: str
    deliverables: str
    acceptance: str

    def sections(self) -> str:
        """注入系统提示词的三节原文。"""
        return (
            f"<goal>\n{self.goal}\n</goal>\n"
            f"<deliverables>\n{self.deliverables}\n</deliverables>\n"
            f"<acceptance>\n{self.acceptance}\n</acceptance>"
        )

    def as_message(self) -> str:
        """「清空上下文并执行」时新会话的首条消息：三行全文加一句开工指令。"""
        return (
            f"已批准的目标：\n\n**目标**\n{self.goal}\n\n**交付物**\n{self.deliverables}\n\n"
            f"**验收**\n{self.acceptance}\n\n请按上述已批准的目标开始执行。"
        )


@dataclass(frozen=True)
class GoalParseResult:
    """`proposal` 为有效目标；`unclosed` 表示有未闭合开标签；`missing` 是缺失或为空的节名。"""

    proposal: Optional[GoalProposal] = None
    unclosed: bool = False
    missing: Tuple[str, ...] = ()


@dataclass(frozen=True)
class GoalReview:
    """回合末判定：`proposal` 挂批准面板；`check` 是验收对照正文；`close` 解除目标；`notice` 打印一行提示。"""

    proposal: Optional[GoalProposal] = None
    check: Optional[str] = None
    close: bool = False
    notice: Optional[str] = None


def last_tag(text: str, tag: str) -> Tuple[Optional[str], bool]:
    """最后一个非空块正文；第二项为 True 表示有未闭合开标签，此时第一项为 None。"""
    blocks, unclosed = tagged_blocks(text, tag)
    if unclosed:
        return None, True
    return (blocks[-1] if blocks else None), False


def parse_goal_proposal(text: str) -> GoalParseResult:
    """解析 `<goal_proposal>`：三节各至少一条非空内容才有效，顺序不限，重复的节取最后一个。"""
    blocks, unclosed = tagged_blocks(text, PROPOSAL_TAG)
    if unclosed:
        return GoalParseResult(unclosed=True)
    if not blocks:
        return GoalParseResult()
    sections: dict = {}
    missing = []
    for name in SECTION_TAGS:
        found, bad = tagged_blocks(blocks[-1], name)
        if bad or not found:
            missing.append(name)
        else:
            sections[name] = found[-1]
    if missing:
        return GoalParseResult(missing=tuple(missing))
    return GoalParseResult(proposal=GoalProposal(**sections))


def review_goal_turn(content: str, *, in_goal_mode: bool, has_goal: bool) -> GoalReview:
    """处于 goal 模式或当前会话有已批准的目标时才识别三个标签，其余情况按普通文本。"""
    if not (in_goal_mode or has_goal):
        return GoalReview()
    result = parse_goal_proposal(content)
    if result.proposal is not None:
        return GoalReview(proposal=result.proposal)
    if result.unclosed:
        return GoalReview(notice="检测到未闭合的 <goal_proposal> 标签，本次不弹出批准面板。")
    if result.missing:
        names = "、".join(SECTION_LABELS[name] for name in result.missing)
        return GoalReview(notice=f"目标三行缺少{names}，未弹出批准面板；补齐后再提。")
    check, unclosed = last_tag(content, CHECK_TAG)
    if unclosed:
        return GoalReview(notice="检测到未闭合的 <goal_check> 标签，未渲染验收对照。")
    return GoalReview(check=check, close=has_goal and CLOSE_LINE.search(content) is not None)
