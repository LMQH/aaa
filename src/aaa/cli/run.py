"""一轮运行的流式输出、HITL 审批与事件格式化。

事件循环与渲染分开：`HumanEmitter` 是交互 REPL，`PlainEmitter` / `JsonEmitter`
给非交互模式用，三者共用同一套事件与审批逻辑。
"""

import json
import logging
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

import questionary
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
    SHELL_TOOLS,
    SandboxPolicy,
    approved_overrides,
    get_tool_meta,
    grant_override,
    judge,
    override_key,
    signature,
)
from ..extensions import emit_run_failed
from ..memory import MemoryHost
from ..runtime.delegation import (
    DELEGATE_TOOL,
    SAVE_TOOL,
    WAIT_TOOL,
    batch_owner,
    parent_run_id,
    save_approvals,
)
from .errors import display_message, identify_event, identify_exc
from .render import MarkdownStream, render_diff, sanitize
from .ui import (
    GLYPH,
    UI_STYLE,
    StatusLine,
    code_theme_for,
    ellipsize,
    markdown_theme,
    token_ansi,
)

# 运行期异常落 ~/.aaa/logs/aaa.log（logging_setup 给 "aaa" 挂了文件 handler）。
logger = logging.getLogger("aaa")


def _first_str(args: dict, *keys: str) -> str:
    for key in keys:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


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
    if name in ("write_file", "read_file", "delete_file", "move_file", "list_files"):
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
        return f"{name} {_first_str(args, 'name', 'path')}".rstrip()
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
    """交互渲染：状态行、流式正文、工具行。"""

    def __init__(self, theme=None, settings_get=None) -> None:
        self.status = StatusLine()
        self.line_open = False
        self.colors = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
        # theme 是返回主题名的回调（热切即时生效）；settings_get 读取 ui.tool_detail。
        self._theme_name = theme or (lambda: "default")
        self._settings_get = settings_get
        name = str(self._theme_name())
        self.markdown = MarkdownStream(
            color=self.colors, theme=markdown_theme(name), code_theme=code_theme_for(name),
        )

    def _sync_theme(self) -> None:
        name = str(self._theme_name())
        expected = code_theme_for(name)
        if self.markdown.code_theme != expected:
            self.markdown.retarget(markdown_theme(name), expected)

    def _detail(self) -> str:
        getter = self._settings_get or (lambda key, default=None: default)
        return str(getter("ui.tool_detail") or "compact")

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

    def _line(self, text: str) -> None:
        self.status.clear()
        self._flush_markdown()
        self._write(("\n" if self.line_open else "") + sanitize(text) + "\n")
        self.line_open = False

    def _styled_line(self, text: str, ansi: str = "") -> None:
        """语义着色行：正文先过 sanitize 再包主题色 ANSI，绝不放大工具文本自带的转义。"""
        self.status.clear()
        self._flush_markdown()
        body = sanitize(text)
        if ansi and self.colors:
            body = f"{ansi}{body}\x1b[0m"
        self._write(("\n" if self.line_open else "") + body + "\n")
        self.line_open = False

    def event(self, kind: str, **data) -> None:
        self._sync_theme()
        theme = str(self._theme_name())
        if kind == "model_start":
            self.status.update(f"  \x1b[2m{GLYPH['working']} Working…\x1b[0m")
        elif kind == "content":
            self.status.clear()
            rendered = self.markdown.feed(sanitize(str(data["text"])))
            if rendered:
                self._write(("" if self.line_open else "\n") + rendered)
                self.line_open = True
        elif kind == "tool_start":
            line = f"  {GLYPH['dot']} {ellipsize(tool_summary(data['tool'], data.get('args')), 160)}"
            self._styled_line(line, "\x1b[2m" if self.colors else "")
            if self._detail() == "verbose":
                args = data.get("args")
                if isinstance(args, dict) and args:
                    shown = json.dumps(args, ensure_ascii=False, default=str)
                    if len(shown) > 200:
                        shown = shown[:197] + "…"
                    self._styled_line(f"    {shown}", "\x1b[2m" if self.colors else "")
                diff_text = _args_diff(str(data.get("tool", "")), args)
                if diff_text:
                    self._styled_line("    拟议修改片段（行号非文件行号，实际结果以工具返回为准）")
                    rendered = render_diff(
                        diff_text, width=self._terminal_width(), color=self.colors, max_lines=INLINE_DIFF_LINES,
                    )
                    self._write(("" if self.line_open else "\n") + rendered)
                    self.line_open = False
        elif kind == "tool_done":
            summary = _result_summary(data.get("result"))
            suffix = f" · {summary}" if summary else ""
            failed = bool(data.get("error"))
            mark = GLYPH["fail"] if failed else GLYPH["ok"]
            self._styled_line(
                f"  {mark} {data['tool']} {data['duration']:.1f}s{suffix}",
                token_ansi("error" if failed else "success", theme),
            )
        elif kind == "tool_error":
            self._styled_line(
                f"  {GLYPH['fail']} {data['tool']} {data['duration']:.1f}s · {data.get('error') or 'error'}",
                token_ansi("error", theme),
            )
        elif kind == "error":
            self._styled_line(
                f"  {GLYPH['fail']} {display_message(data.get('message'), data.get('error_type'), data.get('error_id'))}",
                token_ansi("error", theme),
            )
        elif kind == "warning":
            self._styled_line(f"  {GLYPH['dot']} {data['message']}", token_ansi("warning", theme))
        elif kind == "cancelled":
            self._styled_line(f"  {GLYPH['fail']} 已取消", token_ansi("warning", theme))
        elif kind == "aborted":
            self._styled_line(
                f"  {GLYPH['fail']} 已中止：{data.get('message') or ''}", token_ansi("error", theme),
            )

    def preview_approval(self, name: str, args, description: Optional[str] = None) -> None:
        """审批预览：委派批次展示概览文本，其余工具展示语义摘要。"""
        if description:
            for line in description.splitlines():
                self._line(f"  {GLYPH['dot']} {sanitize(line)}")
            return
        self._styled_line(
            f"  ? {ellipsize(tool_summary(name, args), 160)}",
            token_ansi("warning", str(self._theme_name())),
        )

    def ask_approval(self, name: str, args, description: Optional[str] = None,
                     allow_always: bool = True, mandatory: bool = False) -> bool:
        self.preview_approval(name, args, description)
        try:
            return bool(questionary.confirm("允许执行？", default=False, style=UI_STYLE).ask())
        except (EOFError, KeyboardInterrupt):
            return False

    def close(self) -> None:
        self.status.clear()
        self._flush_markdown()
        if self.line_open:
            self._write("\n")
            self.line_open = False


class PlainEmitter:
    """非交互正文输出：只把助手回复写到 stdout，工具活动进日志。"""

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
        elif kind == "aborted":
            print(f"aborted: {data.get('message') or ''}", file=sys.stderr)

    def ask_approval(self, name: str, args, description: Optional[str] = None,
                     allow_always: bool = True, mandatory: bool = False) -> bool:
        logger.warning("非交互模式无法确认工具 %s，已拒绝", name)
        return False

    def close(self) -> None:
        sys.stdout.write("\n")
        sys.stdout.flush()


class JsonEmitter:
    """非交互结构化输出：每行一个事件，末行由调用方补 result。"""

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

    def close(self) -> None:
        pass


ALWAYS_ALLOW = "always"  # 审批第三档：本会话不再询问此工具（按工具名，不落盘）


def _describer_for(agent: Agent, name: str):
    """委派批确认的概览/详情描述器。它由委派装配挂在工具函数上；Agno 的暂停要求不带它，
    所以从装配好的工具上按名取。"""
    for tool in getattr(agent, "tools", None) or ():
        describer = getattr(tool, "batch_describer", None)
        if getattr(tool, "name", None) == name and describer is not None:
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
    abort_on_deny: Optional[bool] = None,
) -> Optional[str]:
    """逐个处理暂停的要求；本轮因用户拒绝而中止时返回说明，否则返回 None。

    按权限轴（`SandboxPolicy`）× 交互偏好轴（`ApprovalPolicy`）正交判定：
    - `allow`：自动放行；
    - `deny`：交互 `never` 档直接拒绝并回填模型不中止，非交互按退出码 130 中止；
    - `confirm`：询问用户，批准后对越界写/提权/降级命令颁发单次覆盖令牌。
    """
    non_interactive = isinstance(emitter, (PlainEmitter, JsonEmitter))
    should_abort_on_deny = non_interactive if abort_on_deny is None else bool(abort_on_deny)

    def ask(name, args, description=None, allow_always=True, mandatory=False) -> bool:
        choice = emitter.ask_approval(
            name, args, description=description, allow_always=allow_always, mandatory=mandatory,
        )
        if not choice:
            return False
        if choice == ALWAYS_ALLOW and allow_always and tool_allows is not None:
            tool_allows.add(name)
        return True

    def record_deny(name, args, reason: str) -> None:
        if isinstance(emitter, PlainEmitter):
            logger.warning("非交互模式无法确认工具 %s，已拒绝（%s）", name, reason)
        elif isinstance(emitter, JsonEmitter):
            emitter.ask_approval(name, args, description=f"{name}：{reason}", allow_always=False, mandatory=True)

    aborted = None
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

        if aborted:
            settle(False)
            continue
        if name == SAVE_TOOL:
            grants = save_approvals.get()
            if grants is not None and approval != APPROVAL_NEVER and emitter.ask_approval(name, args):
                if settle(True):
                    grants[key] = grants.get(key, 0) + 1
            else:
                settle(False)
            continue
        def deny_req(reason: str) -> None:
            nonlocal aborted
            record_deny(name, args, reason)
            settle(False, reason)
            if should_abort_on_deny:
                aborted = aborted or f"{name}：{reason}"

        if name == DELEGATE_TOOL:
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
            description = delegate_describer(args, confirm_detail) if delegate_describer else None
            if ask(name, args, description=description, allow_always=False):
                settle(True)
            else:
                settle(False)
            continue
        if name in ALWAYS_ASK_TOOLS:
            if approval == APPROVAL_NEVER:
                deny_req("修改用户配置或安装可执行扩展")
                continue
            if ask(name, args, allow_always=False, mandatory=True):
                settle(True)
            else:
                settle(False)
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
                settle(False)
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
                if verdict == JUDGE_ALLOW:
                    settle(True)
                    continue
                if verdict == JUDGE_DENY:
                    deny_req(reason or "策略拒绝")
                    continue
                desc = f"{name}：{reason}"
                if name in SHELL_TOOLS and isinstance(args, dict) and args.get("escalate"):
                    desc = f"{name}（提权 · 本次将在沙箱外执行）：{reason}"
                elif name in SHELL_TOOLS and judge_mode != MODE_FULL and not sandbox_available:
                    desc = f"{name}（无沙箱降级 · 本次将直接运行）：{reason}"
                if ask(name, args, description=desc, allow_always=False, mandatory=True):
                    if name in JUDGED_TOOLS:
                        grant_override(override_key(name, args, effective_base))
                    settle(True)
                else:
                    settle(False)
                    aborted = aborted or f"{name}：{reason}"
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
            settle(False)
    return aborted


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
) -> Dict:
    """流式执行一轮；处理 Agno HITL 暂停并在批准后继续。"""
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
    return _drain(
        agent,
        lambda: agent.run(
            text, session_id=session_id, user_id=user_id, stream=True, stream_events=True,
            metadata=metadata, images=images, **context,
        ),
        session_id, approved, render, user_id, judge_base, judge_mode, confirm_detail, handle,
        metadata=metadata,
        memory=memory,
        tool_allows=tool_allows,
        approval=approval,
        sandbox_available=sandbox_available,
        sandbox_policy_obj=sandbox_policy_obj,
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
    )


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
) -> Dict:
    """消费 Agno 事件；取消仅在收到原生取消事件后确认。"""
    tool_start: Dict[str, float] = {}
    summary: Dict = {"error_type": None, "error_id": None}
    memory_run_token = None
    run_id: Optional[str] = None
    pieces: list = []
    completed = False
    retired_events: list = []  # 被替换下来的旧事件流，保持引用到本轮结束
    save_token = save_approvals.set({})
    override_token = approved_overrides.set({})

    parent_token = parent_run_id.set(None)
    owner_token = batch_owner.set((user_id or "", session_id))
    try:
        events = start_events()
        while True:
            paused = None
            for event in events:
                if run_id is None:
                    run_id = getattr(event, "run_id", None)
                    if run_id is not None:
                        parent_run_id.set(run_id)
                    if memory is not None and isinstance(event, agent_events.RunContinuedEvent):
                        # Agno 分叉的工具上下文可能还带原 run id；事件给出实际执行的 id。
                        memory_run_token = memory.continued_run_id.set(run_id)
                    if run_id is not None and handle is not None:
                        # 供 REPL 的打断直调 cancel_run；温和插话等工具边界。
                        handle["run_id"] = run_id
                        if (handle.get("cancel_requested") and not handle.get("cancel_gentle")
                                and not handle.get("cancel_native")):
                            agent.cancel_run(run_id=run_id)
                            handle["cancel_native"] = True
                if isinstance(event, agent_events.ModelRequestStartedEvent):
                    render.event("model_start")
                elif isinstance(event, agent_events.RunContentEvent) and event.content:
                    pieces.append(str(event.content))
                    render.event("content", text=str(event.content))
                elif isinstance(event, (
                    agent_events.ToolCallStartedEvent, agent_events.ToolCallCompletedEvent, agent_events.ToolCallErrorEvent,
                )) and event.tool:
                    if handle is not None and handle.get("cancel_requested") and not handle.get("cancel_native"):
                        # 温和插话的打断点：当前工具结束、或模型要发起新工具时，才请求原生取消。
                        handle["cancel_native"] = True
                        agent.cancel_run(run_id=run_id)
                    tool = event.tool
                    name = getattr(tool, "tool_name", None) or "tool"
                    call_id = getattr(tool, "tool_call_id", None)
                    key = call_id or name
                    private = {} if isinstance(render, (PlainEmitter, JsonEmitter)) else {"call_id": call_id}
                    if isinstance(event, agent_events.ToolCallStartedEvent):
                        tool_start[key] = time.monotonic()
                        render.event("tool_start", tool=name, args=getattr(tool, "tool_args", None), **private)
                    elif isinstance(event, agent_events.ToolCallErrorEvent):
                        if private:
                            private["result"] = getattr(tool, "result", None)
                        render.event(
                            "tool_error", tool=name, duration=_tool_duration(tool, tool_start.pop(key, None)),
                            error=event.error, **private,
                        )
                    else:
                        if private:
                            private["result"] = getattr(tool, "result", None)
                            if private["result"] is None:
                                private["result"] = getattr(event, "content", None)
                            file_tools = (
                                "read_file", "list_files", "write_file", "edit_file",
                                "move_file", "delete_file", "grep", "find",
                            )
                            result = private["result"]
                            private["error"] = getattr(tool, "tool_call_error", None) or (
                                result if isinstance(result, str) and name in file_tools
                                and result.startswith("Error") else None
                            )
                        render.event(
                            "tool_done", tool=name, duration=_tool_duration(tool, tool_start.pop(key, None)),
                            **private,
                        )
                        if name == WAIT_TOOL:
                            batch_note = _batch_change_note(
                                getattr(tool, "result", None) or getattr(event, "content", None)
                            )
                            if batch_note:
                                render.event("warning", message=batch_note)
                elif isinstance(event, agent_events.ModelRequestCompletedEvent):
                    if getattr(event, "input_tokens", None):
                        summary["context_tokens"] = event.input_tokens
                elif isinstance(event, agent_events.RunPausedEvent):
                    paused = event
                    break
                elif isinstance(event, agent_events.RunCompletedEvent):
                    if not summary.get("cancelled"):
                        completed = True
                    metrics = getattr(event, "metrics", None)
                    if metrics is not None:
                        summary["tokens"] = getattr(metrics, "total_tokens", 0) or 0
                        summary["duration"] = getattr(metrics, "duration", 0) or 0
                        usage = _usage_of(metrics)
                        if usage is not None:
                            summary["usage"] = usage
                elif isinstance(event, agent_events.RunErrorEvent):
                    error_type, error_id = identify_event(event)
                    logger.error("run error: error_type=%s error_id=%s message=%s",
                                 error_type, error_id, event.content or "run error")
                    summary["error"] = True
                    summary["error_type"] = error_type
                    summary["error_id"] = error_id
                    render.event("error", message=event.content,
                                 error_type=error_type, error_id=error_id)
                elif isinstance(event, agent_events.RunCancelledEvent):
                    logger.warning("run cancelled")
                    summary["cancelled"] = True
                    if not summary.get("aborted"):
                        render.event("cancelled")

            if paused is None:
                break

            if handle is not None and handle.get("cancel_requested") and not handle.get("cancel_native"):
                # 审批暂停点没有正在执行的工具，温和插话在此直接升级为原生取消。
                handle["cancel_native"] = True
                agent.cancel_run(run_id=run_id)
            if handle is not None and handle.get("cancel_requested"):
                summary["error"] = True
                render.event("error", message="运行在审批时暂停；已请求取消，但尚未确认取消完成",
                             error_type=None, error_id=None)
                break

            # 旧事件流留着不关：它的收尾清理会清掉本 run 的取消标志。保持引用到本轮结束，
            # 免得下面覆盖引用时生成器就被回收，在打取消标志之后才触发清理。
            retired_events.append(events)

            requirements = paused.requirements or []
            aborted = approve_requirements(
                requirements, approved, render, judge_base=judge_base,
                judge_mode=judge_mode, confirm_detail=confirm_detail,
                memory=memory, tool_allows=tool_allows,
                delegate_describer=_describer_for(agent, DELEGATE_TOOL),
                approval=approval,
                sandbox_available=sandbox_available,
                sandbox_policy_obj=sandbox_policy_obj,
                tool_meta_lookup=lambda tool_name: _tool_meta_for(agent, tool_name),
            )
            if handle is not None and handle.get("cancel_requested"):
                summary["error"] = True
                render.event("error", message="运行在审批时暂停；已请求取消，但尚未确认取消完成",
                             error_type=None, error_id=None)
                break
            if aborted:
                # 用户拒绝了需要拦截的动作：先打取消标志再续跑，本轮以取消收尾，模型不再继续。
                summary["aborted"] = aborted
                render.event("aborted", message=aborted)
                agent.cancel_run(run_id=paused.run_id)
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
        save_approvals.reset(save_token)
        approved_overrides.reset(override_token)
        parent_run_id.reset(parent_token)
        batch_owner.reset(owner_token)
        if memory is not None and memory_run_token is not None:
            memory.continued_run_id.reset(memory_run_token)
        if handle is not None and handle.get("cancel_requested") and not (
            summary.get("cancelled") or summary.get("error") or completed
        ):
            summary["error"] = True
            render.event("error", message="已请求取消，但未收到运行终态",
                         error_type=None, error_id=None)
        if not completed and not summary.get("cancelled") and not summary.get("error"):
            # 流自然结束却没有终态事件：不能当作成功，也不能自动派发队列。
            summary["error"] = True
            render.event("error", message="运行未收到终态事件；结果不可确认",
                         error_type=None, error_id=None)
        if pieces and (summary.get("cancelled") or summary.get("interrupted") or (
            handle is not None and handle.get("cancel_requested") and not completed
        )):
            message = "已输出的部分内容未确认保存，不能保证下一轮可见"
            if isinstance(render, (PlainEmitter, JsonEmitter)):
                print(message, file=sys.stderr)
            else:
                render.event("warning", message=message)
        try:
            render.close()
        except Exception:
            logger.exception("render close failed")
    summary["content"] = "".join(pieces)
    return summary
