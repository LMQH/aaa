"""aaa 自有指令；系统消息（含技能索引）仍由 Agno 组装。"""

import logging
import os
import re
from importlib.resources import files
from pathlib import Path
from typing import Collection

from ..boundary.policy import APPROVAL_ON_REQUEST, MODE_FULL, MODE_READ
from ..config.paths import APPEND_SYSTEM_PROMPT_FILE, SYSTEM_PROMPT_FILE
from ..plugins import project_dirs

logger = logging.getLogger(__name__)


# 工具指引段：文件名 → 任一在场即追加的工具名。指引只描述实际装配的工具。
SECTIONS = (
    ("files", ("read_file", "list_files", "grep", "find", "write_file", "edit_file", "move_file", "delete_file")),
    ("jobs", ("job_output",)),
    ("todos", ("todo_add",)),
    ("delegation", ("delegate_task",)),
    ("workflow", ("run_workflow", "list_workflows", "register_workflow", "save_workflow")),
)
_BULLET_TOOL = re.compile(r"^- `([a-z_]+)`")


def _builtin(name: str) -> str:
    return files(__package__).joinpath("prompts", name).read_text(encoding="utf-8").strip()


def _optional(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8-sig").strip()
    except FileNotFoundError:
        return ""
    except (OSError, UnicodeError) as exc:
        logger.warning("无法读取提示词 %s：%s", path, exc)
        return ""


def project_instructions(max_chars: int) -> str:
    """项目根 AGENTS.md 的注入块；上限为 0 或文件缺失时返回空。"""
    if max_chars <= 0:
        return ""
    project = project_dirs()
    if project is None:
        return ""
    text = _optional(project["agents_md"])
    if not text:
        return ""
    if len(text) > max_chars:
        text = text[: max(0, max_chars - 16)].rstrip() + "\n…(已截断)"
    return f'<project_instructions source="AGENTS.md">\n{text}\n</project_instructions>'


def goal_guidance() -> str:
    """目标起步与自动续跑共用的一段工作约定（随包提示词）。"""
    return _builtin("goal-mode.md")


def _prune(text: str, tools: Collection[str]) -> str:
    """删掉以不在场的工具名开头的条目。"""
    return "\n".join(
        line for line in text.split("\n")
        if not ((match := _BULLET_TOOL.match(line)) and match.group(1) not in tools)
    )


def _compact_permission_note(mode: str, sandbox_available: bool) -> str:
    if mode == MODE_READ:
        return "权限：当前为只读模式，禁止写文件或修改状态；只读命令在沙箱内运行。"
    if mode == MODE_FULL:
        return "权限：当前为全权限模式，读写不限，危险命令仍受审批策略约束。"
    if not sandbox_available:
        return "权限：当前无可用 OS 沙箱，受限模式下命令需逐条确认，写范围限当前工作区。"
    return (
        "权限：当前可写启动文件夹与临时目录（受保护的顶层目录只读），"
        "越界写或撞沙箱需显式申请审批（escalate=true）。"
    )


def instructions_for(
    mode: str,
    tools: Collection[str],
    project_text: str = "",
    *,
    approval: str = APPROVAL_ON_REQUEST,
    sandbox_available: bool = True,
    work_mode: str = "default",
    work_mode_prompt: str = "",
    active_goal: str = "",
    role_prompt: str = "",
    compact: bool = False,
) -> str:
    """装配顺序：基础指令 → 用户追加 → 项目指令 → 角色身份 → 当前目录 → 权限与交互策略 → 工具指引 → 工作模式 → 已批准的目标。"""
    base_prompt = _optional(SYSTEM_PROMPT_FILE) or _builtin("SYSTEM-compact.md" if compact else "SYSTEM.md")
    parts = [base_prompt]
    append = _optional(APPEND_SYSTEM_PROMPT_FILE)
    if append:
        parts.append(append)
    if project_text:
        parts.append(project_text)
    if role_prompt.strip():
        parts.append(role_prompt.strip())
    parts.append(f"<cwd>{Path.cwd()}</cwd>")
    sandbox_status = "off" if mode == MODE_FULL else ("active" if sandbox_available else "degraded")
    if compact:
        parts.append(_compact_permission_note(mode, sandbox_available))
    else:
        parts.append(_builtin("permission-modes.md"))
    parts.append(
        f"<permission_mode>{mode}</permission_mode>\n"
        f"<approval_policy>{approval}</approval_policy>\n"
        f"<sandbox_status>{sandbox_status}</sandbox_status>"
    )
    if not compact:
        if "run_shell_command" in tools:
            parts.append(_builtin("shell-windows.md" if os.name == "nt" else "shell-posix.md"))
        if "run_powershell" in tools:
            parts.append(_builtin("powershell.md"))
        for name, triggers in SECTIONS:
            if any(tool in tools for tool in triggers):
                parts.append(_prune(_builtin(f"{name}.md"), tools))
    elif "run_shell_command" in tools or "run_powershell" in tools:
        parts.append(
            "命令与文件工具：优先用 read_file/grep/find/edit_file 处理文件；"
            "run_shell_command 传 argv 数组（复杂管道用 bash -c）。"
        )
    # 工作模式放在系统指令最末尾（所有工具说明之后），避免被前文写工具指引稀释。
    if work_mode != "default" and work_mode_prompt.strip():
        parts.append(
            f'<work_mode name="{work_mode}">\n'
            f"{work_mode_prompt.strip()}\n"
            "</work_mode>"
        )
    # 当前会话目标契约放在工作模式之后：它不属于任何模式，切换模式不影响它。
    if active_goal.strip():
        rules = _builtin("active-goal.md")
        parts.append(f"<active_goal>\n{active_goal.strip()}\n{rules}\n</active_goal>")
    return "\n\n".join(parts)
