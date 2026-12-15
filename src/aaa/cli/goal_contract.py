"""`goal` 工作模式的五项澄清契约解析与卡片渲染。

模型在澄清阶段产出 `<goal_contract>` 块，内部五个必需分节：
outcome（目标与完成条件）、deliverables（交付物与验收证据）、constraints（约束与不变项）、
boundaries（边界）、stop_conditions（何时停下问用户）。解析沿用计划解析的容错原则：
多块取最后一个完整块，缺节/未闭合不产卡片。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

_SECTIONS: Tuple[Tuple[str, str], ...] = (
    ("outcome", "目标与完成条件"),
    ("deliverables", "交付物与验收证据"),
    ("constraints", "约束与不变项"),
    ("boundaries", "边界"),
    ("stop_conditions", "何时停下问用户"),
)
_BLOCK_RE = re.compile(r"<goal_contract>(.*?)</goal_contract>", re.DOTALL | re.IGNORECASE)


@dataclass(frozen=True)
class GoalContract:
    outcome: str
    deliverables: str
    constraints: str
    boundaries: str
    stop_conditions: str

    def as_dict(self) -> dict:
        return {name: getattr(self, name) for name, _label in _SECTIONS}


def _section(block: str, name: str) -> Optional[str]:
    match = re.search(
        rf"<{name}>(.*?)</{name}>", block, re.DOTALL | re.IGNORECASE,
    )
    if match is None:
        return None
    value = match.group(1).strip()
    return value or None


def parse_goal_contract(text: str) -> Optional[GoalContract]:
    """解析最后一个完整 `<goal_contract>` 块；缺节或内容为空返回 None。"""
    raw = str(text or "")
    blocks = _BLOCK_RE.findall(raw)
    if not blocks:
        return None
    block = blocks[-1]
    values = {}
    for name, _label in _SECTIONS:
        value = _section(block, name)
        if value is None:
            return None
        values[name] = value
    return GoalContract(**values)


def acceptance_items(contract: GoalContract) -> Tuple[Dict[str, str], ...]:
    """把交付物与验收证据拆成逐项验收条目，初始均为待验证。"""
    raw_lines = [line.strip() for line in (contract.deliverables or "").splitlines()]
    items = [
        line.lstrip("-*• \t").strip() for line in raw_lines if line.strip()
    ]
    if not items and (contract.deliverables or "").strip():
        items = [contract.deliverables.strip()]
    return tuple({"text": item, "status": "pending", "evidence": ""} for item in items if item)


def contract_card_lines(contract: GoalContract) -> List[str]:
    """批准面板/卡片渲染用的文本行。"""
    lines: List[str] = ["目标契约"]
    for name, label in _SECTIONS:
        lines.append(f"{label}：{getattr(contract, name)}")
    return lines
