"""`/trust`：查看或撤销项目级代码扩展的文件夹信任。"""

from pathlib import Path

from ... import trust as trust_mod
from ...plugins import project_dirs
from ..render import sanitize
from ..state import AppState
from ..ui import GLYPH, emit
from .shared import _table


def _trust_value(value: str) -> str:
    if value == trust_mod.ALWAYS:
        return "始终"
    if value.startswith(trust_mod.DENY_PREFIX):
        return "已拒绝"
    return value[:8]


def _trust_command(state: AppState, argument: str) -> None:
    """查看或撤销项目级代码扩展的文件夹信任；撤销下次启动生效。"""
    settings = state.settings
    project = project_dirs() if bool(settings.get("project.enabled")) else None
    entries = trust_mod.entries()
    parts = argument.split(None, 1)
    sub = parts[0] if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""

    if sub:
        if sub != "revoke":
            emit(state, "用法：/trust 或 /trust revoke <序号|文件夹路径>")
            return
        if not rest:
            emit(state, "用法：/trust revoke <序号|文件夹路径>")
            return
        roots = sorted(entries)
        target = None
        if rest.isdigit():
            number = int(rest)
            if 1 <= number <= len(roots):
                target = roots[number - 1]
        else:
            try:
                wanted = str(Path(rest).expanduser().resolve())
            except OSError:
                wanted = rest
            if wanted in entries:
                target = wanted
            else:
                target = next((root for root in roots if root.endswith(rest)), None)
        if target is None:
            emit(state, f"没有这条信任记录：{sanitize(rest)}")
            return
        if trust_mod.revoke(target):
            emit(state, f"{GLYPH['ok']} 已撤销信任：{sanitize(target)}（重启生效）")
        else:
            emit(state, f"没有这条信任记录：{sanitize(target)}")
        return

    if project is None:
        emit(state, "项目级发现已关闭（/config project.enabled）。")
    else:
        emit(state, f"项目信任 · {sanitize(str(project['root']))}", "bold")
        emit(state)
        labels = {
            "empty": "无内容",
            "always": "已信任（始终）",
            "trusted": "已信任（当前内容）",
            "denied": "已拒绝（当前内容，改动后会再询问）",
            "pending": "未表态（交互启动时会询问）",
        }
        _table(state, ["类别", "状态"], [
            [trust_mod.KIND_LABELS[kind], labels[trust_mod.status(project, kind)]]
            for kind in trust_mod.KINDS
        ])
    emit(state)
    emit(state, f"已信任文件夹（{len(entries)}）", "bold")
    if not entries:
        emit(state, "  无")
        return
    _table(state, ["#", "文件夹", "授权"], [
        [
            str(number),
            sanitize(root),
            "、".join(
                f"{trust_mod.KIND_LABELS.get(kind, kind)}:{_trust_value(value)}"
                for kind, value in sorted(kinds.items())
            ),
        ]
        for number, (root, kinds) in enumerate(sorted(entries.items()), 1)
    ], aligns="rll")
