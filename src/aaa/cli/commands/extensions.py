"""`/plugin`、`/skills` 与 `/mcp`：MCP 插件、技能包、工作模式与技能清单。"""

from pathlib import Path

from ... import plugins as plugin_mod
from ... import trust as trust_mod
from ...config.paths import SKILLS_DIRS, USER_SKILLS_DEFAULT
from ...plugins import SkillPack, toggle_extension
from .. import picker
from ..render import sanitize
from ..state import AppState
from ..ui import GLYPH, emit
from .shared import _ask_value, _confirm, _menu


def _set_pack_enabled(pack: SkillPack) -> None:
    """增删包目录的 `.disabled` 标记；失败时说明原因。"""
    try:
        enabled = toggle_extension(pack.path)
    except OSError as exc:
        print(f"技能包 {pack.name} 未改动：{sanitize(str(exc))}")
        return
    print(f"{GLYPH['ok']} 技能包 {pack.name} 已{'启用' if enabled else '停用'}（重启生效，输入 /restart 即可原地重启并保留当前对话）")


def _file_modes(state: AppState) -> list:
    """全部工作模式声明文件（含已停用，与加载态无关）：`/plugin` 管理入口。"""
    modes = []
    settings = getattr(state, "settings", None)
    project = (
        plugin_mod.project_dirs()
        if settings is not None and bool(settings.get("project.enabled"))
        else None
    )
    trusted = frozenset(trust_mod.trusted_kinds(project)) if project else frozenset()
    for path, source in plugin_mod.iter_mode_files(project, trusted=trusted):
        marker = path.parent / (path.name + ".disabled")
        modes.append((path, source, not marker.exists()))
    return modes


def _set_mode_enabled(path: Path) -> None:
    """增删模式文件的 `.disabled` 伴生标记；失败时说明原因。"""
    try:
        enabled = plugin_mod.toggle_mode(path)
    except OSError as exc:
        print(f"工作模式 {path.stem} 未改动：{sanitize(str(exc))}")
        return
    print(f"{GLYPH['ok']} 工作模式 {path.stem} 已{'启用' if enabled else '停用'}（重启生效，输入 /restart 即可原地重启并保留当前对话）")


def _plugin_command(state: AppState, argument: str) -> None:
    """查看或启停 MCP 插件、技能包与工作模式文件；重启生效。

    带参数时先匹配 MCP 插件（保持既有用法），再匹配技能包与工作模式。
    """
    exts = state.plugin_extensions
    packs = list(getattr(state, "skill_pack_info", None) or [])
    modes = _file_modes(state)
    if argument:
        target = next((e for e in exts if e.name == argument), None)
        if target is not None:
            enabled = toggle_extension(target.path)
            print(f"{GLYPH['ok']} 插件 {target.name} 已{'启用' if enabled else '停用'}（重启生效，输入 /restart 即可原地重启并保留当前对话）")
            return
        pack = next((p for p in packs if p.name == argument), None)
        if pack is not None:
            _set_pack_enabled(pack)
            return
        mode = next((p for p, _, _ in modes if p.stem == argument), None)
        if mode is not None:
            _set_mode_enabled(mode)
            return
        print(f"插件、技能包或工作模式不存在：{argument}"
              "（插件在 ~/.aaa/extensions/<name>/extension.toml；技能包是技能根下的分组目录；"
              "工作模式在 ~/.aaa/modes/<id>.md 或仓库 .aaa/modes/<id>.md）")
        return
    if not exts and not packs and not modes:
        print("没有发现插件、技能包或工作模式。插件放在 ~/.aaa/extensions/<name>/extension.toml（[mcp] 段）；"
              "技能根下建分组目录（内放技能，附 PACK.md 描述）即成包；"
              "工作模式放在 ~/.aaa/modes/<id>.md。")
        return
    items = []
    checked = []
    initial_state = {}
    if packs:
        items.append(picker.Item(None, "技能包", header=True))
        for pack in packs:
            token = ("pack", pack.name, pack)
            desc = f"{len(pack.members)} 个技能" + (f" · {pack.description[:40]}" if pack.description else "")
            items.append(picker.Item(token, pack.name, desc))
            initial_state[token[:2]] = bool(pack.enabled)
            if pack.enabled:
                checked.append(token)
    if exts:
        items.append(picker.Item(None, "MCP 插件", header=True))
        for ext in exts:
            token = ("mcp", ext.name, ext)
            items.append(picker.Item(token, f"{ext.name} {_source_tag(ext)}", "mcp"))
            initial_state[token[:2]] = bool(ext.enabled)
            if ext.enabled:
                checked.append(token)
    if modes:
        items.append(picker.Item(None, "工作模式", header=True))
        for path, source, enabled in modes:
            token = ("mode", path.stem, path)
            items.append(picker.Item(token, f"{path.stem} [{_SOURCE_LABELS.get(source, source)}]", "工作模式"))
            initial_state[token[:2]] = bool(enabled)
            if enabled:
                checked.append(token)

    current_state = dict(initial_state)

    def _toggle_item(token):
        kind, name, target = token
        try:
            if kind == "mode":
                now_enabled = plugin_mod.toggle_mode(target)
            else:
                now_enabled = toggle_extension(target.path)
        except OSError:
            return None
        current_state[(kind, name)] = now_enabled
        return now_enabled

    theme = str(state.settings.get("ui.theme")) if getattr(state, "settings", None) is not None else "default"
    picker.choose_many(
        "插件、技能包与工作模式（修改后重启生效）",
        items,
        checked=checked,
        theme=theme,
        on_toggle=_toggle_item,
    )
    enabled_names = [
        name for (kind, name), now in current_state.items()
        if now and now != initial_state[(kind, name)]
    ]
    disabled_names = [
        name for (kind, name), now in current_state.items()
        if not now and now != initial_state[(kind, name)]
    ]
    total = len(enabled_names) + len(disabled_names)
    if total:
        parts = []
        if enabled_names:
            parts.append(f"启用：{'、'.join(enabled_names)}")
        if disabled_names:
            parts.append(f"停用：{'、'.join(disabled_names)}")
        print(f"{GLYPH['ok']} 已调整 {total} 项（{'；'.join(parts)}），重启后生效；输入 /restart 即可原地重启并保留当前对话。")


_SOURCE_LABELS = {"project": "项目", "user": "用户", "builtin": "内置", "extension": "扩展"}


def _source_tag(item) -> str:
    source = getattr(item, "source", "user") or "user"
    return f"[{_SOURCE_LABELS.get(source, source)}]"

def _skills_command(state: AppState) -> None:
    """列出发现的技能；模型可用 get_skill_instructions 工具读取正文。"""
    settings = getattr(state, "settings", None)
    user_enabled = True if settings is None else bool(settings.get("skills.user_enabled"))
    user_dirs = "" if settings is None else str(settings.get("skills.user_dirs") or "").strip()
    bundle = getattr(state, "plugin_skills", None)
    if bundle is None:
        if not user_enabled:
            emit(state, "没有发现技能。用户级技能发现已关闭（/config skills.user_enabled），可开启或在仓库 .aaa/skills/<name>/SKILL.md 放置项目技能。")
        else:
            target = str(SKILLS_DIRS[0]) if (not user_dirs or user_dirs == USER_SKILLS_DEFAULT) else user_dirs
            emit(state, f"没有发现技能。技能放在 {target}/<name>/SKILL.md 或仓库 .aaa/skills/<name>/SKILL.md。")
        return
    sources = getattr(state, "skill_sources", {}) or {}
    packs = getattr(state, "skill_packs", {}) or {}
    rank = {"project": 0, "user": 1, "builtin": 2}
    skills = sorted(
        bundle.get_all_skills(),
        key=lambda s: (rank.get(sources.get(s.name, "builtin"), 3), packs.get(s.name, ""), s.name),
    )
    emit(state, f"发现 {len(skills)} 个技能", "bold")
    if settings is not None:
        if not user_enabled:
            emit(state, "用户级技能发现已关闭（/config skills.user_enabled）", "class:picker.hint")
        elif user_dirs:
            emit(state, f"用户级目录：{user_dirs}", "class:picker.hint")
    emit(state)
    for skill in skills:
        source = sources.get(str(skill.name), "builtin")
        desc = str(skill.description or "").splitlines()[0] if skill.description else ""
        pack = packs.get(str(skill.name))
        pack_tag = f" [{pack}]" if pack else ""
        emit(state, f"  {skill.name} [{_SOURCE_LABELS.get(source, source)}]{pack_tag}", "")
        emit(state, f"      {desc}", "class:picker.hint")


def _panel_command(state: AppState, argument: str) -> None:
    """查看/切换扩展面板：`/panel` 列出，`/panel <名>` 打开，`/panel off` 关闭。"""
    registry = getattr(state, "extension_registry", None)
    panels = list(getattr(registry, "panels", ()) or ()) if registry is not None else []
    if not panels:
        emit(state, "没有已注册的面板。编程式扩展可通过 register_panel 注册。")
        return
    argument = argument.strip()
    if not argument:
        active = getattr(registry, "active_panel", None)
        emit(state, f"已注册 {len(panels)} 个面板（当前：{active or '未打开'}）", "bold")
        for spec in panels:
            mark = "●" if spec.name == active else "○"
            emit(state, f"  {mark} {spec.name} — {spec.title}", "")
        emit(state, "用 /panel <名> 打开，/panel off 关闭。")
        return
    if argument == "off":
        registry.activate_panel(None)
        emit(state, "面板已关闭。")
        return
    if registry.activate_panel(argument):
        emit(state, f"面板 {argument} 已打开。")
    else:
        emit(state, f"没有名为 {argument} 的面板。用 /panel 查看列表。")


def _mcp_summary(ext) -> str:
    """声明的一行摘要：url 或启动命令。"""
    return str(ext.spec.get("url") or ext.spec.get("command") or "?")


def _pick_mcp(state: AppState, exts, title: str):
    """菜单选一个 MCP 插件；Esc/Ctrl-C 返回 None。"""
    picked = _menu(
        state, title,
        [picker.Item(e, f"{'●' if e.enabled else '○'} {e.name} {_source_tag(e)} · {_mcp_summary(e)}") for e in exts],
        subtitle="Esc 取消",
    )
    return None if picked in (picker.BACK, picker.ABORT) else picked


def _find_mcp(exts, name: str):
    ext = next((e for e in exts if e.name == name), None)
    if ext is None:
        print(f"没有名为 {name} 的 MCP 插件。用 /mcp 查看列表。")
    return ext


def _mcp_list(state: AppState) -> None:
    """列出发现的 MCP 插件与本次会话的连接结果。"""
    exts = state.plugin_extensions
    if not exts:
        print("没有发现 MCP 插件。用 /mcp add <名> <启动命令> 添加，"
              "或把声明放到 ~/.aaa/extensions/<名>/extension.toml。")
        return
    status = getattr(state, "mcp_status", None) or {}
    print(f"共 {len(exts)} 个 MCP 插件：")
    for ext in exts:
        mark = "●" if ext.enabled else "○"
        print(f"  {mark} {ext.name} {_source_tag(ext)} {status.get(ext.name, '')} — {_mcp_summary(ext)}")


def _mcp_add(state: AppState, rest: str) -> None:
    """添加用户级 MCP 插件：写 ~/.aaa/extensions/<名>/extension.toml，重启生效。"""
    parts = rest.split(None, 1)
    if not parts:
        name = _ask_value(state, "插件名称（字母、数字与 . _ -）")
        if not name or name in (picker.BACK, picker.ABORT):
            return
        line = _ask_value(state, "启动命令（或 --url <地址>）")
        if not line or line in (picker.BACK, picker.ABORT):
            return
        parts = [name.strip(), line.strip()]
    name = parts[0]
    tail = parts[1].strip() if len(parts) > 1 else ""
    url, command = "", ""
    if tail == "--url" or tail.startswith("--url "):
        url = tail[len("--url"):].strip()
        if not url:
            print("用法：/mcp add <名> --url <地址> 或 /mcp add <名> <启动命令>")
            return
    else:
        command = tail
    try:
        manifest = plugin_mod.add_mcp_server(name, command=command, url=url)
    except ValueError as exc:
        print(f"未创建：{sanitize(str(exc))}")
        return
    print(f"{GLYPH['ok']} 已写入 {manifest}（重启生效，输入 /restart 即可原地重启并保留当前对话）。可用 /mcp test {name} 先试连通性。")


def _mcp_remove(state: AppState, rest: str) -> None:
    """删除用户级 MCP 插件目录；项目级插件不在命令里删。"""
    exts = state.plugin_extensions
    if not exts:
        print("没有发现 MCP 插件。")
        return
    if rest:
        ext = _find_mcp(exts, rest)
        if ext is None:
            return
    else:
        ext = _pick_mcp(state, exts, "选择要删除的 MCP 插件")
        if ext is None:
            return
    if ext.source != "user":
        print(f"{ext.name} 是项目级插件（{ext.path}），请在仓库中删除。")
        return
    if _confirm(state, f"删除 MCP 插件 {ext.name}？目录 {ext.path} 将被移除") is not True:
        print("已取消。")
        return
    try:
        plugin_mod.remove_mcp_server(ext.path)
    except OSError as exc:
        print(f"删除失败：{sanitize(str(exc))}")
        return
    print(f"{GLYPH['ok']} 已删除 {ext.name}（重启生效，输入 /restart 即可原地重启并保留当前对话）")


def _mcp_test(state: AppState, rest: str) -> None:
    """当场连接一次并立即关闭，报告连通性与工具数。"""
    exts = state.plugin_extensions
    if not exts:
        print("没有可测试的 MCP 插件。先 /mcp add <名> <启动命令>。")
        return
    if rest:
        ext = _find_mcp(exts, rest)
        if ext is None:
            return
    else:
        ext = _pick_mcp(state, exts, "选择要测试的 MCP 插件")
        if ext is None:
            return
    note = "（已停用，仅测连通性）" if not ext.enabled else ""
    print(f"正在连接 {ext.name} …")
    ok, message = plugin_mod.probe_mcp(ext, plugin_mod.mcp_timeout(state.settings))
    mark = GLYPH["ok"] if ok else GLYPH["fail"]
    print(f"{mark} {ext.name}{note}：{sanitize(message)}")


def _mcp_command(state: AppState, argument: str) -> None:
    """管理 MCP 插件：`/mcp` 列表；add / remove / test 裸命令走菜单或输入，带参数直达。"""
    action, _, rest = argument.partition(" ")
    rest = rest.strip()
    if action in ("", "list"):
        _mcp_list(state)
    elif action == "add":
        _mcp_add(state, rest)
    elif action == "remove":
        _mcp_remove(state, rest)
    elif action == "test":
        _mcp_test(state, rest)
    else:
        print(f"未知子命令：{action}。用法：/mcp [list] | add <名> <命令|--url <地址>> | remove <名> | test [名]")
