"""共享角色库操作辅助：供 `/agents` 面板复用。"""

from __future__ import annotations

from typing import List

from ... import roles as role_lib
from ...config import instances
from ...roles import RoleError


def role_refs(role_id: str) -> List[str]:
    return [info.id for info in instances.list_instances() if info.role == role_id]


def validate_new_role_id(raw: str) -> str:
    role_id = role_lib.validate_role_id(str(raw), allow_builtin=False)
    if role_lib.get_role(role_id) is not None or role_lib.role_path(role_id).exists():
        raise RoleError(f"角色标识已存在：{role_id}")
    return role_id


def available_tools(state) -> List[str]:
    try:
        from ...runtime.roles import flatten_tools

        return sorted(flatten_tools(getattr(state.runnable, "tools", []) or []).keys())
    except Exception:
        return []


def skill_names(state) -> List[str]:
    skills = getattr(state, "plugin_skills", None)
    if skills is None:
        return []
    try:
        return sorted(str(getattr(s, "name", "")) for s in skills.get_all_skills() if getattr(s, "name", ""))
    except Exception:
        return []
