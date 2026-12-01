"""`/export`：把当前会话导出为 markdown transcript。"""

from pathlib import Path

from .. import picker
from ..state import AppState
from ..ui import GLYPH
from .shared import _ask_value


def _export_command(state: AppState, argument: str) -> None:
    """把当前会话导出为 markdown transcript；默认写到 cwd 的 session-<id>.md。"""
    if not argument:
        default = str(Path.cwd() / f"session-{state.session_id}.md")
        raw = _ask_value(
            state, "导出路径", default=default,
            hint="Enter 确认 · 留空或 Esc 取消",
        )
        if raw in (picker.BACK, picker.ABORT) or not str(raw).strip():
            print(f"{GLYPH['dot']} 已取消。")
            return
        argument = str(raw).strip()
    target = Path(argument).expanduser() if argument else Path.cwd() / f"session-{state.session_id}.md"
    runs = state.runnable.db.get_runs(
        session_id=state.session_id, sort_by="created_at", sort_order="asc",
    ) or []
    lines: list[str] = [f"# 会话 {state.session_id}", ""]
    for run in runs:
        messages = getattr(run, "messages", None) or []
        user = next(
            (str(m.content) for m in messages
             if getattr(m, "role", "") == "user" and m.content), None
        )
        metadata = getattr(run, "metadata", None) or {}
        if metadata.get("aaa_background_wake"):
            lines.extend(["## background delegation", ""])
            user = None
        elif metadata.get("aaa_delegation_delivery"):
            user = getattr(getattr(run, "input", None), "input_content", None)
        if user:
            lines.append("## user")
            lines.append(user.strip())
            lines.append("")
        content = (getattr(run, "content", "") or "").strip()
        if content:
            lines.append("## assistant")
            lines.append(content)
            lines.append("")
        for tool in getattr(run, "tools", None) or []:
            name = getattr(tool, "tool_name", None)
            if name:
                result = getattr(tool, "result", None)
                lines.append(f"- `{name}` → {str(result)[:120] if result else '(无结果)'}")
        lines.append("")
    target.write_text("\n".join(lines), encoding="utf-8")
    print(f"{GLYPH['ok']} 已导出 {len(runs)} 轮 → {target}")
