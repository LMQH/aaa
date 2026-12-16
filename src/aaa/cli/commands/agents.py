"""`/agents`：进入 Agent 实例与共享角色库的统一管理面板。"""

from __future__ import annotations

from .. import agents_view
from ..state import AppState


def _agents_command(state: AppState, argument: str = "") -> None:
    agents_view.run(state)
