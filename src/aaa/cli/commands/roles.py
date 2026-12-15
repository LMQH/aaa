"""`/roles`：共享角色库面板（新建、编辑、复制、删除）。"""

from __future__ import annotations

from typing import List, Optional

from ... import roles as role_lib
from ...config import instances
from ...config import paths as paths_mod
from ...roles import AgentRole, RoleError
from .. import picker
from ..state import AppState
from ..ui import GLYPH
from .shared import _ask_value, _confirm, _menu

_NEW = "__new__"


def _role_refs(role_id: str) -> List[str]:
    return [info.id for info in instances.list_instances() if info.role == role_id]


def _theme(state: AppState) -> str:
    settings = getattr(state, "settings", None)
    return str(settings.get("ui.theme")) if settings is not None else "default"


def _ask(state: AppState, title: str, *, default: str = ""):
    return _ask_value(state, title, default=default)


def _pick_model_binding(state: AppState, current: str) -> Optional[str]:
    items = [
        picker.Item(role_lib.MODEL_AUTO, "跟随使用场景（Agent 身份 chat / 子代理 subagent）"),
        picker.Item("DEFAULT", "档位 DEFAULT", "chat 默认档位表"),
        picker.Item("FAST", "档位 FAST", "chat 快速档位表"),
        picker.Item("DEEP", "档位 DEEP", "chat 深度档位表"),
        picker.Item("__direct__", "指定具体模型…"),
    ]
    default = current if current in ("auto", "DEFAULT", "FAST", "DEEP") else "__direct__"
    picked = _menu(state, "模型绑定", items, default=default)
    if picked in (picker.BACK, picker.ABORT):
        return None
    if picked != "__direct__":
        return str(picked)
    try:
        refs = list(state.scope())
    except Exception:
        refs = []
    if refs:
        model_items = [picker.Item(ref.display, ref.display) for ref in refs]
        choice = _menu(state, "选择具体 chat 模型", model_items, default=current if current in [r.display for r in refs] else None)
        if choice in (picker.BACK, picker.ABORT):
            return None
        return str(choice)
    typed = _ask(state, "具体模型引用（<渠道>/<模型>）", default=current if current not in ("auto", "DEFAULT", "FAST", "DEEP") else "")
    if typed in (picker.BACK, picker.ABORT):
        return None
    return str(typed).strip() or role_lib.MODEL_AUTO


def _available_tools(state: AppState) -> List[str]:
    try:
        from ...runtime.roles import flatten_tools

        return sorted(flatten_tools(getattr(state.runnable, "tools", []) or []).keys())
    except Exception:
        return []


def _skill_names(state: AppState) -> List[str]:
    skills = getattr(state, "plugin_skills", None)
    if skills is None:
        return []
    try:
        return sorted(str(getattr(s, "name", "")) for s in skills.get_all_skills() if getattr(s, "name", ""))
    except Exception:
        return []


def _pick_tools(state: AppState, role: Optional[AgentRole]) -> Optional[Optional[tuple]]:
    available = _available_tools(state)
    if not available:
        return role.tools if role is not None else None
    current = tuple(role.tools) if role is not None and role.tools is not None else ()
    chosen = picker.choose_many(
        "可用工具范围（不勾选 = 跟随默认）",
        [picker.Item(name, name) for name in available],
        checked=current,
        subtitle="只能收窄，不能放宽；Esc 返回",
        theme=_theme(state),
    )
    if chosen in (picker.BACK, picker.ABORT):
        return None
    return tuple(chosen) if chosen else None


def _pick_skills(state: AppState, role: Optional[AgentRole]) -> Optional[tuple]:
    names = _skill_names(state)
    if not names:
        return role.skills if role is not None else ()
    current = tuple(role.skills) if role is not None else ()
    chosen = picker.choose_many(
        "自动加载技能（可空）",
        [picker.Item(name, name) for name in names],
        checked=current,
        subtitle="Esc 返回",
        theme=_theme(state),
    )
    if chosen in (picker.BACK, picker.ABORT):
        return None
    return tuple(chosen) if chosen else ()


def _role_form(state: AppState, existing: Optional[AgentRole] = None) -> Optional[AgentRole]:
    is_new = existing is None
    if is_new:
        while True:
            raw = _ask(state, "角色标识（小写字母/数字/_-，≤32）")
            if raw in (picker.BACK, picker.ABORT):
                return None
            try:
                role_id = role_lib.validate_role_id(str(raw), allow_builtin=False)
                if role_lib.get_role(role_id) is not None or role_lib.role_path(role_id).exists():
                    raise RoleError(f"角色标识已存在：{role_id}")
                break
            except RoleError as exc:
                print(f"{GLYPH['fail']} {exc}")
    else:
        role_id = existing.id

    name = _ask(state, "显示名", default=existing.name if existing else role_id)
    if name in (picker.BACK, picker.ABORT):
        return None
    description = _ask(state, "一句话描述", default=existing.description if existing else "")
    if description in (picker.BACK, picker.ABORT):
        return None
    instructions = _ask(state, "职责说明书", default=existing.instructions if existing else "")
    if instructions in (picker.BACK, picker.ABORT):
        return None
    model = _pick_model_binding(state, existing.model if existing else role_lib.MODEL_AUTO)
    if model is None:
        return None
    tools = _pick_tools(state, existing)
    if tools is None and existing is not None and existing.tools is not None:
        # 取消或 ESC 由 _pick_tools 用 None 表示；保留原值避免误清空。
        tools = existing.tools
    if tools is None and existing is None:
        # 空选择与取消在新建时都按跟随默认处理。
        tools = None
    skills = _pick_skills(state, existing)
    if skills is None:
        return None
    sandbox_mode = existing.sandbox_mode if existing else None
    role = AgentRole(
        id=role_id,
        name=str(name).strip() or role_id,
        description=str(description).strip(),
        instructions=str(instructions).strip(),
        model=str(model).strip() or role_lib.MODEL_AUTO,
        tools=tools,
        skills=tuple(skills),
        sandbox_mode=sandbox_mode,
        builtin=bool(existing.builtin) if existing else False,
    )
    print("将保存角色：")
    print(f"  标识：{role.id}  显示名：{role.name}")
    print(f"  描述：{role.description or '—'}")
    print(f"  模型绑定：{role.model}")
    print(f"  工具范围：{role.tools_display}")
    print(f"  自动加载技能：{role.skills_display}")
    if existing is not None:
        refs = _role_refs(role_id)
        if refs:
            print(f"{GLYPH['warn']} 角色 {role_id} 正被 Agent {'、'.join(refs)} 用作身份角色；修改后将在这些 Agent 下次启动或新建会话时生效。")
        if role_id == role_lib.DEFAULT_ROLE_ID:
            print(f"{GLYPH['warn']} 所有仍挂 default 作为身份角色的 Agent 都会受影响。")
    if not _confirm(state, "保存这个角色？"):
        print("已取消保存。")
        return None
    try:
        saved = role_lib.save_role(role, creating=is_new)
    except RoleError as exc:
        print(f"{GLYPH['fail']} {exc}")
        return None
    print(f"{GLYPH['ok']} 已保存角色：{saved.id}（{saved.name}）")
    return saved


def _delete_role(state: AppState, role_id: str) -> None:
    if role_id == role_lib.DEFAULT_ROLE_ID:
        print(f"{GLYPH['fail']} 内置角色 default 不可删除")
        return
    refs = _role_refs(role_id)
    if refs:
        print(f"{GLYPH['fail']} 角色 {role_id} 仍在使用（Agent：{'、'.join(refs)}），不能删除。请先切换身份角色。")
        return
    if not _confirm(state, f"删除角色 {role_id}？此操作不可恢复。"):
        return
    try:
        role_lib.delete_role(role_id)
    except RoleError as exc:
        print(f"{GLYPH['fail']} {exc}")
        return
    print(f"{GLYPH['ok']} 已删除角色：{role_id}")


def _role_detail(state: AppState, role: AgentRole) -> None:
    refs = _role_refs(role.id)
    print(f"角色：{role.id}（{role.name}）" + ("  [内置]" if role.builtin else ""))
    print(f"描述：{role.description or '—'}")
    print(f"模型绑定：{role.model}")
    print(f"工具范围：{role.tools_display}")
    print(f"自动加载技能：{role.skills_display}")
    print(f"身份角色用于 Agent：{'、'.join(refs) if refs else '无'}")
    if role.instructions:
        print(f"职责说明书：\n{role.instructions}")

    while True:
        items = [picker.Item("edit", "编辑角色"), picker.Item("copy", "复制为新角色")]
        if role.id != role_lib.DEFAULT_ROLE_ID:
            items.append(picker.Item("delete", "删除角色"))
        items.append(picker.Item("back", "返回"))
        picked = _menu(state, f"角色 {role.id}", items)
        if picked in (picker.BACK, picker.ABORT, "back"):
            return
        if picked == "edit":
            _role_form(state, existing=role)
            return
        if picked == "copy":
            new_id = _ask(state, "新角色标识")
            if new_id in (picker.BACK, picker.ABORT):
                continue
            try:
                new_role_id = role_lib.validate_role_id(str(new_id), allow_builtin=False)
                if role_lib.get_role(new_role_id) is not None or role_lib.role_path(new_role_id).exists():
                    raise RoleError(f"角色标识已存在：{new_role_id}")
                _role_form(state, existing=AgentRole(
                    id=new_role_id, name=role.name, description=role.description,
                    instructions=role.instructions, model=role.model, tools=role.tools,
                    skills=role.skills, sandbox_mode=role.sandbox_mode, builtin=False,
                ))
            except RoleError as exc:
                print(f"{GLYPH['fail']} {exc}")
            return
        if picked == "delete":
            _delete_role(state, role.id)
            return


def _roles_command(state: AppState, argument: str = "") -> None:
    try:
        role_lib.import_legacy_agent_assets(paths_mod.DELEGATIONS_DIR)
    except Exception:
        pass
    arg = (argument or "").strip()
    parts = arg.split(None, 1)
    sub = parts[0] if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""
    if sub == "list":
        for role in role_lib.list_roles():
            refs = _role_refs(role.id)
            extra = f" 身份角色：{'、'.join(refs)}" if refs else ""
            print(f"{role.id:<18} {role.name}  {role.description}{extra}")
        return
    if sub in ("new", "create"):
        _role_form(state)
        return
    if sub == "delete":
        if rest:
            _delete_role(state, rest)
        else:
            print("用法：/roles delete <角色标识>")
        return
    while True:
        items = [picker.Item(_NEW, "＋ 新建角色")]
        for role in role_lib.list_roles():
            refs = _role_refs(role.id)
            desc = role.description or ""
            if refs:
                desc = f"{desc}  · 身份角色：{'、'.join(refs)}".strip()
            else:
                desc = f"{desc}  · 未引用".strip()
            label = f"{role.id:<18} {role.name}" + ("  内置" if role.id == role_lib.DEFAULT_ROLE_ID else "")
            items.append(picker.Item(("role", role.id), label, desc))
        picked = _menu(
            state, "角色库（共享）", items,
            subtitle="↑↓ 选择 · Enter 管理 · n 新建 · e 编辑 · d 删除 · Esc 返回",
            shortcuts={
                "n": _NEW,
                "e": lambda value: ("__edit__", value),
                "d": lambda value: ("__delete__", value),
            },
        )
        if picked in (picker.BACK, picker.ABORT):
            return
        if picked == _NEW or picked is None:
            if picked == _NEW:
                _role_form(state)
            continue
        if isinstance(picked, tuple) and picked[0] == "__edit__":
            selected = picked[1]
            if isinstance(selected, tuple) and selected[0] == "role":
                role = role_lib.get_role(selected[1])
                if role is not None:
                    _role_form(state, existing=role)
            continue
        if isinstance(picked, tuple) and picked[0] == "__delete__":
            selected = picked[1]
            if isinstance(selected, tuple) and selected[0] == "role":
                _delete_role(state, selected[1])
            continue
        if isinstance(picked, tuple) and picked[0] == "role":
            role = role_lib.get_role(picked[1])
            if role is not None:
                _role_detail(state, role)
