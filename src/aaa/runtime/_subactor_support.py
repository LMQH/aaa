"""委派与独立 Workflow 共用的子代理支撑：归属键与结果预算截断。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def owner_of(context: Any) -> tuple[str, str]:
    """提取 (user_id, session_id) 作为当前会话归属键。"""
    return (context.user_id or "", context.session_id)


def user_key(owner: tuple[str, str]) -> str:
    """把归属二元组编码成稳定的 SQLite user_id 字符串。"""
    return json.dumps(owner, ensure_ascii=False, separators=(",", ":"))


def budgeted_summary(content: str, budget: int, spill: Path) -> dict[str, str]:
    """结果超出字符预算时按行对齐保留头 75% 尾 25%，全文落盘，给出回读路径。"""
    if len(content) <= budget:
        return {"content": content}
    spill_path: Path | None = spill
    try:
        spill_path.parent.mkdir(parents=True, exist_ok=True)
        spill_path.write_text(content, encoding="utf-8")
    except OSError:
        spill_path = None
    if budget <= 0:
        head, tail = "", ""
    else:
        head_budget = int(budget * 0.75)
        tail_budget = max(0, budget - head_budget)
        head = content[:head_budget]
        tail = content[-tail_budget:] if tail_budget > 0 else ""
        cut = head.rfind("\n")
        if cut > head_budget * 0.5:
            head = head[:cut + 1]
        line_break = tail.find("\n")
        if 0 <= line_break < len(tail) * 0.5:
            tail = tail[line_break + 1:]
        if head and tail and not head.endswith("\n"):
            head = head[:budget - len(tail) - 1] + "\n"
    footer = f"\n[结果超出 {budget} 字符预算，已截断"
    footer += f"；全文见 {spill_path}，可用 read_file 回读]" if spill_path is not None else "]"
    result: dict[str, str] = {"content": head + tail + footer}
    if spill_path is not None:
        result["summary_spill"] = str(spill_path)
    return result
