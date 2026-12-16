"""空闲回顾：提示词拼装与输出清洗。"""

from __future__ import annotations

import re
from typing import List, Optional

from agno.models.message import Message

MAX_RECAP_CHARS = 300

RECAP_SYSTEM = (
    "你负责在终端会话空闲时给出一句话进度回顾。"
    "根据对话上下文、当前目标与待办，用一句简洁自然的中文说明目前进展到哪一步；"
    "如果确有自然的下一步，再补一句可选的下一步建议。"
    "只输出纯文本、最多两句话，不要标题、列表、引号或客套话；没有可总结内容时输出空行。"
)


def recap_messages(history, *, goal: str = "", task: str = "") -> List[Message]:
    messages: List[Message] = [Message(role="system", content=RECAP_SYSTEM)]
    messages.extend(history or [])
    details = []
    if goal.strip():
        details.append(f"当前目标：{goal.strip()}")
    if task.strip():
        details.append(f"待办：{task.strip()}")
    details.append("请输出一行进度回顾，必要时包含一句下一步建议。")
    messages.append(Message(role="user", content="\n".join(details)))
    return messages


def clean_recap(text: str) -> Optional[str]:
    raw = str(text or "").strip()
    if not raw:
        return None
    lines = []
    for line in raw.splitlines():
        line = line.strip()
        if line.startswith("※ recap:"):
            line = line[len("※ recap:"):].strip()
        elif line.lower().startswith("recap:"):
            line = line[len("recap:"):].strip()
        if line:
            lines.append(line)
    if not lines:
        return None
    candidate = re.sub(r"\s+", " ", " ".join(lines)).strip().strip("\"'`")
    if not candidate:
        return None
    if len(candidate) > MAX_RECAP_CHARS:
        candidate = candidate[: MAX_RECAP_CHARS - 1].rstrip() + "…"
    return candidate
