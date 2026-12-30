"""`/knowledge`：知识库状态与引擎切换（重启生效）。"""

from pathlib import Path
from typing import Optional

from ... import trust as trust_mod
from ...config.settings import save as save_settings
from ...knowledge import engine_ids
from ...model.binding import ModelBinder
from ...model.governance import (
    ROLE_KNOWLEDGE_EMBED,
    ModelTargetUnavailableError,
)
from .. import picker
from ..render import sanitize
from ..state import AppState
from ..ui import GLYPH
from .shared import _confirm, _menu


def knowledge_choices(extra_dir: Optional[Path] = None) -> dict[str, str]:
    return {"off": "关闭", "builtin": "内置（Agno Knowledge）"} | {
        f"external:{engine_id}": f"外置：{engine_id}" for engine_id in engine_ids(extra_dir)
    }


def _knowledge_status(state: AppState) -> None:
    source = str(state.settings.get("knowledge.source"))
    if state.knowledge is None:
        if source == "off":
            print("知识库已关闭。")
        else:
            print(f"知识库未启用（配置：{sanitize(source)}，本次启动未加载）。")
        return
    if source == "builtin":
        model = sanitize(str(getattr(state.knowledge, "embed_label", "") or "未记录"))
        print(f"知识库：内置　嵌入：{model}")
        idx_path = getattr(state.knowledge, "embed_index_path", None)
        if idx_path is not None:
            print(f"索引：{idx_path}")
        return
    label = sanitize(str(getattr(state.knowledge, "engine_id", source)))
    print(f"知识库：外置：{label}")


def _ask_engine_choice(state: AppState, choices: dict[str, str]):
    picked = _menu(
        state,
        "选择知识库引擎（重启后生效）",
        [picker.Item(value, label) for value, label in choices.items()],
        default=str(state.settings.get("knowledge.source")),
        subtitle="Esc 返回",
    )
    return None if picked in (picker.BACK, picker.ABORT) else picked


def _knowledge_engine(state: AppState, source: str) -> bool:
    choices = knowledge_choices(trust_mod.trusted_project_dir(state.settings, "knowledge_engines"))
    if not source:
        source = _ask_engine_choice(state, choices)
        if source is None:
            print(f"{GLYPH['dot']} 已取消。")
            return False
    if source not in choices:
        print(f"未知知识库引擎：{sanitize(source)}。用 /knowledge engine 选择。")
        return False
    previous = state.settings.get("knowledge.source")
    state.settings.set("knowledge.source", source)
    try:
        save_settings(state.settings)
    except Exception as exc:
        state.settings.set("knowledge.source", previous)
        print(f"{GLYPH['fail']} 保存失败：{sanitize(str(exc))}")
        return False
    print(f"{GLYPH['ok']} 已保存：{choices[source]}。重启后生效；输入 /restart 即可原地重启并保留当前对话。")
    if source == "builtin":
        try:
            ModelBinder(state.catalog, state.settings.governance).role(ROLE_KNOWLEDGE_EMBED)
        except (ModelTargetUnavailableError, ValueError):
            print("内置知识库需要嵌入模型：请先用 /provide 接入嵌入模型，并在 /model list 中配置 embedding 表。")
    return True


def _knowledge_add(state: AppState, target: str) -> bool:
    """把文件或目录交给当前引擎入库：显式命令、确认一次；内置走 Agno，外置交插件。"""
    knowledge = state.knowledge
    if knowledge is None:
        print("知识库未启用：用 /knowledge engine 选择引擎后重启。")
        return False
    insert = getattr(knowledge, "insert", None)
    if not callable(insert):
        print("当前引擎不支持入库：它没有提供 insert。")
        return False
    if not target:
        print("用法：/knowledge add <文件或目录>")
        return False
    path = Path(target).expanduser()
    if not path.exists():
        print(f"路径不存在：{sanitize(str(path))}")
        return False
    scope = str(path)
    if path.is_dir():
        count = sum(1 for item in path.rglob("*") if item.is_file())
        scope = f"{path}（{count} 个文件）"
    if _confirm(state, f"入库 {scope}？由当前知识引擎处理。", default=True) is not True:
        print(f"{GLYPH['dot']} 已取消。")
        return False
    print(f"{GLYPH['working']} 正在入库：{sanitize(str(path))} …")
    try:
        insert(path=str(path))
    except Exception as exc:
        print(f"{GLYPH['fail']} 入库失败：{sanitize(str(exc))}")
        return False
    print(f"{GLYPH['ok']} 已入库：{sanitize(str(path))}。可直接提问检索。")
    return True


def _knowledge_command(state: AppState, argument: str) -> None:
    """/knowledge 入口：状态 + 引擎菜单；`engine` 直达切换，`add` 入库。失败在此收口。"""
    try:
        if not argument:
            _knowledge_status(state)
            _knowledge_engine(state, "")
            return
        parts = argument.split(None, 1)
        sub = parts[0]
        rest = parts[1].strip() if len(parts) > 1 else ""
        if sub == "engine":
            _knowledge_engine(state, rest)
        elif sub == "add":
            _knowledge_add(state, rest)
        else:
            print(f"未知子命令：{sanitize(sub)}（可用：engine、add）")
    except Exception as exc:
        print(f"{GLYPH['fail']} 知识库命令失败：{sanitize(str(exc))}")


def show_knowledge_status(state: AppState) -> None:
    """运行中放行的 `/knowledge`：只显示状态，不弹菜单。"""
    _knowledge_status(state)
