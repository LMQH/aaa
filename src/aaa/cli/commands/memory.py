"""`/memory` 与嵌入增强：状态、引擎切换、引擎配置面、后台安装。"""

import threading
from pathlib import Path
from typing import Optional

from ... import trust as trust_mod
from ...config.settings import save as save_settings
from ...memory import engine_ids
from ...memory.agno import read_builtin
from .. import picker
from ..render import sanitize
from ..state import AppState
from ..ui import GLYPH
from .shared import _ask_value, _confirm, _format_value, _menu


def memory_choices(extra_dir: Optional[Path] = None) -> dict[str, str]:
    return {"off": "关闭", "builtin": "内置"} | {
        f"external:{engine_id}": f"外置：{engine_id}" for engine_id in engine_ids(extra_dir)
    }


def _memory_page(state: AppState, *, limit: int, page: int):
    if state.memory == "builtin":
        user_id = str(state.settings.get("memory.user_id"))
        return read_builtin(state.runnable.db, user_id, limit=limit, page=page)
    return state.memory.read(session_id=state.session_id, limit=limit, page=page)


def _memory_command(state: AppState, argument: str) -> None:
    """/memory 入口：状态 + 引擎菜单；`engine` 直达切换。失败在此收口，绝不把命令交给模型。"""
    try:
        if not argument:
            _memory_status(state)
            _memory_action_menu(state)
            return
        parts = argument.split(None, 1)
        sub = parts[0]
        rest = parts[1].strip() if len(parts) > 1 else ""
        if sub == "engine":
            _memory_engine(state, rest)
        elif sub == "config":
            _memory_config(state, rest)
        elif sub == "embedding":
            _memory_embedding(state, rest)
        else:
            print(f"未知子命令：{sanitize(sub)}（可用：engine、config、embedding）")
    except Exception as exc:
        print(f"{GLYPH['fail']} 记忆命令失败：{sanitize(str(exc))}")


def _memory_action_menu(state: AppState) -> None:
    """空闲引导菜单：切换引擎；外置引擎附带配置入口。Esc 逐级返回，静默退出。"""
    while True:
        choices = [picker.Item("engine", "切换记忆引擎…")]
        if state.memory is not None and state.memory != "builtin" and state.memory.config_specs():
            choices.append(picker.Item("config", "引擎配置…"))
        action = _menu(state, "记忆操作", choices, subtitle="Esc 返回输入")
        if action in (picker.BACK, picker.ABORT):
            return
        if action == "engine":
            if _memory_engine(state, ""):
                return
            continue
        if action == "config":
            if _memory_config(state, ""):
                return
            continue


def _memory_status(state: AppState) -> None:
    if state.memory is None:
        print("记忆已关闭。")
        return
    label = "内置" if state.memory == "builtin" else f"外置：{sanitize(state.memory.engine_id)}"
    print(f"记忆引擎：{label}")
    result = _memory_page(state, limit=1, page=1)
    if result is None:
        print("当前引擎不提供条目查看。")
    else:
        _, total = result
        print(f"共 {total} 条")


def _ask_engine_choice(state: AppState, choices: dict[str, str]):
    picked = _menu(
        state,
        "选择记忆引擎（重启后生效）",
        [picker.Item(value, label) for value, label in choices.items()],
        default=str(state.settings.get("memory.source")),
        subtitle="Esc 返回",
    )
    return None if picked in (picker.BACK, picker.ABORT) else picked


def _memory_engine(state: AppState, source: str) -> bool:
    choices = memory_choices(trust_mod.trusted_project_dir(state.settings, "memory_engines"))
    if not source:
        source = _ask_engine_choice(state, choices)
        if source is None:
            print(f"{GLYPH['dot']} 已取消。")
            return False
    if source not in choices:
        print(f"未知记忆引擎：{sanitize(source)}。用 /memory engine 选择。")
        return False
    previous = state.settings.get("memory.source")
    state.settings.set("memory.source", source)
    try:
        save_settings(state.settings)
    except Exception as exc:
        state.settings.set("memory.source", previous)
        print(f"{GLYPH['fail']} 保存失败：{sanitize(str(exc))}")
        return False
    print(f"{GLYPH['ok']} 已保存：{choices[source]}。重启后生效。")
    if source.startswith("external:miniviking") and not _embedding_installed():
        answer = _confirm(
            state,
            "开启完整能力（安装语义检索增强，约 50MB，需要网络，后台执行）？",
            default=True,
        )
        if answer is True:
            _memory_embedding(state, "install")
        else:
            print("已跳过；之后可用 /memory embedding install 开启。")
    return True


def _config_mask(spec: dict) -> str:
    current = spec.get("current")
    if spec.get("secret") and current:
        return "******"
    return _format_value(current)


def _config_label(spec: dict) -> str:
    return f"{spec['key']} = {_config_mask(spec)}  ·  {spec.get('description', '')}"


def _show_config_spec(spec: dict) -> None:
    print(f"{spec['key']}  ·  {spec.get('description', '')}")
    kind = spec.get("type", "str")
    bounds = []
    if spec.get("minimum") is not None:
        bounds.append(f"≥ {spec['minimum']}")
    if spec.get("maximum") is not None:
        bounds.append(f"≤ {spec['maximum']}")
    if spec.get("choices"):
        bounds.append("可选：" + "、".join(str(c) for c in spec["choices"]))
    detail = f"（{kind}，{'，'.join(bounds)}）" if bounds else f"（{kind}）"
    print(f"  当前：{_config_mask(spec)}　{detail}")


def _convert_config_value(spec: dict, raw: str):
    kind = spec.get("type", "str")
    text = raw.strip()
    if kind == "bool":
        low = text.lower()
        if low in ("true", "1", "是", "开"):
            return True
        if low in ("false", "0", "否", "关"):
            return False
        raise ValueError("需要 true / false")
    if kind == "int":
        try:
            value = int(text)
        except ValueError as exc:
            raise ValueError("需要整数") from exc
    elif kind == "float":
        try:
            value = float(text)
        except ValueError as exc:
            raise ValueError("需要数字") from exc
    else:
        value = text
    choices = spec.get("choices")
    if choices and str(value) not in {str(c) for c in choices}:
        raise ValueError("可选值：" + "、".join(str(c) for c in choices))
    minimum, maximum = spec.get("minimum"), spec.get("maximum")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if minimum is not None and value < minimum:
            raise ValueError(f"不能小于 {minimum}")
        if maximum is not None and value > maximum:
            raise ValueError(f"不能大于 {maximum}")
    return value


def _apply_config_value(state: AppState, spec: dict, raw: str) -> bool:
    try:
        value = _convert_config_value(spec, raw)
    except (ValueError, TypeError) as exc:
        print(f"{GLYPH['fail']} {sanitize(str(exc))}")
        return False
    result = state.memory.apply_config({spec["key"]: value})
    if result:
        print(f"{GLYPH['fail']} {sanitize(result)}")
        return False
    shown = "******" if spec.get("secret") and value else sanitize(str(value))
    print(f"{GLYPH['ok']} 已保存：{spec['key']} = {shown}。重启 aaa 后生效。")
    return True


def _memory_config(state: AppState, rest: str) -> bool:
    """当前记忆引擎的配置面：无参进两级菜单，`config <键> <值>` 直达修改。"""
    if state.memory is None:
        print("记忆已关闭；先切换到一个记忆引擎。")
        return False
    if state.memory == "builtin":
        print("内置记忆没有引擎级配置。")
        return False
    specs = state.memory.config_specs()
    if not specs:
        print("当前记忆引擎未提供配置面。")
        return False
    by_key = {spec["key"]: spec for spec in specs}
    if rest:
        parts = rest.split(None, 1)
        spec = by_key.get(parts[0])
        if spec is None:
            print(f"未知配置键：{sanitize(parts[0])}。用 /memory config 查看。")
            return False
        if len(parts) < 2 or not parts[1].strip():
            _show_config_spec(spec)
            return True
        _apply_config_value(state, spec, parts[1].strip())
        return True
    sections = sorted({spec.get("section") or spec["key"].split(".", 1)[0] for spec in specs})
    while True:
        section = _menu(
            state, "配置分组",
            [picker.Item(value, value) for value in sections],
            subtitle="Esc 返回输入",
        )
        if section in (picker.BACK, picker.ABORT):
            return False
        group = [
            spec for spec in specs
            if (spec.get("section") or spec["key"].split(".", 1)[0]) == section
        ]
        while True:
            key = _menu(
                state, "修改哪一项",
                [picker.Item(spec["key"], _config_label(spec)) for spec in group],
                subtitle="Esc 返回分组",
            )
            if key is picker.BACK:
                break
            if key is picker.ABORT:
                return False
            spec = by_key[key]
            _show_config_spec(spec)
            default = "" if (spec.get("secret") and spec.get("current")) else _format_value(spec.get("current"))
            if spec.get("choices"):
                picked = _menu(
                    state,
                    f"{spec['key']} · {spec.get('description', '')}",
                    [picker.Item(str(choice), str(choice)) for choice in spec["choices"]],
                    default=default,
                    subtitle="Esc 返回列表",
                )
                if picked is picker.BACK:
                    continue
                if picked is picker.ABORT:
                    return False
                raw = picked
            else:
                raw = _ask_value(
                    state,
                    f"{spec['key']} · {spec.get('description', '')}",
                    default=default,
                    hint=f"{spec.get('type', 'str')} · Enter 保存 · Esc 返回列表",
                )
                if raw is picker.BACK:
                    continue
                if raw is picker.ABORT:
                    return False
                if not str(raw).strip():
                    continue
            if not _apply_config_value(state, spec, str(raw).strip()):
                continue
            return True


def show_memory_status(state: AppState) -> None:
    """运行中放行的 `/memory`：只显示当前引擎状态，不弹菜单。"""
    _memory_status(state)


# ---- /memory embedding：可选增强的安装与状态 ------------------------

_EMBEDDING_INSTALL: dict = {
    "thread": None,
    "running": False,
    "lines": [],
    "ok": None,
}
_INSTALL_LINES_MAX = 60


def _embedding_install_log(line: str) -> None:
    lines = _EMBEDDING_INSTALL["lines"]
    lines.append(line)
    del lines[:-_INSTALL_LINES_MAX]


def _embedding_installed() -> bool:
    try:
        from miniviking.embed_install import extra_installed
    except ImportError:
        return False
    return extra_installed()


def _memory_embedding(state: AppState, argument: str) -> None:
    if argument not in ("", "install", "status"):
        print("用法：/memory embedding [install]")
        return
    installed = _embedding_installed()
    if argument == "install":
        if installed:
            print(f"{GLYPH['ok']} 嵌入增强已安装。重启 aaa 后生效。")
            return
        if _EMBEDDING_INSTALL["running"]:
            print(f"{GLYPH['dot']} 安装已在后台进行，用 /memory embedding 查看进度。")
            return
        _EMBEDDING_INSTALL["lines"].clear()
        _EMBEDDING_INSTALL["ok"] = None
        try:
            from miniviking.embed_install import install
        except ImportError:
            print(f"{GLYPH['fail']} 未找到 miniviking 包，无法安装增强。")
            return

        def job():
            ok = install(_embedding_install_log)
            _EMBEDDING_INSTALL["ok"] = bool(ok)
            _EMBEDDING_INSTALL["running"] = False

        thread = threading.Thread(target=job, name="miniviking-embed-install", daemon=True)
        _EMBEDDING_INSTALL["thread"] = thread
        _EMBEDDING_INSTALL["running"] = True
        thread.start()
        print(f"{GLYPH['dot']} 已开始后台安装（约 50MB，需要网络）。")
        print("继续聊天不受影响；用 /memory embedding 查看进度。")
        print("完成后重启 aaa 生效，模型权重将在下次启动自动下载。")
        return
    # status
    if installed:
        print(f"{GLYPH['ok']} 嵌入增强：已安装。")
        if state.memory is not None and getattr(state.memory, "engine_id", "") == "miniviking":
            print("重启 aaa 后语义检索将自动启用（模型权重在下次启动自动下载）。")
        return
    if _EMBEDDING_INSTALL["running"]:
        thread = _EMBEDDING_INSTALL["thread"]
        alive = bool(thread and thread.is_alive())
        print(f"{GLYPH['dot']} 安装进行中（{'执行中' if alive else '收尾中'}）。")
    elif _EMBEDDING_INSTALL["ok"] is False:
        print(f"{GLYPH['fail']} 上次安装失败，可重试 /memory embedding install。")
    else:
        print("嵌入增强：未安装。用 /memory embedding install 开启完整能力（约 50MB，需要网络）。")
    lines = _EMBEDDING_INSTALL["lines"]
    if lines:
        print("最近日志：")
        for line in lines[-8:]:
            print(f"  {sanitize(line)}")
