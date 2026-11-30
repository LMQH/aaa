"""斜杠命令包：按命令族分文件；对外入口在此再导出。

分派在 `dispatch.py`，各族实现：
channel（/provide 渠道编辑）、session、memory、trust、insight、todos、
export、extensions（/plugin /skills /panel /mcp）、usage、settings（/config）。
"""

from .channel import API_LABELS, CHANNEL_ID_PATTERN, NEW_CHANNEL, configure
from .dispatch import handle_command
from .knowledge import knowledge_choices, show_knowledge_status
from .memory import memory_choices, show_memory_status
from .settings import _animation_items, set_setting
from .shared import _ask_menu, _format_value
from .todos import _todos_command

__all__ = [
    "API_LABELS",
    "CHANNEL_ID_PATTERN",
    "NEW_CHANNEL",
    "_animation_items",
    "_ask_menu",
    "_format_value",
    "_todos_command",
    "configure",
    "handle_command",
    "knowledge_choices",
    "memory_choices",
    "set_setting",
    "show_knowledge_status",
    "show_memory_status",
]
