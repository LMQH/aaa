"""`<proposed_plan>` 协议解析：只在回合正常结束后对助手最终文本执行一次。

流式输出阶段不解析、不打断工具调用或审批；工具调用参数与工具返回不在解析
范围（调用方只传助手最终文本）。容错规则见 `parse_plan`。
"""

import re
from dataclasses import dataclass
from typing import List, Optional, Tuple

PLAN_OPEN = "<proposed_plan>"
PLAN_CLOSE = "</proposed_plan>"
_TOKEN_RE = re.compile(re.escape(PLAN_OPEN) + "|" + re.escape(PLAN_CLOSE))
DEFAULT_TITLE = "计划"


@dataclass(frozen=True)
class PlanProposal:
    """一个待确认的完整计划：标题取首个 `# ` 一级标题，缺省为「计划」。"""

    title: str
    content: str


@dataclass(frozen=True)
class PlanParseResult:
    """解析结果：`proposal` 为完整计划（可能为 None），`unclosed` 表示有未闭合开标签。"""

    proposal: Optional[PlanProposal]
    unclosed: bool = False


def _title_of(body: str) -> str:
    for line in body.splitlines():
        stripped = line.strip()
        if stripped.startswith("# ") and stripped[2:].strip():
            return stripped[2:].strip()
    return DEFAULT_TITLE


def parse_plan(text: str) -> PlanParseResult:
    """严格解析助手最终文本里的 `<proposed_plan>` 块（逐字、大小写敏感）。

    - 同一回合出现多个完整块且尾部无未闭合开标签：取最后一个非空块；
    - 存在未闭合 `<proposed_plan>`（无论前面是否已出现过完整块）：返回
      `unclosed=True` 且不提议，防止误确认已被后续草稿覆盖的旧计划；
    - 空块或仅空白：忽略，不算提议也不算未闭合；
    - 多余的孤立闭合标签视为普通文本。
    """
    depth = 0
    blocks: List[str] = []
    open_end: Optional[int] = None
    for match in _TOKEN_RE.finditer(text):
        if match.group(0) == PLAN_OPEN:
            if depth == 0:
                open_end = match.end()
            depth += 1
        elif depth > 0:
            depth -= 1
            if depth == 0 and open_end is not None:
                body = text[open_end:match.start()].strip()
                if body:
                    blocks.append(body)
                open_end = None
    if depth > 0 or open_end is not None:
        return PlanParseResult(proposal=None, unclosed=True)
    if not blocks:
        return PlanParseResult(proposal=None)
    body = blocks[-1]
    return PlanParseResult(proposal=PlanProposal(title=_title_of(body), content=body))


def plan_command_ids(modes) -> Tuple[str, ...]:
    """非 default 协作模式的顶层命令 id 列表（`/<id>`），保持注册表顺序。"""
    return tuple(m.id for m in modes if m.id != "default" and m.enabled)
