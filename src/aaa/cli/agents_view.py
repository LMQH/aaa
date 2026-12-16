"""`/agents` 全屏管理面板：Agent 实例与共享角色库两个页签。

与 `/config` 同构：独立全屏 Application、`←→` 切页、`↑↓` 选择、
`Enter` 进入操作、`Esc` 逐级返回；面板内直接完成新建、编辑、复制与删除。
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Callable, List, Optional, Set, Tuple

from prompt_toolkit.application import get_app
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import Layout, Window
from prompt_toolkit.layout.controls import FormattedTextControl

from .. import roles as role_lib
from ..config import instances
from ..roles import AgentRole, RoleError
from .commands import roles as role_ops
from .ui import FullScreenApplication, display_width, ellipsize, pad, style_for, wrap

TABS: Tuple[Tuple[str, str, str], ...] = (
    ("agents", "Agent 实例", "⊞"),
    ("roles", "角色库", "◈"),
)


@dataclass
class _View:
    tab: str = "agents"
    agent_id: Optional[str] = None
    role_id: Optional[str] = None
    mode: str = "list"
    back_mode: str = "list"
    menu_title: str = ""
    menu_kind: str = ""
    menu_items: List[Tuple[str, str, str]] = field(default_factory=list)
    menu_index: int = 0
    text_title: str = ""
    text_hint: str = ""
    text: str = ""
    text_cursor: int = 0
    text_error: str = ""
    text_action: Optional[Callable[[str], None]] = None
    choice_title: str = ""
    choice_items: List[Tuple[str, str, str]] = field(default_factory=list)
    choice_index: int = 0
    choice_action: Optional[Callable[[str], None]] = None
    multi_title: str = ""
    multi_options: List[Tuple[str, str]] = field(default_factory=list)
    multi_checked: Set[str] = field(default_factory=set)
    multi_index: int = 0
    multi_action: Optional[Callable[[Tuple[str, ...]], None]] = None
    confirm_title: str = ""
    confirm_desc: List[str] = field(default_factory=list)
    confirm_index: int = 1
    confirm_action: Optional[Callable[[bool], None]] = None
    message: str = ""
    role_draft: Optional[AgentRole] = None
    role_original: Optional[AgentRole] = None


def _fit(fragments: List[tuple], width: int) -> List[tuple]:
    out: List[tuple] = []
    used = 0
    for style, text in fragments:
        if used >= width:
            break
        remaining = width - used
        w = display_width(text)
        if w <= remaining:
            out.append((style, text))
            used += w
        else:
            cut = ellipsize(text, remaining)
            out.append((style, cut))
            used += display_width(cut)
            break
    if used < width:
        out.append(("", " " * (width - used)))
    return out


def _paged(rows: List[List[tuple]], selected: int, height: int, width: int) -> List[List[tuple]]:
    total = len(rows)
    if total == 0:
        out = [_fit([("class:picker.hint", "  暂无内容")], width)]
        out.extend([_fit([], width) for _ in range(max(0, height - 1))])
        return out[:height]
    overflow = total > height
    start = 0 if not overflow else max(0, min(total - height, selected - height // 2))
    thumb = max(1, round(height * height / max(1, total)))
    thumb_start = 0 if not overflow else round(start * (height - thumb) / max(1, total - height))
    out: List[List[tuple]] = []
    content_width = width - (1 if overflow else 0)
    for offset in range(height):
        index = start + offset
        if index >= total:
            out.append(_fit([], width))
            continue
        line = _fit(rows[index], content_width)
        if overflow:
            bar = "█" if thumb_start <= offset < thumb_start + thumb else "│"
            line.append(("class:completion-icon" if bar == "█" else "class:status.sep", bar))
        out.append(line)
    return out


def _input_fragments(text: str, cursor: int, width: int) -> List[tuple]:
    prompt = "  ❯ "
    room = max(4, width - display_width(prompt))
    pos = max(0, min(cursor, len(text)))
    shown = text + " " if pos == len(text) else text
    start = 0
    while start < pos and display_width(shown[start:pos + 1]) > room:
        start += 1
    before = shown[start:pos]
    under = shown[pos]
    after = shown[pos + 1:]
    used = display_width(before) + display_width(under)
    tail = ellipsize(after, max(0, room - used)) if display_width(after) > max(0, room - used) else after
    return _fit([
        ("class:picker.pointer", prompt),
        ("", before),
        ("reverse", under),
        ("", tail),
    ], width)


class _Panel:
    def __init__(self, state: Any) -> None:
        self.state = state
        self.view = _View()

    def agents(self) -> List[instances.InstanceInfo]:
        try:
            return instances.list_instances()
        except Exception:
            return []

    def roles(self) -> List[AgentRole]:
        try:
            return role_lib.list_roles()
        except Exception:
            return []

    def selected_agent(self) -> Optional[instances.InstanceInfo]:
        items = self.agents()
        if not items:
            self.view.agent_id = None
            return None
        if self.view.agent_id not in {item.id for item in items}:
            self.view.agent_id = items[0].id
        return next((item for item in items if item.id == self.view.agent_id), items[0])

    def selected_role(self) -> Optional[AgentRole]:
        items = self.roles()
        if not items:
            self.view.role_id = None
            return None
        if self.view.role_id not in {item.id for item in items}:
            self.view.role_id = items[0].id
        return next((item for item in items if item.id == self.view.role_id), items[0])

    def _enter_list(self, message: str = "") -> None:
        v = self.view
        v.mode = "list"
        v.message = message
        v.role_draft = None
        v.role_original = None
        v.text_error = ""
        v.back_mode = "list"

    def _text(
        self,
        title: str,
        default: str = "",
        action: Optional[Callable[[str], None]] = None,
        *,
        hint: str = "Enter 确认 · Esc 返回",
        back: str = "list",
        error: str = "",
    ) -> None:
        v = self.view
        v.mode = "text"
        v.text_title = title
        v.text_hint = hint
        v.text = str(default)
        v.text_cursor = len(v.text)
        v.text_error = error
        v.text_action = action
        v.back_mode = back
        v.message = ""

    def _choice(
        self,
        title: str,
        items: List[Tuple[str, str, str]],
        action: Optional[Callable[[str], None]],
        *,
        current: Optional[str] = None,
        back: str = "list",
    ) -> None:
        v = self.view
        v.mode = "choice"
        v.choice_title = title
        v.choice_items = list(items)
        v.choice_index = next((i for i, (value, *_rest) in enumerate(items) if value == current), 0)
        v.choice_action = action
        v.back_mode = back
        v.message = ""

    def _multi(
        self,
        title: str,
        options: List[Tuple[str, str]],
        checked: Set[str],
        action: Optional[Callable[[Tuple[str, ...]], None]],
        *,
        back: str = "role_fields",
    ) -> None:
        v = self.view
        v.mode = "multi"
        v.multi_title = title
        v.multi_options = list(options)
        v.multi_checked = set(checked)
        v.multi_index = 0
        v.multi_action = action
        v.back_mode = back
        v.message = ""

    def _confirm(
        self,
        title: str,
        desc: List[str],
        action: Optional[Callable[[bool], None]],
        *,
        back: str = "list",
    ) -> None:
        v = self.view
        v.mode = "confirm"
        v.confirm_title = title
        v.confirm_desc = list(desc)
        v.confirm_index = 1
        v.confirm_action = action
        v.back_mode = back
        v.message = ""

    def _menu(self, title: str, kind: str, items: List[Tuple[str, str, str]], *, selected: int = 0) -> None:
        v = self.view
        v.mode = "menu"
        v.menu_title = title
        v.menu_kind = kind
        v.menu_items = list(items)
        v.menu_index = max(0, min(selected, max(0, len(items) - 1)))
        v.back_mode = "list"
        v.message = ""

    def back(self) -> None:
        v = self.view
        target = v.back_mode
        if target == "role_fields" and v.role_draft is not None:
            self.open_role_fields()
        elif target == "agent_actions":
            info = self.selected_agent()
            if info is not None:
                self.open_agent_actions(info)
            else:
                self._enter_list()
        elif target == "role_actions":
            role = self.selected_role()
            if role is not None:
                self.open_role_actions(role)
            else:
                self._enter_list()
        else:
            self._enter_list()

    def move_selection(self, delta: int) -> None:
        v = self.view
        if v.mode == "list":
            if v.tab == "agents":
                items = self.agents()
                if not items:
                    return
                ids = [item.id for item in items]
                current = ids.index(v.agent_id) if v.agent_id in ids else 0
                v.agent_id = ids[(current + delta) % len(ids)]
            else:
                items = self.roles()
                if not items:
                    return
                ids = [item.id for item in items]
                current = ids.index(v.role_id) if v.role_id in ids else 0
                v.role_id = ids[(current + delta) % len(ids)]
            v.message = ""
        elif v.mode == "menu":
            if v.menu_items:
                v.menu_index = (v.menu_index + delta) % len(v.menu_items)
        elif v.mode == "choice":
            if v.choice_items:
                v.choice_index = (v.choice_index + delta) % len(v.choice_items)
        elif v.mode == "multi":
            if v.multi_options:
                v.multi_index = (v.multi_index + delta) % len(v.multi_options)
        elif v.mode == "confirm":
            v.confirm_index = (v.confirm_index + delta) % 2

    def switch_tab(self, delta: int) -> None:
        order = [tab_id for tab_id, _label, _icon in TABS]
        self.view.tab = order[(order.index(self.view.tab) + delta) % len(order)]
        self.view.message = ""
        self.view.mode = "list"

    def toggle_multi(self) -> None:
        v = self.view
        if v.mode != "multi" or not v.multi_options:
            return
        value = v.multi_options[v.multi_index][0]
        if value in v.multi_checked:
            v.multi_checked.remove(value)
        else:
            v.multi_checked.add(value)

    def submit_text(self) -> None:
        v = self.view
        if v.mode == "text" and v.text_action is not None:
            v.text_error = ""
            v.text_action(v.text)

    def submit_choice(self) -> None:
        v = self.view
        if v.mode == "choice" and v.choice_items and v.choice_action is not None:
            v.choice_action(v.choice_items[v.choice_index][0])

    def submit_multi(self) -> None:
        v = self.view
        if v.mode != "multi" or v.multi_action is None:
            return
        values = tuple(value for value, _label in v.multi_options if value in v.multi_checked)
        v.multi_action(values)

    def submit_confirm(self) -> None:
        v = self.view
        if v.mode == "confirm" and v.confirm_action is not None:
            v.confirm_action(v.confirm_index == 0)

    def activate_menu(self) -> None:
        v = self.view
        if v.mode != "menu" or not v.menu_items:
            return
        value = v.menu_items[v.menu_index][0]
        if v.menu_kind == "agent_actions":
            self._agent_action(value)
        elif v.menu_kind == "role_actions":
            self._role_action(value)
        elif v.menu_kind == "role_fields":
            self._role_field_action(value)

    def open_selected(self) -> None:
        v = self.view
        if v.mode != "list":
            return
        if v.tab == "agents":
            info = self.selected_agent()
            if info is not None:
                self.open_agent_actions(info)
        else:
            role = self.selected_role()
            if role is not None:
                self.open_role_actions(role)

    def edit_selected(self) -> None:
        v = self.view
        if v.mode != "list":
            return
        if v.tab == "agents":
            info = self.selected_agent()
            if info is not None:
                self._rename_agent_prompt(info)
        else:
            role = self.selected_role()
            if role is not None:
                self._open_role_edit(role)

    def delete_selected(self) -> None:
        v = self.view
        if v.mode != "list":
            return
        if v.tab == "agents":
            info = self.selected_agent()
            if info is not None:
                self._delete_agent(info)
        else:
            role = self.selected_role()
            if role is not None:
                self._delete_role(role)

    def start_new(self) -> None:
        if self.view.tab == "agents":
            self._new_agent_id_prompt()
        else:
            self._new_role_id_prompt()

    # ---- Agent actions ----

    def _running(self, info: instances.InstanceInfo) -> bool:
        if info.id == getattr(self.state, "instance_id", None):
            return True
        try:
            return instances.is_running(info.id)
        except Exception:
            return False

    def open_agent_actions(self, info: instances.InstanceInfo) -> None:
        self.view.agent_id = info.id
        self._menu(
            f"Agent {info.display_name}[{info.id}]",
            "agent_actions",
            [
                ("rename", "修改显示名", info.display_name),
                ("role", "切换身份角色", info.role),
                ("main", "设为 Main Agent", "已是 Main Agent" if info.is_main else "下次启动生效"),
                ("delete", "删除 Agent", "配置、钥匙、会话、记忆、知识库和用量记录一并删除"),
                ("back", "返回", ""),
            ],
        )

    def _agent_action(self, action: str) -> None:
        info = self.selected_agent()
        if action == "back" or info is None:
            self._enter_list()
            return
        if action == "rename":
            self._rename_agent_prompt(info)
        elif action == "role":
            self._switch_role_prompt(info)
        elif action == "main":
            self._set_main_agent(info)
        elif action == "delete":
            self._delete_agent(info)

    def _rename_agent_prompt(self, info: instances.InstanceInfo, default: Optional[str] = None, error: str = "") -> None:
        self.view.agent_id = info.id

        def done(raw: str) -> None:
            name = str(raw).strip()
            if not name:
                self._rename_agent_prompt(info, default=str(raw), error="显示名不能为空")
                return
            try:
                updated = instances.update_instance(info.id, display_name=name)
            except instances.InstanceError as exc:
                self._rename_agent_prompt(info, default=name, error=str(exc))
                return
            if info.id == getattr(self.state, "instance_id", None):
                self.state.instance_display = updated.display_name
            self.view.agent_id = updated.id
            self._enter_list(f"已更新显示名：{updated.display_name}（[{updated.id}]）")

        self._text(
            "新的显示名（可用中文）",
            default=info.display_name if default is None else default,
            action=done,
            back="agent_actions",
            error=error,
        )

    def _switch_role_prompt(self, info: instances.InstanceInfo) -> None:
        items = [(r.id, f"{r.id}  {r.name}", r.description) for r in self.roles()]
        if not items:
            self._enter_list("没有可用角色。")
            return

        def chosen(role_id: str) -> None:
            if role_id == info.role:
                self.open_agent_actions(info)
                return

            def confirmed(yes: bool) -> None:
                if not yes:
                    self.open_agent_actions(info)
                    return
                try:
                    instances.update_instance(info.id, role=role_id)
                except instances.InstanceError as exc:
                    self._enter_list(str(exc))
                    return
                self.view.agent_id = info.id
                self._enter_list(
                    f"{info.display_name} 的身份角色已改为 {role_id}（自新建会话起生效，当前会话保持不变）。"
                )

            self._confirm(
                f"将 {info.display_name} 的身份角色从 {info.role} 切换为 {role_id}？",
                ["自新建会话起生效，当前会话保持不变。"],
                confirmed,
                back="agent_actions",
            )

        self._choice(
            "选择身份角色",
            items,
            chosen,
            current=info.role,
            back="agent_actions",
        )

    def _set_main_agent(self, info: instances.InstanceInfo) -> None:
        if info.is_main:
            self._enter_list("它已经是 Main Agent。")
            return

        def confirmed(yes: bool) -> None:
            if not yes:
                self._enter_list()
                return
            try:
                updated = instances.set_default_agent(info.id)
            except instances.InstanceError as exc:
                self._enter_list(str(exc))
                return
            self.view.agent_id = updated.id
            self._enter_list(f"Main Agent 已切换为 {updated.display_name}[{updated.id}]（下次启动生效）。")

        self._confirm(
            f"将把 {info.display_name}[{info.id}] 设为 Main Agent？",
            ["仅影响下次启动，当前运行中的 Agent 不变。"],
            confirmed,
            back="agent_actions",
        )

    def _delete_agent(self, info: instances.InstanceInfo) -> None:
        if info.is_main:
            self._enter_list("当前 Main Agent 不能删除，请先把 Main Agent 切换到其他 Agent。")
            return
        if info.id == getattr(self.state, "instance_id", None):
            self._enter_list("当前正在使用的 Agent 不能删除，请先退出后从其他 Agent 操作。")
            return
        if self._running(info):
            self._enter_list("该 Agent 正在运行，请先退出后再操作。")
            return

        def confirmed(yes: bool) -> None:
            if not yes:
                self._enter_list()
                return
            try:
                instances.delete_instance(info.id)
            except instances.InstanceError as exc:
                self._enter_list(str(exc))
                return
            self.view.agent_id = None
            self._enter_list(f"已删除 Agent：{info.display_name}（[{info.id}]）")

        self._confirm(
            f"将删除 Agent {info.display_name}：",
            ["配置、钥匙、会话、记忆、知识库和用量记录会全部删除，不可恢复。"],
            confirmed,
            back="agent_actions",
        )

    def _new_agent_id_prompt(self, default: str = "", error: str = "") -> None:
        def done(raw: str) -> None:
            raw_id = str(raw).strip()
            if raw_id:
                try:
                    raw_id = instances.validate_custom_id(raw_id)
                except instances.InstanceError as exc:
                    self._new_agent_id_prompt(default=raw_id, error=str(exc))
                    return
            self._new_agent_name_prompt(raw_id or None)

        self._text(
            "Agent 标识（留空自动分配编号；英文小写字母/数字/_-）",
            default=default,
            action=done,
            hint="留空回车自动分配 · Enter 确认 · Esc 返回",
            error=error,
        )

    def _new_agent_name_prompt(self, raw_id: Optional[str], default: str = "", error: str = "") -> None:
        def done(raw: str) -> None:
            name = str(raw).strip()
            if not name:
                self._new_agent_name_prompt(raw_id, default=str(raw), error="显示名不能为空")
                return
            self._new_agent_role_prompt(raw_id, name)

        self._text("显示名（可用中文）", default=default, action=done, error=error)

    def _new_agent_role_prompt(self, raw_id: Optional[str], name: str) -> None:
        items = [(r.id, f"{r.id}  {r.name}", r.description) for r in self.roles()]
        if not items:
            self._enter_list("没有可用角色。")
            return

        def chosen(role_id: str) -> None:
            try:
                info = instances.create_instance(raw_id, name, role_id)
            except instances.InstanceError as exc:
                self._enter_list(str(exc))
                return
            self.view.agent_id = info.id
            self._enter_list(f"已创建 Agent {info.display_name}，标识 [{info.id}]。启动：aaa --agent {info.id}")

        self._choice("选择身份角色", items, chosen, current=role_lib.DEFAULT_ROLE_ID)

    # ---- Role actions ----

    def open_role_actions(self, role: AgentRole) -> None:
        self.view.role_id = role.id
        self._menu(
            f"角色 {role.id}（{role.name}）",
            "role_actions",
            [
                ("edit", "编辑角色", "显示名、描述、角色指令、模型绑定、工具与技能"),
                ("copy", "复制为新角色", "沿用当前全部定义，仅需输入新标识"),
                ("delete", "删除角色", "仍被 Agent 使用时不能删除"),
                ("back", "返回", ""),
            ],
        )

    def _role_action(self, action: str) -> None:
        role = self.selected_role()
        if action == "back" or role is None:
            self._enter_list()
            return
        if action == "edit":
            self._open_role_edit(role)
        elif action == "copy":
            self._copy_role_prompt(role)
        elif action == "delete":
            self._delete_role(role)

    def _open_role_edit(self, role: AgentRole) -> None:
        self.view.role_id = role.id
        self.view.role_original = role
        self.view.role_draft = role
        self.open_role_fields()

    def open_role_fields(self, selected: int = 0) -> None:
        v = self.view
        draft = v.role_draft
        if draft is None:
            self._enter_list()
            return
        changed = v.role_original is not None and draft != v.role_original
        items = [
            ("name", "显示名", draft.name),
            ("description", "一句话描述", draft.description or "—"),
            ("instructions", "角色指令", (draft.instructions.strip().splitlines() or ["—"])[0]),
            ("model", "模型绑定", draft.model),
            ("tools", "工具范围", draft.tools_display),
            ("skills", "自动加载技能", draft.skills_display),
            ("save", "保存并返回" + ("（有修改）" if changed else ""), ""),
            ("cancel", "放弃修改", ""),
        ]
        self._menu(f"编辑角色 {draft.id}", "role_fields", items, selected=selected)

    def _role_field_action(self, field: str) -> None:
        v = self.view
        draft = v.role_draft
        if draft is None:
            self._enter_list()
            return
        if field == "cancel":
            self._enter_list("已放弃修改。")
            return
        if field == "save":
            if v.role_original is not None and draft == v.role_original:
                self._enter_list()
                return
            self._confirm_save_role(draft)
            return
        if field == "name":
            def done(raw: str) -> None:
                v.role_draft = replace(draft, name=str(raw).strip() or draft.id)
                self.open_role_fields()
            self._text(
                "显示名（默认同标识）",
                default=draft.name,
                action=done,
                back="role_fields",
            )
        elif field == "description":
            def done(raw: str) -> None:
                v.role_draft = replace(draft, description=str(raw).strip())
                self.open_role_fields()
            self._text(
                "一句话描述（可留空）",
                default=draft.description,
                action=done,
                back="role_fields",
            )
        elif field == "instructions":
            def done(raw: str) -> None:
                v.role_draft = replace(draft, instructions=str(raw).strip())
                self.open_role_fields()
            self._text(
                "角色指令（会注入系统提示词，可留空）",
                default=draft.instructions,
                action=done,
                back="role_fields",
            )
        elif field == "model":
            self._pick_model_prompt(draft)
        elif field == "tools":
            options = role_ops.available_tools(self.state)
            if not options:
                self.open_role_fields()
                v.message = "当前没有可选择的工具。"
                return

            def done(values: Tuple[str, ...]) -> None:
                v.role_draft = replace(draft, tools=values if values else None)
                self.open_role_fields()

            self._multi(
                "可用工具范围（不勾选 = 跟随默认；只能收窄）",
                [(name, name) for name in options],
                set(draft.tools or ()),
                done,
            )
        elif field == "skills":
            options = role_ops.skill_names(self.state)
            if not options:
                self.open_role_fields()
                v.message = "当前没有可自动加载的技能。"
                return

            def done(values: Tuple[str, ...]) -> None:
                v.role_draft = replace(draft, skills=values)
                self.open_role_fields()

            self._multi(
                "自动加载技能（可空）",
                [(name, name) for name in options],
                set(draft.skills),
                done,
            )

    def _pick_model_prompt(self, draft: AgentRole) -> None:
        standard = ("auto", "DEFAULT", "FAST", "DEEP")
        current = draft.model if draft.model in standard else "__direct__"
        items = [
            ("auto", "跟随使用场景", "Agent 身份 chat / 子代理 subagent"),
            ("DEFAULT", "档位 DEFAULT", "chat 默认档位表"),
            ("FAST", "档位 FAST", "chat 快速档位表"),
            ("DEEP", "档位 DEEP", "chat 深度档位表"),
            ("__direct__", "指定具体模型…", ""),
        ]

        def chosen(value: str) -> None:
            v = self.view
            if value != "__direct__":
                v.role_draft = replace(draft, model=value)
                self.open_role_fields()
                return

            def direct_choice(ref: str) -> None:
                v.role_draft = replace(draft, model=ref)
                self.open_role_fields()

            try:
                refs = list(self.state.scope())
            except Exception:
                refs = []
            if refs:
                model_items = [(ref.display, ref.display, "") for ref in refs]
                self._choice(
                    "选择具体 chat 模型",
                    model_items,
                    direct_choice,
                    current=draft.model if draft.model in {ref.display for ref in refs} else None,
                    back="role_fields",
                )
                return

            def typed(raw: str) -> None:
                v.role_draft = replace(draft, model=str(raw).strip() or role_lib.MODEL_AUTO)
                self.open_role_fields()

            self._text(
                "具体模型引用（<渠道>/<模型>）",
                default=draft.model if draft.model not in standard else "",
                action=typed,
                back="role_fields",
            )

        self._choice("模型绑定", items, chosen, current=current, back="role_fields")

    def _save_role_warnings(self, role: AgentRole) -> List[str]:
        warnings: List[str] = []
        refs = role_ops.role_refs(role.id)
        if refs:
            warnings.append(
                f"角色 {role.id} 正被 Agent {'、'.join(refs)} 用作身份角色；修改后将在这些 Agent 下次启动或新建会话时生效。"
            )
        if role.id == role_lib.DEFAULT_ROLE_ID:
            warnings.append("所有仍挂 default 作为身份角色的 Agent 都会受影响。")
        return warnings

    def _confirm_save_role(self, role: AgentRole) -> None:
        lines = [
            f"标识：{role.id}  显示名：{role.name}",
            f"描述：{role.description or '—'}",
            f"模型绑定：{role.model}",
            f"工具范围：{role.tools_display}",
            f"自动加载技能：{role.skills_display}",
            *self._save_role_warnings(role),
        ]

        def confirmed(yes: bool) -> None:
            v = self.view
            if not yes:
                self.open_role_fields(selected=6)
                v.message = "已取消保存。"
                return
            try:
                saved = role_lib.save_role(role, creating=False)
            except RoleError as exc:
                self.open_role_fields(selected=6)
                v.message = str(exc)
                return
            v.role_id = saved.id
            self._enter_list(f"已保存角色：{saved.id}（{saved.name}）")

        self._confirm("保存这个角色？", lines, confirmed, back="role_fields")

    def _new_role_id_prompt(self, default: str = "", error: str = "") -> None:
        def done(raw: str) -> None:
            try:
                role_id = role_ops.validate_new_role_id(raw)
            except RoleError as exc:
                self._new_role_id_prompt(default=str(raw), error=str(exc))
                return
            self._new_role_name_prompt(role_id)

        self._text(
            "角色标识（小写字母/数字/_-，≤32）",
            default=default,
            action=done,
            error=error,
        )

    def _new_role_name_prompt(self, role_id: str, default: str = "", error: str = "") -> None:
        def done(raw: str) -> None:
            name = str(raw).strip() or role_id
            self._new_role_instructions_prompt(role_id, name)

        self._text(
            "显示名（留空沿用标识）",
            default=default,
            action=done,
            error=error,
            back="list",
        )

    def _new_role_instructions_prompt(self, role_id: str, name: str) -> None:
        def done(raw: str) -> None:
            role = AgentRole(id=role_id, name=name, instructions=str(raw).strip())
            try:
                saved = role_lib.save_role(role, creating=True)
            except RoleError as exc:
                self._enter_list(str(exc))
                return
            self.view.role_id = saved.id
            self._enter_list(f"已保存角色：{saved.id}（{saved.name}）")

        self._text(
            "角色指令（会注入系统提示词，可留空）",
            action=done,
            back="list",
        )

    def _copy_role_prompt(self, role: AgentRole, default: str = "", error: str = "") -> None:
        def done(raw: str) -> None:
            try:
                new_id = role_ops.validate_new_role_id(raw)
                saved = role_lib.copy_role(role, new_id)
            except RoleError as exc:
                self._copy_role_prompt(role, default=str(raw), error=str(exc))
                return
            self.view.role_id = saved.id
            self._enter_list(f"已复制角色：{saved.id}（{saved.name}）")

        self._text(
            f"新角色标识（复制自 {role.id}）",
            default=default,
            action=done,
            back="role_actions",
            error=error,
        )

    def _delete_role(self, role: AgentRole) -> None:
        if role.id == role_lib.DEFAULT_ROLE_ID:
            self._enter_list("内置角色 default 不可删除。")
            return
        refs = role_ops.role_refs(role.id)
        if refs:
            self._enter_list(f"角色 {role.id} 仍在使用（Agent：{'、'.join(refs)}），不能删除。请先切换身份角色。")
            return

        def confirmed(yes: bool) -> None:
            if not yes:
                self.open_role_actions(role)
                return
            try:
                role_lib.delete_role(role.id)
            except RoleError as exc:
                self._enter_list(str(exc))
                return
            self.view.role_id = None
            self._enter_list(f"已删除角色：{role.id}")

        self._confirm(
            f"删除角色 {role.id}？",
            ["此操作不可恢复。"],
            confirmed,
            back="role_actions",
        )

    # ---- Rendering data ----

    def info_lines(self, width: int) -> List[List[tuple]]:
        v = self.view
        if v.mode == "list":
            if v.tab == "agents":
                info = self.selected_agent()
                if info is None:
                    first = " 还没有 Agent。"
                    second = "按 n 新建。"
                else:
                    running = self._running(info)
                    first = (
                        f"Agent：{info.display_name}[{info.id}] · "
                        f"{'Main Agent' if info.is_main else 'Agent'} · 身份角色：{info.role} · "
                        f"{'运行中' if running else '未运行'}"
                    )
                    second = " 配置与启动入口；新建后可用 aaa --agent {0} 启动。".format(info.id)
                    if v.message:
                        second = f" {v.message}"
                return [_fit([("class:picker.description", first)], width), _fit([("class:picker.hint", second)], width)]
            role = self.selected_role()
            if role is None:
                return [
                    _fit([("class:picker.description", " 还没有角色。")], width),
                    _fit([("class:picker.hint", " 按 n 新建。")], width),
                ]
            first = f"角色：{role.id}（{role.name}）" + (" · 内置" if role.builtin else "") + f" · 模型：{role.model}"
            second = f" 描述：{role.description or '—'} · 工具：{role.tools_display} · 技能：{role.skills_display}"
            if v.message:
                second = f" {v.message}"
            return [_fit([("class:picker.description", first)], width), _fit([("class:picker.hint", second)], width)]
        if v.mode == "menu":
            if v.menu_kind == "role_fields" and v.role_draft is not None:
                draft = v.role_draft
                first = f"角色：{draft.id}（{draft.name}） · 模型：{draft.model}"
                second = f" 身份角色用于 Agent：{'、'.join(role_ops.role_refs(draft.id)) or '无'}"
                if v.message:
                    second = f" {v.message}"
                return [_fit([("class:picker.description", first)], width), _fit([("class:picker.hint", second)], width)]
            if v.menu_kind == "agent_actions":
                info = self.selected_agent()
                first = (
                    f"Agent：{info.display_name}[{info.id}] · 身份角色：{info.role}"
                    if info is not None else ""
                )
            elif v.menu_kind == "role_actions":
                role = self.selected_role()
                first = f"角色：{role.id}（{role.name}）" if role is not None else ""
            else:
                first = ""
            second = f" {v.message}" if v.message else ""
            return [_fit([("class:picker.description", first)], width), _fit([("class:picker.hint", second)], width)]
        if v.mode == "text":
            first = v.text_error and f"错误：{v.text_error}" or f" {v.text_hint}"
            style = "class:transcript.error" if v.text_error else "class:picker.hint"
            return [_fit([(style, first)], width), _fit([("class:picker.hint", f" {v.message}" if v.message else "")], width)]
        if v.mode == "confirm":
            return [_fit([("class:picker.description", " " + (v.message or "请确认此操作"))], width), _fit([], width)]
        if v.mode in ("choice", "multi"):
            hint = " 输入即筛选不适用；↑↓ 选择，Enter 确认" if v.mode == "choice" else " Space 勾选，Enter 确认；不勾选表示跟随默认"
            return [_fit([("class:picker.hint", hint)], width), _fit([("class:picker.hint", f" {v.message}" if v.message else "")], width)]
        return [_fit([], width), _fit([], width)]

    def footer_text(self) -> str:
        v = self.view
        if v.mode == "list":
            if v.tab == "agents":
                return "↑↓ 选择 · ←→ 切页 · Enter 管理 · n 新建 · e 改名 · d 删除 · Esc 关闭"
            return "↑↓ 选择 · ←→ 切页 · Enter 管理 · n 新建 · e 编辑 · d 删除 · Esc 关闭"
        if v.mode == "menu":
            if v.menu_kind == "role_fields":
                return "↑↓ 选择字段 · Enter 修改 · Esc 放弃修改"
            return "↑↓ 选择 · Enter 确认 · Esc 返回"
        if v.mode == "text":
            return "←→ 移动光标 · Enter 确认 · Esc 返回"
        if v.mode == "choice":
            return "↑↓ 选择 · Enter 确认 · Esc 返回"
        if v.mode == "multi":
            return "↑↓ 选择 · Space 勾选 · Enter 确认 · Esc 返回"
        return "↑↓ 选择 · Enter 确认 · Esc 取消"

    def render(self, columns: int, total_rows: int) -> List[List[tuple]]:
        width = max(44, columns)
        inner = width - 4
        body_height = max(3, total_rows - 9)
        v = self.view

        head = " Agent 管理 "
        out: List[List[tuple]] = [[
            ("class:status.sep", "╭─"),
            ("class:picker.title", head),
            ("class:status.sep", "─" * max(0, width - 3 - display_width(head)) + "╮"),
        ]]

        tabs_frags: List[tuple] = []
        for index, (tab_id, label, icon) in enumerate(TABS):
            active = tab_id == v.tab
            if index:
                tabs_frags.append(("", "   "))
            if active:
                tabs_frags.append(("class:picker.pointer", "◆ "))
                tabs_frags.append(("class:picker.title", f"{icon} {label}"))
            else:
                tabs_frags.append(("class:picker.hint", f"  {icon} {label}"))
        out.append([("class:status.sep", "│ "), *_fit(tabs_frags, inner), ("class:status.sep", " │")])
        out.append([("class:status.sep", "├" + "─" * (width - 2) + "┤")])

        body: List[List[tuple]]
        if v.mode == "list":
            if v.tab == "agents":
                items = self.agents()
                selected = self.selected_agent()
                rows: List[List[tuple]] = []
                for info in items:
                    running = self._running(info)
                    is_sel = selected is not None and info.id == selected.id
                    rows.append([
                        ("class:picker.pointer" if is_sel else "", "❯ " if is_sel else "  "),
                        ("class:transcript.success" if running else "class:picker.description", "● " if running else "○ "),
                        ("class:picker.title" if is_sel else "", info.display_name),
                        ("class:picker.description", f"[{info.id}]   "),
                        ("class:status.model" if info.is_main else "class:picker.description", f"{'Main Agent' if info.is_main else 'Agent':<10}"),
                        ("class:picker.description", "   身份角色："),
                        ("", info.role),
                        ("class:picker.description", "   "),
                        ("class:transcript.success" if running else "class:picker.description", "运行中" if running else "未运行"),
                    ])
                selected_index = next((i for i, item in enumerate(items) if selected is not None and item.id == selected.id), 0)
                body = _paged(rows, selected_index, body_height, inner)
            else:
                items = self.roles()
                selected = self.selected_role()
                rows = []
                for role in items:
                    refs = role_ops.role_refs(role.id)
                    is_sel = selected is not None and role.id == selected.id
                    ref_text = "、".join(refs) if refs else "未引用"
                    rows.append([
                        ("class:picker.pointer" if is_sel else "", "❯ " if is_sel else "  "),
                        ("class:picker.title" if is_sel else "", f"{role.id:<16}"),
                        ("class:picker.title" if is_sel else "", role.name),
                        ("class:picker.description", "  内置" if role.builtin else "      "),
                        ("class:picker.description", f"  {role.description or '—'}"),
                        ("class:picker.description", f"  · 身份角色：{ref_text}"),
                    ])
                selected_index = next((i for i, item in enumerate(items) if selected is not None and item.id == selected.id), 0)
                body = _paged(rows, selected_index, body_height, inner)
        elif v.mode == "menu":
            rows = [
                [
                    ("class:picker.pointer" if i == v.menu_index else "", "❯ " if i == v.menu_index else "  "),
                    ("class:picker.title" if i == v.menu_index else "", label),
                    ("class:picker.description", f"  {desc}" if desc else ""),
                ]
                for i, (_value, label, desc) in enumerate(v.menu_items)
            ]
            body = [
                _fit([("class:picker.title", f" {v.menu_title}")], inner),
                *_paged(rows, v.menu_index, max(1, body_height - 1), inner),
            ]
            body = body[:body_height]
        elif v.mode == "text":
            lines = [
                _fit([("class:picker.title", f" {v.text_title}")], inner),
                _fit([("class:picker.description", f" {v.text_hint}")], inner),
                _fit([], inner),
                _input_fragments(v.text, v.text_cursor, inner),
            ]
            if v.text_error:
                for chunk in wrap(f"错误：{v.text_error}", max(12, inner - 4))[:2]:
                    lines.append(_fit([("class:transcript.error", f"  {chunk}")], inner))
            while len(lines) < body_height:
                lines.append(_fit([], inner))
            body = lines[:body_height]
        elif v.mode == "choice":
            rows = [
                [
                    ("class:picker.pointer" if i == v.choice_index else "", "❯ " if i == v.choice_index else "  "),
                    ("class:picker.title" if i == v.choice_index else "", label),
                    ("class:picker.description", f"  {desc}" if desc else ""),
                ]
                for i, (_value, label, desc) in enumerate(v.choice_items)
            ]
            body = [
                _fit([("class:picker.title", f" {v.choice_title}")], inner),
                *_paged(rows, v.choice_index, max(1, body_height - 1), inner),
            ]
            body = body[:body_height]
        elif v.mode == "multi":
            rows = []
            for i, (value, label) in enumerate(v.multi_options):
                mark = "◆" if value in v.multi_checked else "◇"
                rows.append([
                    ("class:picker.pointer" if i == v.multi_index else "", "❯ " if i == v.multi_index else "  "),
                    ("class:picker.title" if i == v.multi_index else "", f"{mark} {label}"),
                ])
            body = [
                _fit([("class:picker.title", f" {v.multi_title}")], inner),
                *_paged(rows, v.multi_index, max(1, body_height - 1), inner),
            ]
            body = body[:body_height]
        else:  # confirm
            lines = [_fit([("class:picker.title", f" {v.confirm_title}")], inner)]
            for desc in v.confirm_desc:
                for chunk in wrap(desc, max(12, inner - 4))[:2]:
                    lines.append(_fit([("class:picker.description", f"  {chunk}")], inner))
            lines.append(_fit([], inner))
            for i, label in enumerate(("是", "否")):
                is_sel = i == v.confirm_index
                lines.append(_fit([
                    ("class:picker.pointer" if is_sel else "", "  ❯ " if is_sel else "    "),
                    ("class:picker.title" if is_sel else "", label),
                ], inner))
            while len(lines) < body_height:
                lines.append(_fit([], inner))
            body = lines[:body_height]

        for line in body:
            out.append([("class:status.sep", "│ "), *line, ("class:status.sep", " │")])

        out.append([("class:status.sep", "├" + "─" * (width - 2) + "┤")])
        for line in self.info_lines(inner):
            out.append([("class:status.sep", "│ "), *line, ("class:status.sep", " │")])
        out.append([("class:status.sep", "├" + "─" * (width - 2) + "┤")])
        out.append([
            ("class:status.sep", "│ "),
            ("class:picker.hint", pad(ellipsize(self.footer_text(), inner), inner)),
            ("class:status.sep", " │"),
        ])
        out.append([("class:status.sep", "╰" + "─" * (width - 2) + "╯")])
        return out


def run(state: Any, *, theme: Optional[str] = None) -> None:
    panel = _Panel(state)
    view = panel.view
    kb = KeyBindings()

    def refresh() -> None:
        get_app().invalidate()

    def insert(data: str) -> None:
        if view.mode != "text":
            return
        pos = max(0, min(view.text_cursor, len(view.text)))
        view.text = view.text[:pos] + data + view.text[pos:]
        view.text_cursor = pos + len(data)
        view.text_error = ""

    @kb.add("escape", eager=True)
    def _(event) -> None:
        if view.mode == "list":
            event.app.exit()
        else:
            panel.back()
        refresh()

    @kb.add("c-c", eager=True)
    def _(event) -> None:
        event.app.exit()

    @kb.add("left", eager=True)
    @kb.add("right", eager=True)
    def _(event) -> None:
        delta = -1 if event.key_sequence[-1].key == "left" else 1
        if view.mode == "text":
            view.text_cursor = max(0, min(len(view.text), view.text_cursor + delta))
            refresh()
            return
        if view.mode == "list":
            panel.switch_tab(delta)
            refresh()

    @kb.add("tab", eager=True)
    @kb.add("s-tab", eager=True)
    def _(event) -> None:
        if view.mode != "list":
            return
        delta = -1 if event.key_sequence[-1].key == "s-tab" else 1
        panel.switch_tab(delta)
        refresh()

    @kb.add("up", eager=True)
    @kb.add("down", eager=True)
    def _(event) -> None:
        delta = -1 if event.key_sequence[-1].key == "up" else 1
        panel.move_selection(delta)
        refresh()

    @kb.add("home", eager=True)
    @kb.add("c-a", eager=True)
    def _(event) -> None:
        if view.mode == "text":
            view.text_cursor = 0
            refresh()

    @kb.add("end", eager=True)
    @kb.add("c-e", eager=True)
    def _(event) -> None:
        if view.mode == "text":
            view.text_cursor = len(view.text)
            refresh()

    @kb.add("c-u", eager=True)
    def _(event) -> None:
        if view.mode == "text":
            view.text = ""
            view.text_cursor = 0
            view.text_error = ""
            refresh()

    @kb.add("enter", eager=True)
    def _(event) -> None:
        if view.mode == "text":
            panel.submit_text()
        elif view.mode == "choice":
            panel.submit_choice()
        elif view.mode == "multi":
            panel.submit_multi()
        elif view.mode == "confirm":
            panel.submit_confirm()
        elif view.mode == "menu":
            panel.activate_menu()
        elif view.mode == "list":
            panel.open_selected()
        refresh()

    @kb.add(" ", eager=True)
    def _(event) -> None:
        if view.mode == "text":
            insert(" ")
            refresh()
        elif view.mode == "multi":
            panel.toggle_multi()
            refresh()

    @kb.add("backspace", eager=True)
    def _(event) -> None:
        if view.mode != "text":
            return
        pos = max(0, min(view.text_cursor, len(view.text)))
        if pos > 0:
            view.text = view.text[:pos - 1] + view.text[pos:]
            view.text_cursor = pos - 1
            view.text_error = ""
            refresh()

    @kb.add("delete", eager=True)
    def _(event) -> None:
        if view.mode != "text":
            return
        pos = max(0, min(view.text_cursor, len(view.text)))
        if pos < len(view.text):
            view.text = view.text[:pos] + view.text[pos + 1:]
            view.text_error = ""
            refresh()

    @kb.add(Keys.BracketedPaste)
    def _(event) -> None:
        if view.mode == "text":
            pasted = (event.data or "").replace("\r", "").replace("\n", "")
            if pasted:
                insert(pasted)
                refresh()

    @kb.add(Keys.Any)
    def _(event) -> None:
        data = event.data
        if not data or not data.isprintable():
            return
        if view.mode == "text":
            insert(data)
            refresh()
            return
        if view.mode == "list" and len(data) == 1:
            key = data.lower()
            if key == "n":
                panel.start_new()
            elif key == "e":
                panel.edit_selected()
            elif key == "d":
                panel.delete_selected()
            refresh()

    def text() -> FormattedText:
        size = get_app().output.get_size()
        rows = panel.render(size.columns, size.rows)
        fragments: List[tuple] = []
        for index, row in enumerate(rows):
            fragments.extend(row)
            if index < len(rows) - 1:
                fragments.append(("", "\n"))
        return FormattedText(fragments)

    FullScreenApplication(
        layout=Layout(Window(FormattedTextControl(text), wrap_lines=False)),
        key_bindings=kb,
        style=style_for(theme or str(getattr(getattr(state, "settings", None), "get", lambda _k: None)("ui.theme") or "default")),
        mouse_support=False,
    ).run(in_thread=True)
