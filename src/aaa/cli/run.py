"""一轮运行的流式输出、HITL 审批与事件格式化。

事件循环与渲染分开：`HumanEmitter` 是交互 REPL，`PlainEmitter` / `JsonEmitter`
给非交互模式用，三者共用同一套事件与审批逻辑。
"""

import inspect
import json
import logging
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set

from agno.agent import Agent
from agno.run import agent as agent_events

from ..boundary.policy import (
    ALWAYS_ASK_TOOLS,
    APPROVAL_NEVER,
    APPROVAL_ON_REQUEST,
    JUDGE_ALLOW,
    JUDGE_DENY,
    JUDGED_TOOLS,
    MODE_FULL,
    MODE_READ,
    MODE_WRITE,
    READ_TOOLS,
    SHELL_TOOLS,
    WRITE_TOOLS,
    OverrideScope,
    SandboxPolicy,
    active_override_scope,
    approved_overrides,
    degraded_overrides,
    get_tool_meta,
    grant_degraded_override,
    grant_override,
    judge,
    override_key,
    signature,
)
from ..extensions import emit_run_failed
from ..memory import MemoryHost
from ..model.transport import reset_cancel_scope, set_cancel_scope
from ..runtime.delegation import (
    DELEGATE_TOOL,
    SAVE_TOOL,
    WAIT_TOOL,
    batch_owner,
    describe_save,
    parent_run_id,
    save_approvals,
)
from ..runtime.workflow_tools import (
    RUN_WORKFLOW_TOOL,
    SAVE_WORKFLOW_TOOL,
    describe_save_workflow,
    workflow_save_approvals,
)
from . import picker
from .compaction import ACTIVITY_LABELS, format_compacted_detail
from .errors import display_message, identify_event, identify_exc, safe_text
from .render import MarkdownStream, render_diff, sanitize
from .ui import (
    GLYPH,
    StatusLine,
    code_theme_for,
    display_width,
    ellipsize,
    markdown_theme,
    token_ansi,
)

# 运行期异常落 ~/.aaa/logs/aaa.log（logging_setup 给 "aaa" 挂了文件 handler）。
logger = logging.getLogger("aaa")

# 内置文件与检索工具名集合，源自 boundary.policy（对应 tools.builtin.files.WorkspaceTools 装配的全部文件工具）。
_FILE_TOOLS = READ_TOOLS | WRITE_TOOLS


def _first_str(args: dict, *keys: str) -> str:
    for key in keys:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


_ACTIONS = {
    "read_file": "读取文件", "list_files": "查看目录", "grep": "搜索内容", "find": "搜索文件",
    "write_file": "写入文件", "edit_file": "编辑文件", "move_file": "移动文件", "delete_file": "删除文件",
    "web_search": "检索网页", "web_fetch": "读取网页",
    "create_plugin": "创建扩展", "create_skill": "创建技能",
    "delegate_task": "委派后台任务", "run_workflow": "运行工作流",
    **dict.fromkeys(SHELL_TOOLS, "执行命令"),
}
_MERGE_READS = READ_TOOLS | {"web_search", "web_fetch"}


def tool_action(name: str) -> str:
    return _ACTIONS.get(name, name)


def approval_target(name: str, args) -> str:
    """提取审批卡片展示用的目标摘要（完整安全处理后内容仍在详情抽屉可见）。"""
    if not isinstance(args, dict) or not args:
        return ""
    if name in SHELL_TOOLS:
        command = _first_str(args, "command", "script", "cmd")
        if not command and isinstance(args.get("args"), (list, tuple)):
            command = " ".join(str(item) for item in args["args"])
        lines = command.splitlines()
        first = lines[0] if lines else ""
        extra = f"（+{len(lines) - 1} 行）" if len(lines) > 1 else ""
        return f"{ellipsize(first, 120)}{extra}".rstrip()
    if name in _FILE_TOOLS:
        dst = _first_str(args, "dst")
        path = _first_str(args, "path", "src", "file_path", "file", "directory")
        return f"{path}{f' → {dst}' if dst else ''}".rstrip()
    return _first_str(args, "path", "name", "entry", "query", "url")


def _plain_approval_reason(name: str, description: str) -> str:
    text = safe_text(description).strip()
    prefixes = (f"{name}（提权 · 本次将在沙箱外执行）：", f"{name}（无沙箱降级 · 本次将直接运行）：", f"{name}：")
    for prefix in prefixes:
        if text.startswith(prefix):
            text = text[len(prefix):].strip()
            break
    replacements = (
        ("请求在沙箱外提权执行（理由：", "需要在系统隔离外运行（仅本次有效；原因："),
        ("请求在沙箱外提权执行", "需要在系统隔离外运行（仅本次有效）"),
        ("当前环境无 OS 沙箱（降级模式），命令需逐条确认后直接运行",
         "当前环境缺少系统级写隔离，本次命令将直接运行，可能修改当前文件夹外的文件"),
        ("无沙箱降级", "无系统隔离"),
        ("HITL 模式下写操作需确认", "当前设置为写入前确认（仅本次有效）"),
        ("HITL 模式下命令执行需确认", "当前设置为执行命令前确认（仅本次有效）"),
        ("HITL 模式下委派需确认", "当前设置为委派前确认（仅本次有效）"),
        ("HITL 模式下Workflow 运行需确认", "当前设置为运行工作流前确认（仅本次有效）"),
        ("read-only 模式下禁止写入：", "当前为仅查看模式，目标路径需要确认后才能写入："),
        ("写入可写范围之外：", "目标位于当前文件夹之外，需要确认（仅本次有效）："),
        ("沙箱外工具未声明只读，受限模式下需确认", "外部工具未声明只读，受限模式下需要确认（仅本次有效）"),
        ("修改用户配置或安装可执行扩展", "将修改配置或安装可执行扩展，确认后才会生效（仅本次有效）"),
    )
    for old, new in replacements:
        text = text.replace(old, new)
    return text


def format_approval_card(
    name: str,
    args,
    description: Optional[str] = None,
    *,
    allow_session_unsandboxed: bool = False,
) -> tuple[str, str, List[str]]:
    """生成通俗中文审批卡片三要素：`(动作标题, 目标摘要, 风险说明行)`。"""
    title = tool_action(name)
    if title == name and name.startswith("mcp_"):
        title = "调用外部工具"
    target = safe_text(approval_target(name, args))
    risk_lines: List[str] = []
    if description:
        plain = _plain_approval_reason(name, str(description))
        if plain:
            risk_lines.extend(line for line in plain.splitlines() if line.strip())
    if allow_session_unsandboxed:
        risk_lines.append(
            "选择「本会话信任常规命令执行（无系统隔离）」后，本会话常规命令不再逐条确认；"
            "但缺少系统级写隔离，关键路径删除与越界写入仍会拦截，重启后恢复逐条确认。"
        )
    return title, target, risk_lines


def tool_summary(name: str, args) -> str:
    """按工具类别提炼可读单行目标摘要，取代裸 JSON 截断。

    文件读写与编辑提炼短路径（编辑附增删行摘要）、检索提炼模式与目录、命令提炼首行、
    委派与等待提炼入口或任务数；其余工具回落首个关键参数或精简键值对。
    """
    if not isinstance(args, dict) or not args:
        return str(name)
    if name in SHELL_TOOLS:
        command = _first_str(args, "command", "script", "cmd")
        if not command and isinstance(args.get("args"), (list, tuple)):
            command = " ".join(str(item) for item in args["args"])
        lines = command.splitlines()
        first = lines[0] if lines else ""
        extra = f"（+{len(lines) - 1} 行）" if len(lines) > 1 else ""
        return f"{name} {ellipsize(first, 96)}{extra}".rstrip()
    if name == "edit_file":
        note = ""
        old, new = args.get("old_str"), args.get("new_str")
        if isinstance(old, str) and isinstance(new, str) and (old or new):
            removed = len(old.splitlines()) if old else 0
            added = len(new.splitlines()) if new else 0
            note = f" · +{added} −{removed}"
        path = _first_str(args, "path", "file_path", "file")
        return f"{name} {path}{note}".rstrip()
    if name in ("find", "grep"):
        pattern = _first_str(args, "pattern")
        path = _first_str(args, "path") or "."
        return f"{name} {pattern} · {path}".rstrip()
    if name in _FILE_TOOLS:
        dst = _first_str(args, "dst")
        path = _first_str(args, "path", "src", "file_path", "file", "directory")
        return f"{name} {path}{f' → {dst}' if dst else ''}".rstrip()
    if name == DELEGATE_TOOL:
        tasks = args.get("tasks")
        count = len(tasks) if isinstance(tasks, (list, tuple)) else 0
        entry = _first_str(args, "name", "entry", "agent")
        return f"{name} {entry}{f' · {count} 个子任务' if count else ''}".rstrip()
    if name == WAIT_TOOL:
        return f"{name} {_first_str(args, 'mode', 'timeout_ms')}".rstrip()
    if name == SAVE_TOOL:
        definition = args.get("definition")
        entry = definition.get("entry") if isinstance(definition, dict) else ""
        return f"{name} {entry or _first_str(args, 'name', 'path')}".rstrip()
    if name == SAVE_WORKFLOW_TOOL:
        definition = args.get("definition")
        entry = definition.get("name") if isinstance(definition, dict) else ""
        return f"{name} {entry or _first_str(args, 'name', 'path')}".rstrip()
    if name == RUN_WORKFLOW_TOOL:
        return f"{name} {_first_str(args, 'name')}".rstrip()
    if name == "web_search":
        return f"{name} {_first_str(args, 'query')}".rstrip()
    if name.startswith("todo_"):
        return f"{name} {_first_str(args, 'text', 'index')}".rstrip()
    items = [f"{key}={str(value).splitlines()[0]}" for key, value in args.items() if str(value).splitlines()]
    return f"{name} {ellipsize(' · '.join(items), 96)}".rstrip()


def _usage_of(metrics) -> Optional[tuple]:
    """从 RunMetrics.details 汇总四类 token；没有明细时返回 None。"""
    details = getattr(metrics, "details", None)
    if not details:
        return None
    totals = [0, 0, 0, 0]
    for entries in details.values():
        for m in entries or []:
            totals[0] += getattr(m, "input_tokens", 0) or 0
            totals[1] += getattr(m, "output_tokens", 0) or 0
            totals[2] += getattr(m, "cache_read_tokens", 0) or 0
            totals[3] += getattr(m, "cache_write_tokens", 0) or 0
    return tuple(totals)


def _result_summary(result) -> str:
    """工具结果的第一行摘要；空结果返回空串。"""
    text = str(result or "").strip()
    if not text:
        return ""
    first = text.splitlines()[0]
    return first[:120] + ("…" if len(first) > 120 else "")


def _fmt_tokens(value: Optional[int]) -> str:
    """把 token 数量压成紧凑可读形式（如 14.2k / 92k / 850）。"""
    if value is None:
        return ""
    count = int(value)
    if count >= 1_000_000:
        return f"{count / 1_000_000:.1f}M"
    if count >= 10_000:
        return f"{count / 1_000:.0f}k"
    if count >= 1_000:
        return f"{count / 1_000:.1f}k"
    return str(count)


def _format_arg_value(value) -> str:
    """把单个工具参数值整理为简洁单行文本。"""
    if isinstance(value, str):
        lines = value.splitlines()
        if not lines:
            return '""'
        first = lines[0]
        extra = f"（+{len(lines) - 1} 行）" if len(lines) > 1 else ""
        return f"{ellipsize(first, 120)}{extra}"
    if isinstance(value, (dict, list)):
        try:
            raw = json.dumps(value, ensure_ascii=False, default=str)
        except (TypeError, ValueError):
            raw = str(value)
        return ellipsize(raw, 120)
    return ellipsize(str(value), 120)


def _thinking_summary_snippet(text: str, width: int) -> str:
    """提炼思考过程首句摘要，折叠空白并按列宽截断。"""
    for raw in str(text).splitlines():
        compact = " ".join(raw.split())
        if compact:
            return ellipsize(compact, max(16, width))
    return ""


def _result_preview_lines(result, limit: int, width: int) -> tuple[List[str], int]:
    """把工具返回正文裁成最多 limit 行的预览，返回 (展示行, 剩余行数)。"""
    text = str(result or "")
    raw_lines = [sanitize(line) for line in text.splitlines()]
    while raw_lines and not raw_lines[-1].strip():
        raw_lines.pop()
    if not raw_lines:
        return [], 0
    cap = max(1, int(limit))
    col_cap = max(20, int(width) - 8)
    shown = [ellipsize(line, col_cap) for line in raw_lines[:cap]]
    remaining = max(0, len(raw_lines) - cap)
    return shown, remaining


def _extract_citations(citations) -> List[Dict[str, str]]:
    """从 Agno Citations 提取去重前的 URL 与文档引用条目。"""
    if citations is None:
        return []
    out: List[Dict[str, str]] = []
    for item in getattr(citations, "urls", None) or ():
        url = str(getattr(item, "url", None) or "").strip()
        title = str(getattr(item, "title", None) or "").strip()
        if url or title:
            out.append({"title": title, "url": url})
    for doc in getattr(citations, "documents", None) or ():
        title = str(getattr(doc, "document_title", None) or getattr(doc, "file_name", None) or "").strip()
        excerpt = str(getattr(doc, "cited_text", None) or "").strip()
        if title or excerpt:
            out.append({"title": title, "url": ellipsize(" ".join(excerpt.split()), 96)})
    return out


def _extract_memory_items(memories) -> List[str]:
    """从 MemoryUpdateCompletedEvent.memories 提炼单行记忆摘要。"""
    out: List[str] = []
    for item in memories or ():
        if isinstance(item, str):
            text = item.strip()
        elif isinstance(item, dict):
            text = str(item.get("memory") or item.get("content") or "").strip()
        else:
            text = str(getattr(item, "memory", None) or getattr(item, "content", None) or "").strip()
        if text:
            out.append(" ".join(text.split()))
    return out


def _looks_redacted_blob(text: str) -> bool:
    """Agno 把部分提供方的加密思考（如 redacted_thinking.data）合进 reasoning_content，
    识别纯长串密文/base64 块避免把乱码打到终端。"""
    stripped = text.strip()
    if len(stripped) < 48 or any(ch.isspace() for ch in stripped):
        return False
    return all(ch.isalnum() or ch in "+/_=-" for ch in stripped)


def _extract_reasoning_step_delta(step, cumulative_text: str, already: str) -> str:
    """从 ReasoningStepEvent 提炼尚未输出的新增思考文本，避免与 delta 重复。"""
    cum = str(cumulative_text or "")
    if cum:
        if already and cum.startswith(already):
            return cum[len(already):]
        if not already:
            return cum
    if step is None:
        return ""
    title = str(getattr(step, "title", None) or "").strip()
    body = str(getattr(step, "reasoning", None) or "").strip()
    if title and body:
        chunk = f"{title}：{body}\n"
    else:
        chunk = (body or title) + ("\n" if (body or title) else "")
    if chunk and chunk.strip() and chunk.strip() in already:
        return ""
    return chunk


def _batch_change_note(result) -> Optional[str]:
    """委派收件时的改动汇总：改动文件清单与有动作被拒的子任务数。"""
    try:
        payload = json.loads(result) if isinstance(result, str) else result
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    changed = payload.get("changed_files") or []
    tasks = payload.get("tasks") or []
    refused = [item for item in tasks if isinstance(item, dict) and item.get("refusals")]
    if payload.get("refusals"):
        refused.append({"refusals": payload["refusals"]})
    if not changed and not refused:
        return None
    parts: List[str] = []
    if changed:
        shown = "、".join(str(path) for path in changed[:8])
        parts.append(f"批内改动 {len(changed)} 个文件：{shown}" + ("…" if len(changed) > 8 else ""))
    if refused:
        parts.append(f"{len(refused)} 个子任务有动作被拒绝")
    return "；".join(parts)


def _tool_duration(tool, started: Optional[float]) -> float:
    """优先用 Agno 记录的耗时，没有则用本地计时。"""
    metrics = getattr(tool, "metrics", None)
    duration = getattr(metrics, "duration", None) if metrics is not None else None
    if duration:
        return float(duration)
    return time.monotonic() - started if started else 0.0


INLINE_DIFF_LINES = 30  # verbose 档行内 diff 的行数上限，超出折叠提示按 Ctrl-O 查看。


def _args_diff(name: str, args) -> Optional[str]:
    """从编辑参数生成拟议片段，行号相对片段，不代表实际落盘结果。"""
    if name != "edit_file" or not isinstance(args, dict):
        return None
    path = str(args.get("path") or "")
    old, new = args.get("old_str"), args.get("new_str")
    if not path or not isinstance(old, str) or not isinstance(new, str) or old == new:
        return None
    lines = [f"--- {sanitize(path)}", f"+++ {sanitize(path)}", "@@ -1 +1 @@"]
    lines += [f"-{sanitize(line)}" for line in old.splitlines()] or ["-"]
    lines += [f"+{sanitize(line)}" for line in new.splitlines()] or ["+"]
    return "\n".join(lines)


class HumanEmitter:
    """交互渲染：状态行、流式正文、思考过程、工具树与系统活动。"""

    interactive_events: bool = True
    supports_approval_prompt: bool = True

    def __init__(self, theme=None, settings_get=None) -> None:
        self.status = StatusLine()
        self.line_open = False
        self.colors = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
        # theme 是返回主题名的回调（热切即时生效）；settings_get 读取 ui.* 显露档位。
        self._theme_name = theme or (lambda: "default")
        self._settings_get = settings_get
        self._tool_summaries: Dict[str, str] = {}
        self._reads: list[str] = []
        self._read_kind = ""
        self._thinking_open = False
        self._thinking_col = 0
        self._thinking_started_output = False
        name = str(self._theme_name())
        self.markdown = MarkdownStream(
            color=self.colors, theme=markdown_theme(name), code_theme=code_theme_for(name),
        )

    def _sync_theme(self) -> None:
        name = str(self._theme_name())
        expected = code_theme_for(name)
        if self.markdown.code_theme != expected:
            self.markdown.retarget(markdown_theme(name), expected)

    def _setting(self, key: str, default):
        getter = self._settings_get or (lambda k, d=None: d)
        value = getter(key)
        return default if value is None else value

    def _thinking_detail(self) -> str:
        return str(self._setting("ui.thinking_detail", "summary") or "summary")

    def _detail(self) -> str:
        return str(self._setting("ui.tool_detail", "compact") or "compact")

    def _activity_detail(self) -> str:
        return str(self._setting("ui.activity_detail", "compact") or "compact")

    def _tool_preview_lines(self) -> int:
        try:
            return max(1, int(self._setting("ui.tool_preview_lines", 8)))
        except (TypeError, ValueError):
            return 8

    def _terminal_width(self) -> int:
        return shutil.get_terminal_size().columns

    def _write(self, text: str) -> None:
        sys.stdout.write(text)
        sys.stdout.flush()

    def _flush_markdown(self) -> None:
        tail = self.markdown.close()
        if tail:
            self._write(("" if self.line_open else "\n") + tail)
            self.line_open = True

    def _close_thinking_stream(self) -> None:
        if self._thinking_open:
            self._write("\n")
            self._thinking_open = False
            self._thinking_col = 0

    def _line(self, text: str) -> None:
        self.status.clear()
        self._close_thinking_stream()
        self._flush_markdown()
        self._write(("\n" if self.line_open else "") + sanitize(text) + "\n")
        self.line_open = False

    def _styled_line(self, text: str, ansi: str = "") -> None:
        """语义着色行：正文先过 sanitize 再包主题色 ANSI，绝不放大工具文本自带的转义。"""
        self.status.clear()
        self._close_thinking_stream()
        self._flush_markdown()
        body = safe_text(text)
        if ansi and self.colors:
            body = f"{ansi}{body}\x1b[0m"
        self._write(("\n" if self.line_open else "") + body + "\n")
        self.line_open = False

    def _guide_line(
        self,
        indent: str,
        glyph: str,
        text: str,
        *,
        text_token: str = "muted",
        guide_token: str = "guide",
        italic: bool = False,
    ) -> None:
        """带左侧单宽导引符号的语义行：导引符号与正文各自按主题 token 着色。"""
        self.status.clear()
        self._close_thinking_stream()
        self._flush_markdown()
        body = safe_text(text)
        theme = str(self._theme_name())
        if self.colors:
            g_ansi = token_ansi(guide_token, theme)
            t_ansi = token_ansi(text_token, theme, italic=italic)
            g_part = f"{g_ansi}{glyph}\x1b[0m" if g_ansi else glyph
            t_part = f"{t_ansi}{body}\x1b[0m" if t_ansi else body
            rendered = f"{indent}{g_part} {t_part}"
        else:
            rendered = f"{indent}{glyph} {body}"
        self._write(("\n" if self.line_open else "") + rendered + "\n")
        self.line_open = False

    def _stream_thinking_chunk(self, chunk: str, theme: str) -> None:
        """full 档流式思考：逐字输出到对话主流，每行以弱化导引线 `╎` 起始并按终端列宽软折。"""
        clean = sanitize(chunk)
        if not clean:
            return
        self.status.clear()
        self._flush_markdown()
        if self.line_open:
            self._write("\n")
            self.line_open = False
        if not self._thinking_started_output:
            self._thinking_started_output = True
        max_cols = max(20, self._terminal_width() - 4)
        g_ansi = token_ansi("guide", theme) if self.colors else ""
        t_ansi = token_ansi("thinking", theme, italic=True) if self.colors else ""
        lead = f"  {g_ansi}{GLYPH['mark']}\x1b[0m " if g_ansi else f"  {GLYPH['mark']} "

        def emit_styled(part: str) -> None:
            if not part:
                return
            if t_ansi:
                self._write(f"{t_ansi}{part}\x1b[0m")
            else:
                self._write(part)

        for raw in clean.splitlines(keepends=True):
            has_nl = raw.endswith("\n")
            line = raw[:-1] if has_nl else raw
            if not self._thinking_open:
                self._write(lead)
                self._thinking_open = True
                self._thinking_col = 0
            seg = ""
            for ch in line:
                w = max(0, display_width(ch))
                if self._thinking_col and self._thinking_col + w > max_cols:
                    emit_styled(seg)
                    self._write("\n" + lead)
                    seg = ch
                    self._thinking_col = w
                else:
                    seg += ch
                    self._thinking_col += w
            emit_styled(seg)
            if has_nl:
                self._write("\n")
                self._thinking_open = False
                self._thinking_col = 0

    def _emit_error_lines(self, text: str, limit: int, *, skip_first: bool = False) -> None:
        lines = [sanitize(line) for line in str(text or "").splitlines() if line.strip()]
        if skip_first and lines:
            lines = lines[1:]
        if not lines:
            return
        col_cap = max(20, self._terminal_width() - 8)
        for line in lines[:limit]:
            self._guide_line("      ", GLYPH["mark"], ellipsize(line, col_cap), text_token="error")
        if len(lines) > limit:
            self._guide_line(
                "      ", GLYPH["mark"], f"… 还有 {len(lines) - limit} 行，按 Ctrl-O 查看全文",
                text_token="dim",
            )

    def _flush_reads(self) -> None:
        if self._reads:
            label = self._reads[0] if len(self._reads) == 1 else f"{tool_action(self._read_kind)} {len(self._reads)} 次"
            self._guide_line("  ", GLYPH["ok"], f"{label} · Ctrl-O 查看详情")
            self._reads.clear()

    def event(self, kind: str, **data) -> None:
        self._sync_theme()
        if kind in ("tool_start", "tool_done"):
            if data["tool"] != self._read_kind or data.get("error"):
                self._flush_reads()
        elif kind not in ("model_start", "model_done", "usage"):
            self._flush_reads()
        theme = str(self._theme_name())
        if kind == "model_start":
            self.status.update(f"  \x1b[2m{GLYPH['working']} 正在理解…\x1b[0m")
        elif kind == "model_fallback":
            primary = str(data.get("primary") or "主模型")
            target = str(data.get("model") or "备用模型")
            self._guide_line(
                "  ", GLYPH["warn"], f"主模型 {primary} 异常，已切换至 {target}",
                text_token="warning", guide_token="warning",
            )
        elif kind == "reasoning_start":
            self._thinking_open = False
            self._thinking_col = 0
            self._thinking_started_output = False
        elif kind == "reasoning_delta":
            if self._thinking_detail() == "full" and data.get("text"):
                self._stream_thinking_chunk(str(data["text"]), theme)
        elif kind == "reasoning_done":
            mode = self._thinking_detail()
            self._close_thinking_stream()
            duration = float(data.get("duration") or 0.0)
            text = str(data.get("text") or "").strip()
            redacted = bool(data.get("redacted"))
            if mode == "summary":
                if redacted and not text:
                    self._guide_line(
                        "  ", GLYPH["mark"], f"思考 {duration:.1f}s · 提供方已隐藏推理细节",
                        text_token="thinking", italic=True,
                    )
                elif text:
                    snippet = _thinking_summary_snippet(text, max(24, self._terminal_width() - 22))
                    self._guide_line(
                        "  ", GLYPH["mark"], f"思考 {duration:.1f}s · {snippet}",
                        text_token="thinking", italic=True,
                    )
            elif mode == "full" and redacted and not self._thinking_started_output:
                self._guide_line(
                    "  ", GLYPH["mark"], f"思考 {duration:.1f}s · 提供方已隐藏推理细节",
                    text_token="thinking", italic=True,
                )
            self._thinking_started_output = False
        elif kind == "content":
            self.status.clear()
            self._close_thinking_stream()
            rendered = self.markdown.feed(sanitize(str(data["text"])))
            if rendered:
                self._write(("" if self.line_open else "\n") + rendered)
                self.line_open = True
        elif kind == "tool_start":
            key = str(data.get("call_id") or data["tool"])
            name = data["tool"]
            summary = tool_summary(name, data.get("args"))
            if self._detail() != "verbose":
                summary = tool_action(name) + summary.removeprefix(name)
            summary = ellipsize(safe_text(summary), 160)
            self._tool_summaries[key] = summary
            detail = self._detail()
            if detail == "minimal" or (detail == "compact" and name in _MERGE_READS):
                return
            self._guide_line("  ", GLYPH["title"], summary, text_token="muted", guide_token="guide")
            if detail == "verbose":
                args = data.get("args")
                diff_text = _args_diff(str(data.get("tool", "")), args)
                if isinstance(args, dict) and args:
                    shown_items = [
                        (k, v) for k, v in args.items()
                        if not (diff_text and k in ("old_str", "new_str"))
                    ]
                    for arg_key, arg_val in shown_items[:8]:
                        self._guide_line(
                            "    ", GLYPH["mark"], f"{arg_key}: {_format_arg_value(arg_val)}",
                            text_token="dim", guide_token="guide",
                        )
                    if len(shown_items) > 8:
                        self._guide_line(
                            "    ", GLYPH["mark"], f"… 还有 {len(shown_items) - 8} 个参数",
                            text_token="dim", guide_token="guide",
                        )
                if diff_text:
                    self._guide_line(
                        "    ", GLYPH["mark"], "拟议修改片段（行号非文件行号，实际结果以工具返回为准）",
                        text_token="dim", guide_token="guide",
                    )
                    rendered = render_diff(
                        safe_text(diff_text), width=self._terminal_width(), color=self.colors, max_lines=INLINE_DIFF_LINES,
                    )
                    self._write(("" if self.line_open else "\n") + rendered)
                    self.line_open = False
        elif kind == "tool_done":
            key = str(data.get("call_id") or data["tool"])
            start_summary = self._tool_summaries.pop(key, str(data["tool"]))
            result = data.get("result")
            summary = _result_summary(result)
            suffix = f" · {summary}" if summary else ""
            failed = bool(data.get("error"))
            mark = GLYPH["fail"] if failed else GLYPH["ok"]
            status_token = "error" if failed else "success"
            detail = self._detail()
            if detail != "verbose" and data["tool"] in _MERGE_READS and not failed:
                self._read_kind = data["tool"]
                self._reads.append(start_summary)
                return
            if detail == "minimal" or (failed and detail == "compact" and data["tool"] in _MERGE_READS):
                self._styled_line(
                    f"  {mark} {start_summary} · {data['duration']:.1f}s{suffix}",
                    token_ansi(status_token, theme),
                )
                return
            self._guide_line(
                "    ", GLYPH["branch"], f"{mark} {data['duration']:.1f}s{suffix}",
                text_token=status_token, guide_token="guide",
            )
            if failed and detail == "compact":
                err_body = data["error"] if isinstance(data.get("error"), str) else result
                self._emit_error_lines(str(err_body or ""), 4, skip_first=bool(summary))
            elif detail == "verbose":
                body_source = result if result is not None and str(result).strip() else (
                    data.get("error") if isinstance(data.get("error"), str) else ""
                )
                raw_text = str(body_source or "")
                raw_lines = [line for line in raw_text.splitlines() if line.strip()]
                if len(raw_lines) > 1 or (raw_lines and len(raw_lines[0]) > 120):
                    shown, remaining = _result_preview_lines(
                        raw_text, self._tool_preview_lines(), self._terminal_width(),
                    )
                    body_token = "error" if failed else "muted"
                    for preview_line in shown:
                        self._guide_line("      ", GLYPH["mark"], preview_line, text_token=body_token)
                    if remaining:
                        self._guide_line(
                            "      ", GLYPH["mark"], f"… 还有 {remaining} 行，按 Ctrl-O 查看全文",
                            text_token="dim",
                        )
        elif kind == "tool_error":
            key = str(data.get("call_id") or data["tool"])
            start_summary = self._tool_summaries.pop(key, str(data["tool"]))
            err_text = str(data.get("error") or "error")
            first_err = ellipsize(err_text.splitlines()[0] if err_text.splitlines() else err_text, 120)
            detail = self._detail()
            if detail == "minimal" or (detail == "compact" and data["tool"] in _MERGE_READS):
                self._styled_line(
                    f"  {GLYPH['fail']} {start_summary} · {data['duration']:.1f}s · {first_err}",
                    token_ansi("error", theme),
                )
                return
            self._guide_line(
                "    ", GLYPH["branch"], f"{GLYPH['fail']} {data['duration']:.1f}s · {first_err}",
                text_token="error", guide_token="guide",
            )
            extra_cap = self._tool_preview_lines() if detail == "verbose" else 3
            self._emit_error_lines(err_text, extra_cap, skip_first=True)
        elif kind == "activity_done":
            act_mode = self._activity_detail()
            if act_mode == "off":
                return
            category = str(data.get("category") or "")
            if category == "compaction":
                self._guide_line(
                    "  ", GLYPH["dot"],
                    format_compacted_detail(
                        data.get("messages_compacted"),
                        data.get("tokens_before"),
                        data.get("tokens_after"),
                    ),
                    text_token="muted",
                )
            elif category == "memory":
                items = list(data.get("items") or ())
                count = int(data.get("count") or len(items))
                if count:
                    self._guide_line("  ", GLYPH["dot"], f"已更新 {count} 条记忆", text_token="muted")
                    if act_mode == "verbose":
                        for item in items[:5]:
                            self._guide_line("    ", GLYPH["mark"], ellipsize(item, 110), text_token="dim")
                        if len(items) > 5:
                            self._guide_line("    ", GLYPH["mark"], f"… 还有 {len(items) - 5} 条记忆", text_token="dim")
            elif category == "compression":
                parts = ["已压缩工具结果"]
                if data.get("tool_results_compressed"):
                    parts.append(f"{data['tool_results_compressed']} 条")
                orig, comp = data.get("original_size"), data.get("compressed_size")
                if orig is not None and comp is not None:
                    parts.append(f"{orig} → {comp}")
                self._guide_line("  ", GLYPH["dot"], " · ".join(parts), text_token="muted")
            elif act_mode == "verbose":
                if category == "hook":
                    phase = "前置钩子" if data.get("phase") == "pre" else "后置钩子"
                    name = str(data.get("name") or "")
                    dur = data.get("duration")
                    dur_s = f" · {dur:.2f}s" if isinstance(dur, (int, float)) else ""
                    label = f"{phase} {name}{dur_s}" if name else f"{phase}{dur_s}"
                    self._guide_line("  ", GLYPH["dot"], label, text_token="dim")
                elif category == "session_summary":
                    self._guide_line("  ", GLYPH["dot"], "已更新会话摘要", text_token="dim")
                elif category == "custom":
                    msg = str(data.get("message") or "").strip()
                    if msg:
                        self._guide_line("  ", GLYPH["dot"], ellipsize(msg, 140), text_token="dim")
        elif kind == "model_done":
            if self._activity_detail() != "verbose":
                return
            parts = []
            model_name = str(data.get("model") or "").strip()
            parts.append(f"请求 {model_name}" if model_name else "模型请求")
            ttft = data.get("ttft")
            if isinstance(ttft, (int, float)) and ttft > 0:
                parts.append(f"首字 {ttft:.1f}s")
            tok_parts: List[str] = []
            if data.get("input_tokens"):
                tok_parts.append(f"输入 {_fmt_tokens(data['input_tokens'])}")
            if data.get("output_tokens"):
                tok_parts.append(f"输出 {_fmt_tokens(data['output_tokens'])}")
            if data.get("reasoning_tokens"):
                tok_parts.append(f"思考 {_fmt_tokens(data['reasoning_tokens'])}")
            if data.get("cache_read_tokens"):
                tok_parts.append(f"缓存命中 {_fmt_tokens(data['cache_read_tokens'])}")
            if tok_parts:
                parts.append(" / ".join(tok_parts))
            if len(parts) > 1:
                self._guide_line("  ", GLYPH["dot"], " · ".join(parts), text_token="dim")
        elif kind == "citations":
            if self._activity_detail() == "off":
                return
            items = list(data.get("items") or ())
            if not items:
                return
            self._guide_line("  ", GLYPH["dot"], "引用来源", text_token="muted")
            for idx, item in enumerate(items[:10], 1):
                title = str(item.get("title") or "").strip()
                url = str(item.get("url") or "").strip()
                body = f"[{idx}] {title} — {url}" if (title and url) else f"[{idx}] {title or url}"
                self._guide_line("    ", GLYPH["mark"], ellipsize(body, max(32, self._terminal_width() - 8)), text_token="dim")
        elif kind == "error":
            self._styled_line(
                f"  {GLYPH['fail']} {display_message(data.get('message'), data.get('error_type'), data.get('error_id'))}",
                token_ansi("error", theme),
            )
        elif kind == "warning":
            self._styled_line(f"  {GLYPH['dot']} {data['message']}", token_ansi("warning", theme))
        elif kind == "cancelled":
            self._styled_line(f"  {GLYPH['fail']} 已取消", token_ansi("warning", theme))
        elif kind == "rejected":
            self._styled_line(
                f"  {GLYPH['fail']} 已拒绝：{data.get('message') or ''}", token_ansi("warning", theme),
            )

    def preview_approval(self, name: str, args, description: Optional[str] = None,
                         *, allow_session_unsandboxed: bool = False) -> None:
        """审批预览：以通俗中文展示动作、目标与风险摘要，原始详情留给 Ctrl-O 抽屉。"""
        self._flush_reads()
        title, target, risk_lines = format_approval_card(
            name, args, description, allow_session_unsandboxed=allow_session_unsandboxed,
        )
        theme = str(self._theme_name())
        self._styled_line(f"  ? {title}", token_ansi("warning", theme))
        if target:
            self._line(f"  {GLYPH['dot']} 目标：{ellipsize(target, 160)}")
        for line in risk_lines:
            self._line(f"  {GLYPH['dot']} {line}")

    def ask_approval(self, name: str, args, description: Optional[str] = None,
                     allow_always: bool = True, mandatory: bool = False,
                     allow_session_unsandboxed: bool = False) -> bool:
        self.preview_approval(
            name, args, description, allow_session_unsandboxed=allow_session_unsandboxed,
        )
        try:
            return picker.confirm("允许执行？", default=False, theme=str(self._theme_name())) is True
        except (EOFError, KeyboardInterrupt):
            return False

    def emit_partial_warning(self, message: str) -> None:
        self.event("warning", message=message)

    def close(self) -> None:
        self._flush_reads()
        self.status.clear()
        self._close_thinking_stream()
        self._flush_markdown()
        if self.line_open:
            self._write("\n")
            self.line_open = False


class PlainEmitter:
    """非交互正文输出：只把助手回复写到 stdout，工具活动进日志。"""

    interactive_events: bool = False
    supports_approval_prompt: bool = False

    def event(self, kind: str, **data) -> None:
        if kind == "content":
            sys.stdout.write(sanitize(str(data["text"])))
            sys.stdout.flush()
        elif kind == "tool_error":
            logger.warning("tool failed: %s · %s", data["tool"], data.get("error"))
        elif kind == "error":
            logger.error("run error: error_type=%s error_id=%s message=%s",
                         data.get("error_type"), data.get("error_id"), data.get("message"))
            print(display_message(data.get("message"), data.get("error_type"), data.get("error_id")),
                  file=sys.stderr)
        elif kind == "rejected":
            logger.info("已拒绝工具调用：%s", data.get("message") or "")

    def ask_approval(self, name: str, args, description: Optional[str] = None,
                     allow_always: bool = True, mandatory: bool = False) -> bool:
        detail = description.removeprefix(f"{name}：") if isinstance(description, str) else ""
        if detail:
            logger.warning("非交互模式无法确认工具 %s，已拒绝（%s）", name, detail)
        else:
            logger.warning("非交互模式无法确认工具 %s，已拒绝", name)
        return False

    def emit_partial_warning(self, message: str) -> None:
        print(message, file=sys.stderr)

    def close(self) -> None:
        sys.stdout.write("\n")
        sys.stdout.flush()


class JsonEmitter:
    """非交互结构化输出：每行一个事件，末行由调用方补 result。"""

    interactive_events: bool = False
    supports_approval_prompt: bool = False

    def event(self, kind: str, **data) -> None:
        record = {"type": kind}
        for key, value in data.items():
            if key == "tool":
                continue
            if key == "duration":
                record["duration_s"] = round(float(value), 3)
            else:
                record[key] = value
        if "tool" in data:
            record["tool"] = data["tool"]
        print(json.dumps(record, ensure_ascii=False), flush=True)

    def ask_approval(self, name: str, args, description: Optional[str] = None,
                     allow_always: bool = True, mandatory: bool = False) -> bool:
        record = {"type": "confirm_required", "tool": name, "args": args}
        if description:
            record["description"] = description
        print(json.dumps(record, ensure_ascii=False), flush=True)
        return False

    def emit_partial_warning(self, message: str) -> None:
        print(message, file=sys.stderr)

    def close(self) -> None:
        pass


def _emitter_interactive_events(emitter) -> bool:
    """读取 emitter 是否消费交互态细粒度事件；未知自定义 emitter 缺省按交互态兼容。"""
    return bool(getattr(emitter, "interactive_events", True))


def _emitter_supports_approval_prompt(emitter) -> bool:
    """读取 emitter 是否支持交互审批提示；未知自定义 emitter 缺省按支持兼容。"""
    return bool(getattr(emitter, "supports_approval_prompt", True))


def _emit_partial_warning(emitter, message: str) -> None:
    """发送部分输出未确认告警；优先走 adapter 能力方法，缺省按交互态回退。"""
    handler = getattr(emitter, "emit_partial_warning", None)
    if callable(handler):
        handler(message)
    elif _emitter_interactive_events(emitter):
        emitter.event("warning", message=message)
    else:
        print(message, file=sys.stderr)


ALWAYS_ALLOW = "always"  # 审批第三档：本会话不再询问此工具（按工具名，不落盘）
TRUST_UNSANDBOXED_SESSION = "trust_unsandboxed_session"  # 无系统隔离下本会话常规前台命令放行（仅内存）
_DEGRADED_SHELL_REASON = "当前环境无 OS 沙箱（降级模式），命令需逐条确认后直接运行"


def _call_ask_approval(
    emitter,
    name: str,
    args,
    *,
    description: Optional[str] = None,
    allow_always: bool = True,
    mandatory: bool = False,
    allow_session_unsandboxed: bool = False,
):
    """兼容旧自定义 emitter 签名：仅在支持时透传 `allow_session_unsandboxed`。"""
    kwargs: Dict[str, Any] = {
        "description": description,
        "allow_always": allow_always,
        "mandatory": mandatory,
    }
    if allow_session_unsandboxed:
        try:
            params = inspect.signature(emitter.ask_approval).parameters
            if "allow_session_unsandboxed" in params or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
            ):
                kwargs["allow_session_unsandboxed"] = True
        except (TypeError, ValueError):
            pass
    return emitter.ask_approval(name, args, **kwargs)


def _describer_for(agent: Agent, name: str):
    """委派批确认的概览/详情描述器。它由委派装配挂在工具函数上；Agno 的暂停要求不带它，
    所以从装配好的工具上按名取。"""
    for tool in getattr(agent, "tools", None) or ():
        describer = getattr(tool, "batch_describer", None)
        if getattr(tool, "name", None) == name and describer is not None:
            return describer
    return None


def _run_workflow_describer_for(agent: Agent):
    for tool in getattr(agent, "tools", None) or ():
        describer = getattr(tool, "run_describer", None)
        if describer is not None and getattr(tool, "name", None) == RUN_WORKFLOW_TOOL:
            return describer
    return None


def _tool_meta_for(agent: Agent, name: str) -> tuple[Optional[bool], bool]:
    """从装配好的工具读取只读/必问元数据（MCP `readOnlyHint` 与扩展声明）。"""
    for tool in getattr(agent, "tools", None) or ():
        candidates = (
            list(tool.functions.values()) + list(getattr(tool, "async_functions", {}).values())
            if hasattr(tool, "functions")
            else [tool]
        )
        for fn in candidates:
            if getattr(fn, "name", None) == name:
                return get_tool_meta(fn)
    return None, False


def approve_requirements(
    requirements, approved: Set[str], emitter, judge_base=None, judge_mode=None,
    confirm_detail: bool = False, memory: Optional[MemoryHost] = None,
    tool_allows: Optional[Set[str]] = None, delegate_describer=None,
    *,
    approval: str = APPROVAL_ON_REQUEST,
    sandbox_available: bool = True,
    sandbox_policy_obj: Optional[SandboxPolicy] = None,
    tool_meta_lookup=None,
    run_workflow_describer=None,
    work_mode: str = "default",
    run_kind: str = "non_interactive",
    override_scope: Optional[OverrideScope] = None,
    unsandboxed_session_trusted: Optional[Callable[[str, Path], bool]] = None,
    grant_unsandboxed_session: Optional[Callable[[str, Path], bool]] = None,
) -> None:
    """逐个处理暂停的要求；拒绝只废掉该次调用，本轮继续。

    按权限轴（`SandboxPolicy`）× 交互偏好轴（`ApprovalPolicy`）正交判定：
    - `allow`：自动放行；
    - `deny`：拒绝该次调用并把理由回填模型，本轮继续（非交互、子代理与静默档都无审批通道）；
    - `confirm`：询问用户，批准后对越界写/提权/降级命令颁发单次覆盖令牌。
    """

    supports_approval_prompt = _emitter_supports_approval_prompt(emitter)

    def ask(
        name,
        args,
        description=None,
        allow_always=True,
        mandatory=False,
        *,
        allow_session_unsandboxed=False,
    ):
        if not supports_approval_prompt:
            _call_ask_approval(
                emitter, name, args, description=description, allow_always=False, mandatory=True,
            )
            return False
        choice = _call_ask_approval(
            emitter,
            name,
            args,
            description=description,
            allow_always=allow_always,
            mandatory=mandatory,
            allow_session_unsandboxed=allow_session_unsandboxed,
        )
        if not choice:
            return False
        if choice == TRUST_UNSANDBOXED_SESSION:
            return TRUST_UNSANDBOXED_SESSION if allow_session_unsandboxed else False
        if choice == ALWAYS_ALLOW and allow_always and tool_allows is not None:
            tool_allows.add(name)
        return True

    def record_deny(name, args, reason: str) -> None:
        if not supports_approval_prompt:
            emitter.ask_approval(
                name, args, description=f"{name}：{reason}", allow_always=False, mandatory=True,
            )

    effective_base = Path(judge_base) if judge_base is not None else Path.cwd()

    for requirement in requirements:
        tool = getattr(requirement, "tool_execution", None)
        if (getattr(requirement, "confirmation", None) is not None
                or getattr(tool, "confirmed", None) is not None):
            continue
        name = getattr(tool, "tool_name", "tool")
        args = getattr(tool, "tool_args", None)
        key = signature(name, args)

        def settle(approved_flag: bool, reason: str = "用户拒绝") -> bool:
            try:
                if approved_flag:
                    requirement.confirm()
                else:
                    requirement.reject(reason)
                return True
            except ValueError as exc:
                logger.info("跳过已决议的审批要求：%s", exc)
                return False

        def reject(reason: str = "用户拒绝") -> None:
            """用户拒绝了这次调用：拒绝该要求、回填模型，并在界面留一行提示。"""
            settle(False, reason)
            emitter.event("rejected", message=f"{name}：{reason}")

        if name in (SAVE_TOOL, SAVE_WORKFLOW_TOOL):
            if name == SAVE_WORKFLOW_TOOL:
                grants = workflow_save_approvals.get()
                definition = args.get("definition") if isinstance(args, dict) else None
                legacy = False
                description = (
                    describe_save_workflow(definition, detail=confirm_detail)
                    if isinstance(definition, dict) else None
                )
            else:
                grants = save_approvals.get()
                definition = args.get("definition") if isinstance(args, dict) else None
                defs = definition.get("definitions") if isinstance(definition, dict) else None
                legacy = isinstance(defs, dict) and any(
                    isinstance(spec, dict) and spec.get("kind") == "workflow"
                    for spec in defs.values()
                )
                description = describe_save(definition, detail=confirm_detail) if isinstance(definition, dict) else None
            if legacy:
                reject("旧 Workflow 委派包不再支持；请改用独立 Workflow 资产")
                continue
            if (
                grants is not None
                and approval != APPROVAL_NEVER
                and ask(name, args, description=description, allow_always=False, mandatory=True)
            ):
                if settle(True):
                    grants[key] = grants.get(key, 0) + 1
            else:
                reject()
            continue
        def deny_req(reason: str) -> None:
            record_deny(name, args, reason)
            settle(False, reason)

        if name in (DELEGATE_TOOL, RUN_WORKFLOW_TOOL):
            verdict, reason = judge(
                name, args, effective_base, judge_mode or MODE_READ,
                approval=approval, sandbox_available=sandbox_available, policy=sandbox_policy_obj,
            )
            if verdict == JUDGE_ALLOW:
                settle(True)
                continue
            if verdict == JUDGE_DENY:
                deny_req(reason or "策略拒绝")
                continue
            describer = (
                delegate_describer if name == DELEGATE_TOOL
                else run_workflow_describer
            )
            description = describer(args, confirm_detail) if describer else None
            if ask(name, args, description=description, allow_always=False):
                settle(True)
            else:
                reject()
            continue
        if name in ALWAYS_ASK_TOOLS:
            if approval == APPROVAL_NEVER:
                deny_req("修改用户配置或安装可执行扩展")
                continue
            if ask(name, args, allow_always=False, mandatory=True):
                settle(True)
            else:
                reject()
            continue
        confirm_names = (
            memory.confirm_tool_names()
            if memory is not None
            else MemoryHost.registered_confirm_names()
        )
        if name in confirm_names:
            if approval == APPROVAL_NEVER:
                deny_req("外置记忆工具需要确认")
                continue
            if approval == APPROVAL_ON_REQUEST and (key in approved or (tool_allows is not None and name in tool_allows)):
                settle(True)
                continue
            if ask(name, args):
                approved.add(key)
                settle(True)
            else:
                reject()
            continue
        if judge_mode is not None:
            read_only_tool, always_ask = tool_meta_lookup(name) if tool_meta_lookup else (None, False)
            if name in JUDGED_TOOLS or read_only_tool is not None or always_ask or name.startswith("mcp_"):
                verdict, reason = judge(
                    name, args, effective_base, judge_mode,
                    approval=approval,
                    sandbox_available=sandbox_available,
                    policy=sandbox_policy_obj,
                    read_only_tool=read_only_tool,
                    always_ask=always_ask,
                )
                if verdict == JUDGE_DENY or (verdict != JUDGE_ALLOW and not supports_approval_prompt):
                    deny_req(reason or "策略拒绝")
                    continue
                if verdict == JUDGE_ALLOW:
                    settle(True)
                    continue
                desc = f"{name}：{reason}"
                is_bg = bool(args.get("background")) if isinstance(args, dict) else False
                is_esc = bool(args.get("escalate")) if isinstance(args, dict) else False
                if name in SHELL_TOOLS and is_esc:
                    desc = f"{name}（提权 · 本次将在沙箱外执行）：{reason}"
                elif name in SHELL_TOOLS and judge_mode != MODE_FULL and not sandbox_available:
                    desc = f"{name}（无沙箱降级 · 本次将直接运行）：{reason}"
                is_degraded_shell = (
                    name in SHELL_TOOLS
                    and not is_bg
                    and not is_esc
                    and judge_mode == MODE_WRITE
                    and approval == APPROVAL_ON_REQUEST
                    and not sandbox_available
                    and reason == _DEGRADED_SHELL_REASON
                )
                eligible_unsandboxed = (
                    is_degraded_shell
                    and supports_approval_prompt
                    and run_kind == "main_interactive"
                    and work_mode == "default"
                    and override_scope is not None
                    and callable(grant_unsandboxed_session)
                )
                if (
                    eligible_unsandboxed
                    and callable(unsandboxed_session_trusted)
                    and unsandboxed_session_trusted(override_scope.session_id, effective_base)
                    and grant_degraded_override(name, args, effective_base, override_scope)
                ):
                    settle(True)
                    continue
                choice = ask(
                    name,
                    args,
                    description=desc,
                    allow_always=False,
                    mandatory=True,
                    allow_session_unsandboxed=eligible_unsandboxed,
                )
                if choice == TRUST_UNSANDBOXED_SESSION:
                    if (
                        eligible_unsandboxed
                        and grant_unsandboxed_session(override_scope.session_id, effective_base)
                        and grant_degraded_override(name, args, effective_base, override_scope)
                    ):
                        settle(True)
                    else:
                        reject("无隔离会话放行条件不满足，已拒绝执行")
                elif choice:
                    if name in JUDGED_TOOLS:
                        grant_override(override_key(name, args, effective_base))
                    settle(True)
                else:
                    reject()
                continue
        if approval == APPROVAL_NEVER:
            deny_req("需要用户确认")
            continue
        if approval == APPROVAL_ON_REQUEST:
            if key in approved:
                settle(True)
                continue
            if tool_allows is not None and name in tool_allows:
                approved.add(key)
                settle(True)
                continue
        if ask(name, args, allow_always=(approval == APPROVAL_ON_REQUEST)):
            if approval == APPROVAL_ON_REQUEST:
                approved.add(key)
            settle(True)
        else:
            reject()


def _build_run_metadata(
    channel: str = "",
    attribution: Optional[Dict[str, Any]] = None,
    *,
    delegation_delivery: bool = False,
    background_wake: bool = False,
) -> Optional[Dict[str, Any]]:
    """统一构造正常轮次与 `/edit`、`/redo` 共用的渠道归因 metadata。"""
    metadata: Dict[str, Any] = {}
    if isinstance(attribution, dict):
        if attribution.get("channel"):
            metadata["channel"] = attribution["channel"]
        if isinstance(attribution.get("role_channels"), dict):
            metadata["role_channels"] = dict(attribution["role_channels"])
        if isinstance(attribution.get("model_channels"), dict):
            metadata["model_channels"] = dict(attribution["model_channels"])
    if "channel" not in metadata and channel:
        metadata["channel"] = channel
    if delegation_delivery:
        metadata["aaa_delegation_delivery"] = True
    if background_wake:
        metadata["aaa_background_wake"] = True
    return metadata or None


def stream_run(
    agent: Agent,
    text: str,
    session_id: str,
    approved: Optional[Set[str]] = None,
    emitter=None,
    user_id: Optional[str] = None,
    judge_base=None,
    judge_mode=None,
    confirm_detail: bool = False,
    channel: str = "",
    attribution: Optional[Dict[str, Any]] = None,
    handle: Optional[Dict] = None,
    images: Optional[List] = None,
    memory: Optional[MemoryHost] = None,
    tool_allows: Optional[Set[str]] = None,
    delegation_results: Optional[list[dict]] = None,
    background_wake: bool = False,
    approval: str = APPROVAL_ON_REQUEST,
    sandbox_available: bool = True,
    sandbox_policy_obj: Optional[SandboxPolicy] = None,
    on_usage: Optional[Callable[[tuple, Optional[str]], None]] = None,
    continue_run_id: Optional[str] = None,
    work_mode: str = "default",
    run_kind: str = "non_interactive",
    override_scope: Optional[OverrideScope] = None,
    unsandboxed_session_trusted: Optional[Callable[[str, Path], bool]] = None,
    grant_unsandboxed_session: Optional[Callable[[str, Path], bool]] = None,
) -> Dict:
    """流式执行一轮；处理 Agno HITL 暂停并在批准后继续。

    `continue_run_id` 非空时通过 Agno 原生 `continue_run` 从同一 run 继续（错误恢复），
    不新起一轮重放已执行工具。
    """
    render = emitter or HumanEmitter()
    approved = approved if approved is not None else set()
    context = {}
    if delegation_results:
        safe_results = json.dumps(delegation_results, ensure_ascii=False).replace("<", "\\u003c").replace(">", "\\u003e")
        context = {"dependencies": {"aaa_delegation_results": safe_results}, "add_dependencies_to_context": True}
    metadata = _build_run_metadata(
        channel, attribution,
        delegation_delivery=bool(delegation_results),
        background_wake=background_wake,
    )
    if memory is not None:
        user_id = user_id or memory.user_id
    start_events = (
        (lambda: agent.continue_run(
            run_id=continue_run_id, session_id=session_id, user_id=user_id,
            stream=True, stream_events=True, metadata=metadata,
        ))
        if continue_run_id else
        (lambda: agent.run(
            text, session_id=session_id, user_id=user_id, stream=True, stream_events=True,
            metadata=metadata, images=images, **context,
        ))
    )
    return _drain(
        agent,
        start_events,
        session_id, approved, render, user_id, judge_base, judge_mode, confirm_detail, handle,
        metadata=metadata,
        memory=memory,
        tool_allows=tool_allows,
        approval=approval,
        sandbox_available=sandbox_available,
        sandbox_policy_obj=sandbox_policy_obj,
        on_usage=on_usage,
        work_mode=work_mode,
        run_kind=run_kind,
        override_scope=override_scope,
        unsandboxed_session_trusted=unsandboxed_session_trusted,
        grant_unsandboxed_session=grant_unsandboxed_session,
    )


def _edit_boundary(agent: Agent, run_id: str) -> Optional[int]:
    """`/edit` 的截断点：该 run 最后一条用户消息的下标，旧回答不进入新上下文。"""
    db = getattr(agent, "db", None)
    if db is None:
        return None
    try:
        run = db.get_run(run_id)
    except Exception:
        logger.exception("loading edit target failed")
        return None
    messages = getattr(run, "messages", None) or []
    for index in range(len(messages) - 1, -1, -1):
        if getattr(messages[index], "role", None) == "user":
            return index
    logger.warning("edit target has no user message; appending instead of replacing")
    return None


def stream_continue(
    agent: Agent,
    session_id: str,
    run_id: str,
    *,
    input: Optional[str] = None,
    fork: bool = False,
    regenerate: bool = False,
    approved: Optional[Set[str]] = None,
    emitter=None,
    user_id: Optional[str] = None,
    judge_base=None,
    judge_mode=None,
    confirm_detail: bool = False,
    channel: str = "",
    attribution: Optional[Dict[str, Any]] = None,
    handle: Optional[Dict] = None,
    memory: Optional[MemoryHost] = None,
    tool_allows: Optional[Set[str]] = None,
    approval: str = APPROVAL_ON_REQUEST,
    sandbox_available: bool = True,
    sandbox_policy_obj: Optional[SandboxPolicy] = None,
    on_usage: Optional[Callable[[tuple, Optional[str]], None]] = None,
    work_mode: str = "default",
    run_kind: str = "non_interactive",
    override_scope: Optional[OverrideScope] = None,
    unsandboxed_session_trusted: Optional[Callable[[str, Path], bool]] = None,
    grant_unsandboxed_session: Optional[Callable[[str, Path], bool]] = None,
) -> Dict:
    """从某个既有 run 分叉/重生成：`/edit`（fork+新文本）与 `/redo`（regenerate）共用。

    fork 且带新文本时，从原 run 最后一条用户消息处截断再追加，旧回答不进入新上下文；
    regenerate=True 由 Agno 自行推导重建边界。
    """
    render = emitter or HumanEmitter()
    approved = approved if approved is not None else set()
    if memory is not None:
        user_id = user_id or memory.user_id
    metadata = _build_run_metadata(channel, attribution)
    continue_from = _edit_boundary(agent, run_id) if fork and input else None
    return _drain(
        agent,
        lambda: agent.continue_run(
            run_id=run_id,
            input=input,
            fork=fork,
            regenerate=regenerate,
            session_id=session_id,
            user_id=user_id,
            stream=True,
            stream_events=True,
            **({"metadata": metadata} if metadata is not None else {}),
            **({"continue_from": continue_from} if continue_from is not None else {}),
        ),
        session_id, approved, render, user_id, judge_base, judge_mode, confirm_detail, handle,
        metadata=metadata,
        memory=memory,
        tool_allows=tool_allows,
        approval=approval,
        sandbox_available=sandbox_available,
        sandbox_policy_obj=sandbox_policy_obj,
        on_usage=on_usage,
        work_mode=work_mode,
        run_kind=run_kind,
        override_scope=override_scope,
        unsandboxed_session_trusted=unsandboxed_session_trusted,
        grant_unsandboxed_session=grant_unsandboxed_session,
    )


class _RunContextScopes:
    """一轮运行期间 ContextVar 作用域的统一守卫，异常退出时全部复位。"""

    def __init__(
        self,
        *,
        session_id: str,
        user_id: Optional[str],
        memory: Optional[MemoryHost] = None,
        cancel_scope=None,
        override_scope: Optional[OverrideScope] = None,
    ) -> None:
        self._session_id = session_id
        self._user_id = user_id
        self._memory = memory
        self._cancel_scope = cancel_scope
        self._override_scope = override_scope
        self._save_token = None
        self._workflow_save_token = None
        self._override_token = None
        self._degraded_token = None
        self._override_scope_token = None
        self._parent_token = None
        self._owner_token = None
        self._scope_token = None
        self._memory_run_token = None

    def __enter__(self) -> "_RunContextScopes":
        try:
            self._save_token = save_approvals.set({})
            self._workflow_save_token = workflow_save_approvals.set({})
            self._override_token = approved_overrides.set({})
            self._degraded_token = degraded_overrides.set({})
            self._override_scope_token = active_override_scope.set(self._override_scope)
            self._parent_token = parent_run_id.set(None)
            self._owner_token = batch_owner.set((self._user_id or "", self._session_id))
            if self._cancel_scope is not None:
                self._scope_token = set_cancel_scope(self._cancel_scope)
        except BaseException:
            self._reset()
            raise
        return self

    def bind_run_id(self, run_id: Optional[str], *, continued: bool = False) -> None:
        if run_id is not None:
            parent_run_id.set(run_id)
        if continued and self._memory is not None and self._memory_run_token is None:
            # Agno 分叉的工具上下文可能还带原 run id；事件给出实际执行的 id。
            self._memory_run_token = self._memory.continued_run_id.set(run_id)

    def _reset(self) -> None:
        if self._memory is not None and self._memory_run_token is not None:
            self._memory.continued_run_id.reset(self._memory_run_token)
            self._memory_run_token = None
        if self._scope_token is not None:
            reset_cancel_scope(self._scope_token)
            self._scope_token = None
        if self._owner_token is not None:
            batch_owner.reset(self._owner_token)
            self._owner_token = None
        if self._parent_token is not None:
            parent_run_id.reset(self._parent_token)
            self._parent_token = None
        if self._override_scope_token is not None:
            active_override_scope.reset(self._override_scope_token)
            self._override_scope_token = None
        if self._degraded_token is not None:
            degraded_overrides.reset(self._degraded_token)
            self._degraded_token = None
        if self._override_token is not None:
            approved_overrides.reset(self._override_token)
            self._override_token = None
        if self._workflow_save_token is not None:
            workflow_save_approvals.reset(self._workflow_save_token)
            self._workflow_save_token = None
        if self._save_token is not None:
            save_approvals.reset(self._save_token)
            self._save_token = None

    def __exit__(self, exc_type, exc, tb) -> None:
        self._reset()


class _EventStreamReducer:
    """将 Agno 事件流归约为 emitter 事件、工具日志、推理块、引用与用量汇总。"""

    def __init__(
        self,
        render,
        *,
        primary_model: Optional[str] = None,
        on_usage: Optional[Callable[[tuple, Optional[str]], None]] = None,
    ) -> None:
        self.render = render
        self.interactive_render = _emitter_interactive_events(render)
        self.primary_model = primary_model
        self.on_usage = on_usage
        self.tool_start: Dict[str, float] = {}
        self.hook_start: Dict[tuple, float] = {}
        self.tool_log: List[dict] = []
        self.tool_log_entries: Dict[str, dict] = {}
        self.summary: Dict[str, Any] = {"error_type": None, "error_id": None}
        self.pieces: List[str] = []
        self.completed = False
        self._fallback_notified: Optional[str] = None
        self._model_req_started: Optional[float] = None
        self._reasoning_active = False
        self._reasoning_started: Optional[float] = None
        self._reasoning_buf: List[str] = []
        self._reasoning_redacted = False
        self._citations_seen: List[Dict[str, str]] = []
        self._citations_keys: Set[tuple] = set()

    def _collect_citations(self, raw_citations) -> None:
        if not self.interactive_render or raw_citations is None:
            return
        for item in _extract_citations(raw_citations):
            dedup = (item.get("title", ""), item.get("url", ""))
            if dedup not in self._citations_keys:
                self._citations_keys.add(dedup)
                self._citations_seen.append(item)

    def _open_reasoning(self) -> None:
        self._reasoning_active = True
        self._reasoning_started = time.monotonic()
        self._reasoning_buf.clear()
        self._reasoning_redacted = False
        self.render.event("reasoning_start")

    def _emit_reasoning_chunk(self, chunk: str = "", *, redacted: bool = False) -> None:
        if not self.interactive_render:
            return
        if not self._reasoning_active:
            self._open_reasoning()
        if redacted:
            self._reasoning_redacted = True
            self.render.event("reasoning_delta", text="", redacted=True)
        elif chunk:
            self._reasoning_buf.append(chunk)
            self.render.event("reasoning_delta", text=chunk, redacted=False)

    def close_reasoning(self) -> None:
        if not self._reasoning_active:
            return
        duration = (
            max(0.0, time.monotonic() - self._reasoning_started)
            if self._reasoning_started is not None
            else 0.0
        )
        text = "".join(self._reasoning_buf)
        if self.interactive_render:
            self.render.event(
                "reasoning_done",
                text=text,
                duration=duration,
                redacted=self._reasoning_redacted and not text.strip(),
            )
        self._reasoning_active = False
        self._reasoning_started = None
        self._reasoning_buf.clear()
        self._reasoning_redacted = False

    def _handle_model_start(self, event) -> None:
        self.close_reasoning()
        self._model_req_started = time.monotonic()
        req_model = getattr(event, "model", None)
        req_provider = getattr(event, "model_provider", None)
        if (
            self.interactive_render
            and self.primary_model
            and req_model
            and req_model != self.primary_model
            and req_model != self._fallback_notified
        ):
            self._fallback_notified = req_model
            self.render.event(
                "model_fallback",
                primary=self.primary_model,
                model=req_model,
                provider=req_provider,
            )
        if self.interactive_render:
            self.render.event("model_start", model=req_model, provider=req_provider)
        else:
            self.render.event("model_start")

    def _handle_content(self, event) -> None:
        if getattr(event, "reasoning_content", None):
            raw_reasoning = str(event.reasoning_content)
            if _looks_redacted_blob(raw_reasoning):
                self._emit_reasoning_chunk("", redacted=True)
            else:
                self._emit_reasoning_chunk(raw_reasoning)
        if getattr(event, "redacted_reasoning_content", None):
            self._emit_reasoning_chunk("", redacted=True)
        if getattr(event, "citations", None):
            self._collect_citations(event.citations)
        if event.content:
            self.close_reasoning()
            self.pieces.append(str(event.content))
            self.render.event("content", text=str(event.content))
        if self.interactive_render and getattr(event, "image", None) is not None:
            self.render.event("media_images", images=[event.image])

    def _handle_tool_event(self, event, on_tool_boundary: Optional[Callable[[], None]]) -> None:
        self.close_reasoning()
        if on_tool_boundary is not None:
            on_tool_boundary()
        tool = event.tool
        name = getattr(tool, "tool_name", None) or "tool"
        call_id = getattr(tool, "tool_call_id", None)
        key = call_id or name
        private = {} if not self.interactive_render else {"call_id": call_id}
        if isinstance(event, agent_events.ToolCallStartedEvent):
            self.tool_start[key] = time.monotonic()
            entry = {
                "tool": name,
                "args": getattr(tool, "tool_args", None),
                "result": None,
                "error": None,
            }
            self.tool_log.append(entry)
            self.tool_log_entries[key] = entry
            self.render.event("tool_start", tool=name, args=getattr(tool, "tool_args", None), **private)
        elif isinstance(event, agent_events.ToolCallErrorEvent):
            result_value = getattr(tool, "result", None)
            entry = self.tool_log_entries.get(key)
            if entry is not None:
                entry["error"] = str(event.error or getattr(tool, "tool_call_error", None) or "工具出错")
                entry["result"] = result_value
            if private:
                private["result"] = result_value
            self.render.event(
                "tool_error",
                tool=name,
                duration=_tool_duration(tool, self.tool_start.pop(key, None)),
                error=event.error,
                **private,
            )
        else:
            result_value = getattr(tool, "result", None)
            if result_value is None:
                result_value = getattr(event, "content", None)
            entry = self.tool_log_entries.get(key)
            if entry is not None:
                entry["result"] = result_value
                error_value = getattr(tool, "tool_call_error", None)
                if error_value:
                    entry["error"] = str(error_value)
            if private:
                private["result"] = result_value
                result = private["result"]
                private["error"] = getattr(tool, "tool_call_error", None) or (
                    result if isinstance(result, str) and name in _FILE_TOOLS
                    and result.startswith("Error") else None
                )
                if getattr(event, "images", None):
                    private["images"] = event.images
            self.render.event(
                "tool_done",
                tool=name,
                duration=_tool_duration(tool, self.tool_start.pop(key, None)),
                **private,
            )
            if name == WAIT_TOOL:
                batch_note = _batch_change_note(
                    getattr(tool, "result", None) or getattr(event, "content", None)
                )
                if batch_note:
                    self.render.event("warning", message=batch_note)

    def _handle_model_completed(self, event) -> None:
        self.close_reasoning()
        if self.interactive_render and getattr(event, "reasoning_tokens", None):
            self.render.event("reasoning_tokens", tokens=event.reasoning_tokens)
        if getattr(event, "input_tokens", None):
            self.summary["context_tokens"] = event.input_tokens
        if self.on_usage is not None:
            # 状态条按请求累计用量与花费；回调出问题不能影响这一轮运行。
            try:
                self.on_usage(
                    tuple(
                        getattr(event, name, 0) or 0
                        for name in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")
                    ),
                    getattr(event, "model_provider", None),
                )
            except Exception:
                logger.exception("usage callback failed")
        if self.interactive_render:
            elapsed = time.monotonic() - self._model_req_started if self._model_req_started is not None else None
            self.render.event(
                "model_done",
                model=getattr(event, "model", None),
                provider=getattr(event, "model_provider", None),
                input_tokens=getattr(event, "input_tokens", None),
                output_tokens=getattr(event, "output_tokens", None),
                total_tokens=getattr(event, "total_tokens", None),
                reasoning_tokens=getattr(event, "reasoning_tokens", None),
                cache_read_tokens=getattr(event, "cache_read_tokens", None),
                cache_write_tokens=getattr(event, "cache_write_tokens", None),
                ttft=getattr(event, "time_to_first_token", None),
                duration=elapsed,
            )

    def _handle_activity_event(self, event) -> bool:
        if isinstance(event, agent_events.CompactionStartedEvent):
            self.close_reasoning()
            if self.interactive_render:
                self.render.event("activity_start", category="compaction", label=ACTIVITY_LABELS["compaction"])
            return True
        if isinstance(event, agent_events.CompactionCompletedEvent):
            if self.interactive_render:
                self.render.event(
                    "activity_done",
                    category="compaction",
                    messages_compacted=getattr(event, "messages_compacted", None),
                    tokens_before=getattr(event, "tokens_before", None),
                    tokens_after=getattr(event, "tokens_after", None),
                    archived=getattr(event, "archived", None),
                )
            return True
        if isinstance(event, agent_events.MemoryUpdateStartedEvent):
            self.close_reasoning()
            if self.interactive_render:
                self.render.event("activity_start", category="memory", label=ACTIVITY_LABELS["memory"])
            return True
        if isinstance(event, agent_events.MemoryUpdateCompletedEvent):
            if self.interactive_render:
                memories = getattr(event, "memories", None) or []
                self.render.event(
                    "activity_done",
                    category="memory",
                    count=len(memories),
                    items=_extract_memory_items(memories),
                )
            return True
        if isinstance(event, agent_events.PreHookStartedEvent):
            if self.interactive_render:
                name = str(getattr(event, "pre_hook_name", None) or "")
                self.hook_start[("pre", name)] = time.monotonic()
                self.render.event(
                    "activity_start", category="hook", phase="pre", name=name,
                    label=f"前置钩子 {name}…" if name else "前置钩子…",
                )
            return True
        if isinstance(event, agent_events.PreHookCompletedEvent):
            if self.interactive_render:
                name = str(getattr(event, "pre_hook_name", None) or "")
                started = self.hook_start.pop(("pre", name), None)
                dur = time.monotonic() - started if started is not None else None
                self.render.event("activity_done", category="hook", phase="pre", name=name, duration=dur)
            return True
        if isinstance(event, agent_events.PostHookStartedEvent):
            self.close_reasoning()
            if self.interactive_render:
                name = str(getattr(event, "post_hook_name", None) or "")
                self.hook_start[("post", name)] = time.monotonic()
                self.render.event(
                    "activity_start", category="hook", phase="post", name=name,
                    label=f"后置钩子 {name}…" if name else "后置钩子…",
                )
            return True
        if isinstance(event, agent_events.PostHookCompletedEvent):
            if self.interactive_render:
                name = str(getattr(event, "post_hook_name", None) or "")
                started = self.hook_start.pop(("post", name), None)
                dur = time.monotonic() - started if started is not None else None
                self.render.event("activity_done", category="hook", phase="post", name=name, duration=dur)
            return True
        if isinstance(event, agent_events.CompressionStartedEvent):
            if self.interactive_render:
                self.render.event("activity_start", category="compression", label=ACTIVITY_LABELS["compression"])
            return True
        if isinstance(event, agent_events.CompressionCompletedEvent):
            if self.interactive_render:
                self.render.event(
                    "activity_done",
                    category="compression",
                    tool_results_compressed=getattr(event, "tool_results_compressed", None),
                    original_size=getattr(event, "original_size", None),
                    compressed_size=getattr(event, "compressed_size", None),
                )
            return True
        if isinstance(event, agent_events.SessionSummaryStartedEvent):
            if self.interactive_render:
                self.render.event(
                    "activity_start", category="session_summary", label=ACTIVITY_LABELS["session_summary"],
                )
            return True
        if isinstance(event, agent_events.SessionSummaryCompletedEvent):
            if self.interactive_render:
                self.render.event("activity_done", category="session_summary")
            return True
        if isinstance(event, agent_events.CustomEvent):
            if self.interactive_render:
                msg = (
                    getattr(event, "message", None)
                    or getattr(event, "label", None)
                    or getattr(event, "content", None)
                )
                if msg:
                    self.render.event("activity_done", category="custom", message=str(msg))
            return True
        return False

    def _handle_run_completed(self, event) -> None:
        self.close_reasoning()
        if getattr(event, "citations", None):
            self._collect_citations(event.citations)
        if self.interactive_render and self._citations_seen:
            self.render.event("citations", items=list(self._citations_seen))
            self._citations_seen.clear()
            self._citations_keys.clear()
        if self.interactive_render and getattr(event, "images", None):
            self.render.event("media_images", images=event.images)
        if not self.summary.get("cancelled"):
            self.completed = True
        metrics = getattr(event, "metrics", None)
        if metrics is not None:
            self.summary["tokens"] = getattr(metrics, "total_tokens", 0) or 0
            self.summary["duration"] = getattr(metrics, "duration", 0) or 0
            usage = _usage_of(metrics)
            if usage is not None:
                self.summary["usage"] = usage

    def _handle_run_error(self, event) -> None:
        self.close_reasoning()
        error_type, error_id = identify_event(event)
        logger.error("run error: error_type=%s error_id=%s message=%s",
                     error_type, error_id, event.content or "run error")
        self.summary["error"] = True
        self.summary["error_type"] = error_type
        self.summary["error_id"] = error_id
        self.render.event("error", message=event.content, error_type=error_type, error_id=error_id)

    def _handle_run_cancelled(self) -> None:
        self.close_reasoning()
        logger.warning("run cancelled")
        self.summary["cancelled"] = True
        self.render.event("cancelled")

    def consume(self, event, *, on_tool_boundary: Optional[Callable[[], None]] = None):
        """消费单条 Agno 事件；遇到 RunPausedEvent 返回暂停事件，其余返回 None。"""
        if isinstance(event, agent_events.ModelRequestStartedEvent):
            self._handle_model_start(event)
        elif isinstance(event, agent_events.ReasoningStartedEvent):
            if self.interactive_render and not self._reasoning_active:
                self._open_reasoning()
        elif isinstance(event, agent_events.ReasoningContentDeltaEvent):
            if getattr(event, "reasoning_content", None):
                self._emit_reasoning_chunk(str(event.reasoning_content))
        elif isinstance(event, agent_events.ReasoningStepEvent):
            delta = _extract_reasoning_step_delta(
                getattr(event, "content", None),
                getattr(event, "reasoning_content", ""),
                "".join(self._reasoning_buf),
            )
            if delta:
                self._emit_reasoning_chunk(delta)
        elif isinstance(event, agent_events.ReasoningCompletedEvent):
            self.close_reasoning()
        elif isinstance(event, agent_events.RunContentEvent):
            self._handle_content(event)
        elif isinstance(event, (
            agent_events.ToolCallStartedEvent,
            agent_events.ToolCallCompletedEvent,
            agent_events.ToolCallErrorEvent,
        )) and event.tool:
            self._handle_tool_event(event, on_tool_boundary)
        elif isinstance(event, agent_events.ModelRequestCompletedEvent):
            self._handle_model_completed(event)
        elif self._handle_activity_event(event):
            pass
        elif isinstance(event, agent_events.RunPausedEvent):
            self.close_reasoning()
            return event
        elif isinstance(event, agent_events.RunCompletedEvent):
            self._handle_run_completed(event)
        elif isinstance(event, agent_events.RunErrorEvent):
            self._handle_run_error(event)
        elif isinstance(event, agent_events.RunCancelledEvent):
            self._handle_run_cancelled()
        return None

    def finalize(self, run_id: Optional[str]) -> Dict:
        self.summary["content"] = "".join(self.pieces)
        self.summary["tool_log"] = self.tool_log
        if run_id:
            self.summary["run_id"] = run_id
        return self.summary


def _drain(
    agent: Agent,
    start_events,
    session_id: str,
    approved: Set[str],
    render,
    user_id: Optional[str],
    judge_base,
    judge_mode,
    confirm_detail: bool,
    handle: Optional[Dict],
    metadata: Optional[Dict] = None,
    memory: Optional[MemoryHost] = None,
    tool_allows: Optional[Set[str]] = None,
    approval: str = APPROVAL_ON_REQUEST,
    sandbox_available: bool = True,
    sandbox_policy_obj: Optional[SandboxPolicy] = None,
    on_usage: Optional[Callable[[tuple, Optional[str]], None]] = None,
    work_mode: str = "default",
    run_kind: str = "non_interactive",
    override_scope: Optional[OverrideScope] = None,
    unsandboxed_session_trusted: Optional[Callable[[str, Path], bool]] = None,
    grant_unsandboxed_session: Optional[Callable[[str, Path], bool]] = None,
) -> Dict:
    """消费 Agno 事件；取消仅在收到原生取消事件后确认。"""
    reducer = _EventStreamReducer(
        render,
        primary_model=getattr(getattr(agent, "model", None), "id", None),
        on_usage=on_usage,
    )
    summary = reducer.summary
    run_id: Optional[str] = None
    # 旧事件流留着不关：它的收尾清理会清掉本 run 的取消标志。保持引用到本轮结束，
    # 免得下面覆盖引用时生成器就被回收，在打取消标志之后才触发清理。
    retired_events: list = []
    cancel_scope = handle.get("cancel_scope") if handle is not None else None

    def _abort_scope() -> None:
        scope = handle.get("cancel_scope") if handle is not None else None
        if scope is not None:
            try:
                scope.abort()
            except Exception:
                logger.exception("aborting model cancel scope failed")

    def _trigger_gentle_cancel() -> None:
        if handle is not None and handle.get("cancel_requested") and not handle.get("cancel_native"):
            # 温和插话的打断点：当前工具结束、或模型要发起新工具时，才请求原生取消。
            handle["cancel_native"] = True
            _abort_scope()
            agent.cancel_run(run_id=run_id)

    try:
        with _RunContextScopes(
            session_id=session_id,
            user_id=user_id,
            memory=memory,
            cancel_scope=cancel_scope,
            override_scope=override_scope,
        ) as scopes:
            try:
                events = start_events()
                while True:
                    paused = None
                    for event in events:
                        if run_id is None:
                            run_id = getattr(event, "run_id", None)
                            scopes.bind_run_id(
                                run_id,
                                continued=isinstance(event, agent_events.RunContinuedEvent),
                            )
                            if run_id is not None and handle is not None:
                                # 供 REPL 的打断直调 cancel_run；温和插话等工具边界。
                                handle["run_id"] = run_id
                                if (
                                    handle.get("cancel_requested")
                                    and not handle.get("cancel_gentle")
                                    and not handle.get("cancel_native")
                                ):
                                    _abort_scope()
                                    agent.cancel_run(run_id=run_id)
                                    handle["cancel_native"] = True
                        paused = reducer.consume(event, on_tool_boundary=_trigger_gentle_cancel)
                        if paused is not None:
                            break

                    if paused is None:
                        reducer.close_reasoning()
                        break

                    if handle is not None and handle.get("cancel_requested") and not handle.get("cancel_native"):
                        # 审批暂停点没有正在执行的工具，温和插话在此直接升级为原生取消。
                        handle["cancel_native"] = True
                        _abort_scope()
                        agent.cancel_run(run_id=run_id)
                    if handle is not None and handle.get("cancel_requested"):
                        summary["error"] = True
                        render.event(
                            "error",
                            message="运行在审批时暂停；已请求取消，但尚未确认取消完成",
                            error_type=None,
                            error_id=None,
                        )
                        break

                    # 旧事件流留着不关：它的收尾清理会清掉本 run 的取消标志。保持引用到本轮结束，
                    # 免得下面覆盖引用时生成器就被回收，在打取消标志之后才触发清理。
                    retired_events.append(events)

                    requirements = paused.requirements or []
                    approve_requirements(
                        requirements, approved, render, judge_base=judge_base,
                        judge_mode=judge_mode, confirm_detail=confirm_detail,
                        memory=memory, tool_allows=tool_allows,
                        delegate_describer=_describer_for(agent, DELEGATE_TOOL),
                        run_workflow_describer=_run_workflow_describer_for(agent),
                        approval=approval,
                        sandbox_available=sandbox_available,
                        sandbox_policy_obj=sandbox_policy_obj,
                        tool_meta_lookup=lambda tool_name: _tool_meta_for(agent, tool_name),
                        work_mode=work_mode,
                        run_kind=run_kind,
                        override_scope=override_scope,
                        unsandboxed_session_trusted=unsandboxed_session_trusted,
                        grant_unsandboxed_session=grant_unsandboxed_session,
                    )
                    if handle is not None and handle.get("cancel_requested"):
                        summary["error"] = True
                        render.event(
                            "error",
                            message="运行在审批时暂停；已请求取消，但尚未确认取消完成",
                            error_type=None,
                            error_id=None,
                        )
                        break
                    events = agent.continue_run(
                        run_id=paused.run_id,
                        requirements=requirements,
                        # 从 run_id 继续必须带 session_id，否则 Agno 直接拒绝。
                        session_id=session_id,
                        user_id=user_id,
                        stream=True,
                        stream_events=True,
                        metadata=metadata,
                    )
            except KeyboardInterrupt:
                _abort_scope()
                if handle is not None:
                    handle["cancel_requested"] = True
                if run_id:
                    try:
                        agent.cancel_run(run_id=run_id)
                    except Exception as exc:
                        error_type, error_id = identify_exc(exc)
                        logger.exception("cancel request failed: error_type=%s error_id=%s",
                                         error_type, error_id)
                        render.event("error", message=f"取消请求失败：{exc}",
                                     error_type=error_type, error_id=error_id)
                summary["error"] = True
                summary["interrupted"] = True
                summary["error_type"] = "KeyboardInterrupt"
                summary["error_id"] = None
                render.event("error", message="已中断事件消费；无法确认运行已取消",
                             error_type="KeyboardInterrupt", error_id=None)
            except Exception as exc:
                error_type, error_id = identify_exc(exc)
                logger.exception("run failed: error_type=%s error_id=%s", error_type, error_id)
                emit_run_failed({"error": str(exc)})
                summary["error"] = True
                summary["error_type"] = error_type
                summary["error_id"] = error_id
                render.event("error", message=str(exc), error_type=error_type, error_id=error_id)
    finally:
        if handle is not None and handle.get("cancel_requested") and not (
            summary.get("cancelled") or summary.get("error") or reducer.completed
        ):
            summary["error"] = True
            render.event("error", message="已请求取消，但未收到运行终态",
                         error_type=None, error_id=None)
        if not reducer.completed and not summary.get("cancelled") and not summary.get("error"):
            # 流自然结束却没有终态事件：不能当作成功，也不能自动派发队列。
            summary["error"] = True
            render.event("error", message="运行未收到终态事件；结果不可确认",
                         error_type=None, error_id=None)
        if reducer.pieces and (summary.get("cancelled") or summary.get("interrupted") or (
            handle is not None and handle.get("cancel_requested") and not reducer.completed
        )):
            _emit_partial_warning(render, "已输出的部分内容未确认保存，不能保证下一轮可见")
        try:
            render.close()
        except Exception:
            logger.exception("render close failed")
    return reducer.finalize(run_id)
