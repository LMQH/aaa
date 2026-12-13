"""`/config` 设置面板与启动动画选择；设置写入的唯一命令入口。"""

from typing import Dict, List, Optional

from ... import trust as trust_mod
from ...config.paths import ANIMATIONS_DIR
from ...config.settings import APPLY_RESTART, APPLY_RUNTIME, BY_PATH, parse_skill_dirs
from ...config.settings import save as save_settings
from .. import animations, picker, settings_view
from ..state import AppState
from ..ui import GLYPH
from .shared import _format_value, _menu


def _show_setting(state: AppState, path: str) -> None:
    key = BY_PATH.get(path)
    if key is None:
        print(f"未知配置键：{path}")
        return
    print(f"{path} = {_format_value(state.settings.get(path))}")
    print(f"  {state.settings.describe(path)}")


def _apply_setting(state: AppState, path: str) -> str:
    """落盘并按生效方式处理：runtime 重建 Agent；返回一句结果提示。"""
    key = BY_PATH[path]
    value = _format_value(state.settings.get(path))
    if key.apply == APPLY_RUNTIME:
        state.apply_settings()
        return f"{path} = {value}（已生效）"
    save_settings(state.settings)
    return f"{path} = {value}" + ("（重启生效）" if key.apply == APPLY_RESTART else "")


def set_setting(state: AppState, path: str, raw: str) -> tuple:
    """校验并写入一项设置；返回 (成功, 提示)。"""
    if path == "memory.source":
        return False, "记忆引擎请通过 /memory（或 /memory engine <引擎>）修改。"
    if path == "knowledge.source":
        return False, "知识库引擎请通过 /knowledge（或 /knowledge engine <引擎>）修改。"
    if path in ("boundary.default_mode", "boundary.default_approval"):
        return False, "权限与审批请通过 /permissions 管理。"
    if path == "ui.banner_animation":
        available = set(animations.discover(_animation_dirs(state)))
        if raw not in available:
            return False, f"未知动画：{raw}（可用：{'、'.join(sorted(available))}）"
    if path == "log.level":
        raw = raw.strip().upper()
        if raw not in ("DEBUG", "INFO", "WARNING", "ERROR"):
            return False, "log.level 只能是：DEBUG、INFO、WARNING、ERROR"
    if path == "skills.user_dirs":
        missing = [str(p) for p in parse_skill_dirs(raw) if not p.is_dir()]
        if missing:
            return False, f"技能目录不存在或不是目录：{'、'.join(missing)}；请先创建目录或检查拼写，未保存。"
    background = getattr(state, "background_delegation", None) if path == "memory.user_id" else None
    old_owner = state.delegation_owner if background is not None else None
    try:
        state.settings.set(path, raw)
    except ValueError as exc:
        return False, str(exc)
    if background is not None and state.delegation_owner != old_owner:
        background.cancel_owner(old_owner)
    return True, _apply_setting(state, path)


def _set_setting(state: AppState, path: str, raw: str) -> None:
    ok, message = set_setting(state, path, raw)
    print(f"{GLYPH['ok'] if ok else GLYPH['fail']} {message}")


def _animation_dirs(state: Optional[AppState] = None) -> tuple:
    """与启动解析同一组目录：受信任项目的动画、用户目录，包内由 discover 兜底。"""
    settings = getattr(state, "settings", None)
    dirs = []
    if settings is not None:
        project_dir = trust_mod.trusted_project_dir(settings, "animations")
        if project_dir is not None:
            dirs.append(project_dir)
    dirs.append(ANIMATIONS_DIR)
    return tuple(dirs)


_ANIMATION_DESCRIPTIONS = {animations.DEFAULT: "默认", "sharingan": "写轮眼，启动！", "skyblock": "空岛"}


def animation_choices(state: Optional[AppState] = None) -> Dict[str, str]:
    """可切换的启动动画 → 展示名；`/config start` 补全与选择器共用。"""
    return {
        name: _ANIMATION_DESCRIPTIONS.get(name, "启动动画")
        for name in sorted(animations.discover(_animation_dirs(state)))
    }


def _animation_items(state: Optional[AppState] = None) -> List[picker.Item]:
    choices = animation_choices(state)
    return [
        picker.Item(name, name, description)
        for name, description in choices.items()
    ]


def _choose_animation(state: AppState, *, subtitle: str = "Esc 返回"):
    return _menu(
        state,
        "启动动画（下次启动生效）",
        _animation_items(state),
        default=str(state.settings.get("ui.banner_animation")),
        subtitle=subtitle,
    )


def _config_menu(state: AppState) -> None:
    """打开设置面板：6 页签、常用/高级分层、子菜单与独立行编辑；退出后打印改动汇总。"""
    runtime_choices = {
        "ui.banner_animation": sorted(animations.discover(_animation_dirs(state))),
    }
    changed = settings_view.run(
        state,
        set_setting,
        theme=state.settings.get("ui.theme"),
        runtime_choices=runtime_choices,
    )
    if changed:
        restart_n = sum(1 for mode in changed.values() if mode == APPLY_RESTART)
        suffix = f"（其中 {restart_n} 项重启后生效）" if restart_n else ""
        print(f"{GLYPH['ok']} 已保存 {len(changed)} 项设置{suffix}")


def _config_command(state: AppState, argument: str) -> None:
    if not argument:
        _config_menu(state)
        return
    parts = argument.split(None, 1)
    start = parts[0] == "start"
    path = "ui.banner_animation" if start else parts[0]
    if len(parts) == 1:
        if start:
            picked = _choose_animation(state, subtitle="Esc 取消")
            if picked in (picker.BACK, picker.ABORT):
                return
            _set_setting(state, path, picked)
            return
        _show_setting(state, path)
        return
    _set_setting(state, path, parts[1].strip())
