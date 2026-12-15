"""共享角色库：跨实例共用的身份定义（不是运行实例）。

每个角色一份 `<ROLES_DIR>/<标识>.json`，字段：标识、显示名、描述、职责说明书、
模型绑定、工具范围、自动加载技能、旧资产迁移保留的沙箱上限。内置角色 `default`
始终存在（文件缺失时取默认定义，可编辑、可复制、不可删除）。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, List, Optional, Tuple

from .config import paths

ROLE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
ROLE_TIERS = ("DEFAULT", "FAST", "DEEP")
DEFAULT_ROLE_ID = "default"
MODEL_AUTO = "auto"


class RoleError(ValueError):
    """角色管理错误，消息直接面向用户。"""


@dataclass(frozen=True)
class AgentRole:
    id: str
    name: str
    description: str = ""
    instructions: str = ""
    model: str = MODEL_AUTO  # auto / DEFAULT / FAST / DEEP / provider/model[:thinking]
    tools: Optional[Tuple[str, ...]] = None  # None 表示未声明（跟随使用场景默认）
    skills: Tuple[str, ...] = ()
    sandbox_mode: Optional[str] = None  # 旧资产迁移保留的能力上限
    builtin: bool = False

    @property
    def tools_display(self) -> str:
        if self.tools is None:
            return "跟随默认"
        return "、".join(self.tools) if self.tools else "无"

    @property
    def skills_display(self) -> str:
        return "、".join(self.skills) if self.skills else "无"


def default_role() -> AgentRole:
    return AgentRole(
        id=DEFAULT_ROLE_ID,
        name="default",
        description="默认身份",
        instructions="",
        model=MODEL_AUTO,
        tools=None,
        skills=(),
        builtin=True,
    )


def roles_dir() -> Path:
    return Path(paths.ROLES_DIR)


def validate_role_id(value: str, *, allow_builtin: bool = False) -> str:
    text = str(value or "").strip()
    if not text:
        raise RoleError("角色标识不能为空")
    if text.isdigit():
        raise RoleError("角色标识不能是纯数字")
    if not ROLE_ID_RE.fullmatch(text):
        raise RoleError("角色标识只能使用小写字母、数字、连字符和下划线，以字母或数字开头，长度不超过 32")
    if text == "main":
        raise RoleError("main 保留给主实例，不能作为角色标识")
    if text == DEFAULT_ROLE_ID and not allow_builtin:
        raise RoleError("default 是内置角色，不能新建同名角色")
    return text


def role_path(role_id: str) -> Path:
    return roles_dir() / f"{role_id}.json"


def _from_dict(role_id: str, data: dict, *, builtin: bool = False) -> AgentRole:
    raw_tools = data.get("tools")
    tools: Optional[Tuple[str, ...]]
    if raw_tools is None:
        tools = None
    elif isinstance(raw_tools, (list, tuple)):
        tools = tuple(str(v) for v in raw_tools if str(v).strip())
    else:
        tools = None
    raw_skills = data.get("skills") or []
    skills = tuple(str(v) for v in raw_skills if str(v).strip()) if isinstance(raw_skills, (list, tuple)) else ()
    model = str(data.get("model") or MODEL_AUTO).strip() or MODEL_AUTO
    if model.upper() in ROLE_TIERS:
        model = model.upper()
    sandbox_mode = data.get("sandbox_mode")
    return AgentRole(
        id=role_id,
        name=str(data.get("name") or role_id).strip() or role_id,
        description=str(data.get("description") or "").strip(),
        instructions=str(data.get("instructions") or "").strip(),
        model=model,
        tools=tools,
        skills=skills,
        sandbox_mode=str(sandbox_mode).strip() if isinstance(sandbox_mode, str) and sandbox_mode.strip() else None,
        builtin=builtin,
    )


def _to_dict(role: AgentRole) -> dict:
    return {
        "id": role.id,
        "name": role.name,
        "description": role.description,
        "instructions": role.instructions,
        "model": role.model,
        "tools": list(role.tools) if role.tools is not None else None,
        "skills": list(role.skills),
        **({"sandbox_mode": role.sandbox_mode} if role.sandbox_mode else {}),
    }


def get_role(role_id: str) -> Optional[AgentRole]:
    """读取单个角色；default 无文件时返回内置定义，不存在或损坏返回 None。"""
    text = str(role_id or "").strip()
    if not ROLE_ID_RE.fullmatch(text):
        return None
    path = role_path(text)
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return _from_dict(text, data, builtin=(text == DEFAULT_ROLE_ID))
        except (OSError, ValueError):
            return None
    if text == DEFAULT_ROLE_ID:
        return default_role()
    return None


def list_roles() -> List[AgentRole]:
    """列出共享角色库：内置 default 永远存在并排在最前，其余按标识排序。"""
    found: dict[str, AgentRole] = {DEFAULT_ROLE_ID: get_role(DEFAULT_ROLE_ID) or default_role()}
    directory = roles_dir()
    if directory.is_dir():
        for path in sorted(directory.glob("*.json")):
            role_id = path.stem
            if role_id in found or not ROLE_ID_RE.fullmatch(role_id) or role_id == "main" or role_id.isdigit():
                continue
            role = get_role(role_id)
            if role is not None:
                found[role_id] = role
    others = sorted((r for key, r in found.items() if key != DEFAULT_ROLE_ID), key=lambda r: r.id)
    return [found[DEFAULT_ROLE_ID], *others]


def save_role(role: AgentRole, *, creating: bool = False) -> AgentRole:
    role_id = role.id
    if creating:
        validate_role_id(role_id, allow_builtin=False)
    else:
        validate_role_id(role_id, allow_builtin=(role_id == DEFAULT_ROLE_ID))
    normalized = replace(
        role,
        id=role_id,
        name=str(role.name or role_id).strip() or role_id,
        description=str(role.description or "").strip(),
        instructions=str(role.instructions or "").strip(),
        model=str(role.model or MODEL_AUTO).strip() or MODEL_AUTO,
        skills=tuple(str(s) for s in role.skills if str(s).strip()),
        tools=None if role.tools is None else tuple(str(t) for t in role.tools if str(t).strip()),
    )
    if normalized.model.upper() in ROLE_TIERS:
        normalized = replace(normalized, model=normalized.model.upper())
    directory = roles_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = role_path(role_id)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(_to_dict(normalized), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temp.replace(path)
    return normalized


def delete_role(role_id: str) -> None:
    if role_id == DEFAULT_ROLE_ID:
        raise RoleError("内置角色 default 不可删除")
    path = role_path(role_id)
    if not path.is_file():
        raise RoleError(f"角色不存在：{role_id}")
    path.unlink()


def copy_role(source: AgentRole, new_id: str, new_name: Optional[str] = None) -> AgentRole:
    validate_role_id(new_id)
    if get_role(new_id) is not None or role_path(new_id).exists():
        raise RoleError(f"角色标识已存在：{new_id}")
    cloned = replace(
        source,
        id=new_id,
        name=(new_name or source.name or new_id).strip() or new_id,
        builtin=False,
    )
    return save_role(cloned, creating=True)


def role_fingerprint(role: AgentRole) -> str:
    """角色定义当前内容的指纹：职责、工具、技能、模型绑定与权限上限变化都会被识别。"""
    payload = {
        "instructions": role.instructions,
        "model": role.model,
        "tools": list(role.tools) if role.tools is not None else None,
        "skills": list(role.skills),
        "sandbox_mode": role.sandbox_mode,
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def role_from_bundle(bundle: Any) -> Optional[AgentRole]:
    """把已保存的委派 Agent 定义转换为角色；非 agent 定义返回 None。"""
    if not isinstance(bundle, dict):
        return None
    entry = bundle.get("entry")
    definitions = bundle.get("definitions")
    if not isinstance(entry, str) or not isinstance(definitions, dict):
        return None
    spec = definitions.get(entry)
    if not isinstance(spec, dict) or spec.get("kind") != "agent":
        return None
    if not ROLE_ID_RE.fullmatch(entry) or entry in ("main", "default") or entry.isdigit():
        return None
    raw_model = str(spec.get("model") or MODEL_AUTO).strip() or MODEL_AUTO
    if raw_model.lower() in ("fast", "default", "deep"):
        raw_model = raw_model.upper()
    raw_tools = spec.get("tools")
    tools = tuple(str(t) for t in raw_tools if str(t).strip()) if isinstance(raw_tools, (list, tuple)) else None
    raw_skills = spec.get("skills")
    skills = tuple(str(s) for s in raw_skills if str(s).strip()) if isinstance(raw_skills, (list, tuple)) else ()
    return AgentRole(
        id=entry,
        name=str(spec.get("description") or entry).strip() or entry,
        description=str(spec.get("description") or "").strip(),
        instructions=str(spec.get("instructions") or "").strip(),
        model=raw_model,
        tools=tools,
        skills=skills,
        sandbox_mode=str(spec.get("sandbox_mode") or "").strip() or None,
    )


_LEGACY_LEDGER = ".legacy_agent_assets.json"


def _load_legacy_ledger() -> set[str]:
    path = roles_dir() / _LEGACY_LEDGER
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    raw = data.get("processed") if isinstance(data, dict) else None
    if not isinstance(raw, list):
        return set()
    return {str(item) for item in raw if isinstance(item, str) and item}


def _save_legacy_ledger(processed: set[str]) -> None:
    directory = roles_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / _LEGACY_LEDGER
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(
        json.dumps({"processed": sorted(processed)}, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    temp.replace(path)


def mark_legacy_processed(path: Path) -> None:
    """记录旧 Agent 资产文件已处理，删除角色后不再被自动导入。"""
    key = str(Path(path).resolve())
    processed = _load_legacy_ledger()
    if key in processed:
        return
    processed.add(key)
    _save_legacy_ledger(processed)


def import_legacy_agent_assets(delegations_dir: Path) -> List[str]:
    """把既有已保存的单入口 Agent 委派定义一次性并入共享角色库（不覆盖同名角色）。"""
    directory = Path(delegations_dir)
    if not directory.is_dir():
        return []
    processed = _load_legacy_ledger()
    changed = False
    imported: List[str] = []
    for path in sorted(directory.glob("*.json")):
        key = str(path.resolve())
        if key in processed:
            continue
        processed.add(key)
        changed = True
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        role = role_from_bundle(data)
        if role is None or get_role(role.id) is not None or role_path(role.id).exists():
            continue
        try:
            save_role(role, creating=True)
        except RoleError:
            continue
        imported.append(role.id)
    if changed:
        _save_legacy_ledger(processed)
    return imported


def role_to_bundle(role: AgentRole) -> dict:
    """把角色转换为委派工具可用的 agent 定义包（子代理场景）。"""
    spec: dict[str, Any] = {
        "kind": "agent",
        "instructions": role.instructions or "",
        "description": role.description or role.name,
    }
    model = (role.model or MODEL_AUTO).strip()
    if model != MODEL_AUTO:
        if model.upper() in ROLE_TIERS:
            spec["model"] = model.upper().lower()
        else:
            spec["model"] = model
    if role.tools is not None:
        spec["tools"] = list(role.tools)
    if role.sandbox_mode:
        spec["sandbox_mode"] = role.sandbox_mode
    return {"entry": role.id, "definitions": {role.id: spec}}
