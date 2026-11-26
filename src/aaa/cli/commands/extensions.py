"""`/plugin` 与 `/skills`：MCP 插件、技能包与技能清单。"""

from ...plugins import SkillPack, toggle_extension
from .. import picker
from ..render import sanitize
from ..state import AppState
from ..ui import GLYPH, emit
from .shared import _menu


def _set_pack_enabled(pack: SkillPack) -> None:
    """增删包目录的 `.disabled` 标记；失败时说明原因。"""
    try:
        enabled = toggle_extension(pack.path)
    except OSError as exc:
        print(f"技能包 {pack.name} 未改动：{sanitize(str(exc))}")
        return
    print(f"{GLYPH['ok']} 技能包 {pack.name} 已{'启用' if enabled else '停用'}（重启生效）")


def _plugin_command(state: AppState, argument: str) -> None:
    """查看或启停 MCP 插件与技能包；重启生效。

    带参数时先匹配 MCP 插件（保持既有用法），再匹配技能包。
    """
    exts = state.plugin_extensions
    packs = list(getattr(state, "skill_pack_info", None) or [])
    if argument:
        target = next((e for e in exts if e.name == argument), None)
        if target is not None:
            enabled = toggle_extension(target.path)
            print(f"{GLYPH['ok']} 插件 {target.name} 已{'启用' if enabled else '停用'}（重启生效）")
            return
        pack = next((p for p in packs if p.name == argument), None)
        if pack is not None:
            _set_pack_enabled(pack)
            return
        print(f"插件或技能包不存在：{argument}"
              "（插件在 ~/.aaa/extensions/<name>/extension.toml；技能包是技能根下的分组目录）")
        return
    if not exts and not packs:
        print("没有发现插件或技能包。插件放在 ~/.aaa/extensions/<name>/extension.toml（[mcp] 段）；"
              "技能根下建分组目录（内放技能，附 PACK.md 描述）即成包。")
        return
    picked = _menu(
        state,
        "选择插件或技能包（回车切换启停，重启生效）",
        [
            picker.Item(
                p,
                f"{'●' if p.enabled else '○'} {p.name} · {len(p.members)} 个技能"
                + (f" · {p.description[:40]}" if p.description else "")
                + " [技能包]",
            )
            for p in packs
        ] + [
            picker.Item(e, f"{'●' if e.enabled else '○'} {e.name} {_source_tag(e)}", "mcp")
            for e in exts
        ],
        subtitle="Esc 取消",
    )
    if picked in (picker.BACK, picker.ABORT):
        return
    if isinstance(picked, SkillPack):
        _set_pack_enabled(picked)
        return
    enabled = toggle_extension(picked.path)
    print(f"{GLYPH['ok']} 插件 {picked.name} 已{'启用' if enabled else '停用'}（重启生效）")


_SOURCE_LABELS = {"project": "项目", "user": "用户", "builtin": "内置", "extension": "扩展"}


def _source_tag(item) -> str:
    source = getattr(item, "source", "user") or "user"
    return f"[{_SOURCE_LABELS.get(source, source)}]"

def _skills_command(state: AppState) -> None:
    """列出发现的技能；模型可用 get_skill_instructions 工具读取正文。"""
    bundle = getattr(state, "plugin_skills", None)
    if bundle is None:
        emit(state, "没有发现技能。技能放在 ~/.agents/skills/<name>/SKILL.md 或仓库 .aaa/skills/<name>/SKILL.md。")
        return
    sources = getattr(state, "skill_sources", {}) or {}
    packs = getattr(state, "skill_packs", {}) or {}
    rank = {"project": 0, "user": 1, "builtin": 2}
    skills = sorted(
        bundle.get_all_skills(),
        key=lambda s: (rank.get(sources.get(s.name, "builtin"), 3), packs.get(s.name, ""), s.name),
    )
    emit(state, f"发现 {len(skills)} 个技能", "bold")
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
