"""`/agents`：Agent 实例面板（查看、新建、改显示名/主身份、删除）。"""

from __future__ import annotations

from typing import Optional

from ... import roles as role_lib
from ...config import instances
from .. import picker
from ..state import AppState
from ..ui import GLYPH
from .shared import _ask_value, _confirm, _menu

_NEW = "__new__"


def _theme(state: AppState) -> str:
    settings = getattr(state, "settings", None)
    return str(settings.get("ui.theme")) if settings is not None else "default"


def _ask(state: AppState, title: str, *, default: str = ""):
    return _ask_value(state, title, default=default)


def _running(state: AppState, info: instances.InstanceInfo) -> bool:
    if info.id == getattr(state, "instance_id", None):
        return True
    return instances.is_running(info.id)


def _format_line(state: AppState, info: instances.InstanceInfo) -> str:
    running = _running(state, info)
    dot = "●" if running else "○"
    label = "主实例BOT" if info.is_main else "分实例BOT"
    status = "运行中" if running else "未运行"
    return f"{dot} {info.display_name}[{info.id}]   {label}   主身份：{info.role}   {status}"


def _line_segments(state: AppState, info: instances.InstanceInfo) -> tuple:
    running = _running(state, info)
    dot = "● " if running else "○ "
    status_style = "class:transcript.success" if running else "class:picker.description"
    type_style = "class:status.model" if info.is_main else "class:picker.description"
    return (
        (status_style, dot),
        ("", f"{info.display_name}"),
        ("class:picker.description", f"[{info.id}]   "),
        (type_style, "主实例BOT" if info.is_main else "分实例BOT"),
        ("class:picker.description", f"   主身份：{info.role}   "),
        (status_style, "运行中" if running else "未运行"),
    )


def _pick_role(state: AppState, default: str = role_lib.DEFAULT_ROLE_ID) -> Optional[str]:
    roles = role_lib.list_roles()
    if not roles:
        return None
    items = [picker.Item(role.id, f"{role.id}  {role.name}", role.description) for role in roles]
    ids = [role.id for role in roles]
    picked = _menu(state, "选择主身份角色", items, default=default if default in ids else None)
    if picked in (picker.BACK, picker.ABORT):
        return None
    return str(picked)


def _new_instance(state: AppState) -> None:
    identifier = _ask(state, "实例标识（留空自动分配编号；自定义用小写字母/数字/_-）")
    if identifier in (picker.BACK, picker.ABORT):
        return
    raw_id = str(identifier).strip()
    if raw_id:
        try:
            raw_id = instances.validate_custom_id(raw_id)
        except instances.InstanceError as exc:
            print(f"{GLYPH['fail']} {exc}")
            return
    display = _ask(state, "显示名")
    if display in (picker.BACK, picker.ABORT):
        return
    if not str(display).strip():
        print(f"{GLYPH['fail']} 显示名不能为空")
        return
    role = _pick_role(state, role_lib.DEFAULT_ROLE_ID)
    if role is None:
        return
    try:
        info = instances.create_instance(raw_id or None, str(display).strip(), role)
    except instances.InstanceError as exc:
        print(f"{GLYPH['fail']} {exc}")
        return
    print(f"{GLYPH['ok']} 已创建实例 {info.display_name}，标识 [{info.id}]。启动：aaa --agent {info.id}")
    print(f"{GLYPH['dot']} 进入该实例后，用 /config、/model、/memory、/permissions 等调整它的配置。")


def _edit_display(state: AppState, info: instances.InstanceInfo) -> None:
    raw = _ask(state, "新的显示名", default=info.display_name)
    if raw in (picker.BACK, picker.ABORT):
        return
    try:
        updated = instances.update_instance(info.id, display_name=str(raw))
    except instances.InstanceError as exc:
        print(f"{GLYPH['fail']} {exc}")
        return
    if info.id == getattr(state, "instance_id", None):
        state.instance_display = updated.display_name
    print(f"{GLYPH['ok']} 已更新显示名：{updated.display_name}（[{updated.id}]）")


def _switch_role(state: AppState, info: instances.InstanceInfo) -> None:
    new_role = _pick_role(state, info.role)
    if new_role is None or new_role == info.role:
        return
    message = f"{info.display_name} 的主身份将从 {info.role} 切换为 {new_role}。自新建会话起生效，当前会话保持不变。"
    if not _confirm(state, message):
        return
    try:
        instances.update_instance(info.id, role=new_role)
    except instances.InstanceError as exc:
        print(f"{GLYPH['fail']} {exc}")
        return
    print(f"{GLYPH['ok']} {info.display_name} 的主身份已改为 {new_role}（自新建会话起生效，当前会话保持不变）。")


def _delete_instance(state: AppState, info: instances.InstanceInfo) -> None:
    if info.is_main:
        print(f"{GLYPH['fail']} main 是主实例，不能删除。")
        return
    if info.id == getattr(state, "instance_id", None):
        print(f"{GLYPH['fail']} 当前正在使用的实例不能删除，请先退出后从其他实例操作。")
        return
    if _running(state, info):
        print(f"{GLYPH['fail']} 该实例正在运行，请先退出后再操作。")
        return
    typed = _ask(
        state,
        f"将删除实例 {info.display_name}：配置、钥匙、会话、记忆、知识库和用量记录会全部删除，不可恢复。输入 {info.display_name} 确认：",
    )
    if typed in (picker.BACK, picker.ABORT):
        return
    if str(typed).strip() != info.display_name:
        print(f"{GLYPH['fail']} 确认文字不匹配，已取消删除。")
        return
    try:
        instances.delete_instance(info.id)
    except instances.InstanceError as exc:
        print(f"{GLYPH['fail']} {exc}")
        return
    print(f"{GLYPH['ok']} 已删除实例：{info.display_name}（[{info.id}]）")


def _instance_detail(state: AppState, info: instances.InstanceInfo) -> None:
    current = info.id == getattr(state, "instance_id", None)
    running = _running(state, info)
    print(f"实例：{info.display_name}[{info.id}]" + ("  主实例" if info.is_main else "  分实例"))
    print(f"主身份：{info.role}")
    print(f"状态：{'运行中' if running else '未运行'}" + ("（当前实例）" if current else ""))
    if not current and running:
        print(f"{GLYPH['warn']} 该实例正在运行，请先退出后再操作。")
        return
    while True:
        items = [picker.Item("rename", "修改显示名"), picker.Item("role", "切换主身份角色")]
        if not info.is_main and not current:
            items.append(picker.Item("delete", "删除实例"))
        items.append(picker.Item("back", "返回"))
        picked = _menu(state, f"实例 {info.display_name}[{info.id}]", items)
        if picked in (picker.BACK, picker.ABORT, "back"):
            return
        if picked == "rename":
            _edit_display(state, info)
            return
        if picked == "role":
            _switch_role(state, info)
            return
        if picked == "delete":
            _delete_instance(state, info)
            return


def _agents_command(state: AppState, argument: str = "") -> None:
    arg = (argument or "").strip()
    parts = arg.split(None, 1)
    sub = parts[0] if parts else ""
    if sub == "list":
        for info in instances.list_instances():
            print(_format_line(state, info))
        return
    if sub == "new":
        _new_instance(state)
        return
    while True:
        items = [picker.Item(_NEW, "＋ 新建实例")]
        for info in instances.list_instances():
            items.append(picker.Item(
                ("instance", info.id),
                _format_line(state, info),
                segments=_line_segments(state, info),
            ))
        picked = _menu(
            state, "Agent 实例", items,
            subtitle="↑↓ 选择 · Enter 管理 · n 新建 · e 编辑 · d 删除 · Esc 返回",
            shortcuts={
                "n": _NEW,
                "e": lambda value: ("__edit__", value),
                "d": lambda value: ("__delete__", value),
            },
        )
        if picked in (picker.BACK, picker.ABORT):
            return
        if picked == _NEW or picked is None or (isinstance(picked, tuple) and picked[0] == "__edit__" and picked[1] in (None, _NEW)):
            if picked == _NEW:
                _new_instance(state)
            continue
        if isinstance(picked, tuple) and picked[0] == "__edit__":
            selected = picked[1]
            if not (isinstance(selected, tuple) and selected[0] == "instance"):
                continue
            try:
                info = instances.get_instance(selected[1])
            except instances.InstanceError as exc:
                print(f"{GLYPH['fail']} {exc}")
                continue
            if info.id != getattr(state, "instance_id", None) and _running(state, info):
                print(f"{GLYPH['fail']} 该实例正在运行，请先退出后再操作。")
                continue
            _edit_display(state, info)
            continue
        if isinstance(picked, tuple) and picked[0] == "__delete__":
            selected = picked[1]
            if not (isinstance(selected, tuple) and selected[0] == "instance"):
                continue
            try:
                info = instances.get_instance(selected[1])
            except instances.InstanceError as exc:
                print(f"{GLYPH['fail']} {exc}")
                continue
            _delete_instance(state, info)
            continue
        if isinstance(picked, tuple) and picked[0] == "instance":
            try:
                info = instances.get_instance(picked[1])
            except instances.InstanceError as exc:
                print(f"{GLYPH['fail']} {exc}")
                continue
            _instance_detail(state, info)
