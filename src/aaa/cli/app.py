"""REPL 入口与命令行分派：交互走 REPL，非交互单轮执行后退出。"""

import asyncio
import copy
import io
import json
import logging
import os
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import closing, redirect_stdout
from dataclasses import replace
from pathlib import Path
from typing import Callable, Dict, List, Optional

from prompt_toolkit import PromptSession
from prompt_toolkit.application import in_terminal, set_app
from prompt_toolkit.auto_suggest import AutoSuggestFromHistory
from prompt_toolkit.buffer import Buffer
from prompt_toolkit.clipboard.base import ClipboardData
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition, is_done
from prompt_toolkit.formatted_text import ANSI, FormattedText
from prompt_toolkit.history import FileHistory
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.key_binding.bindings.named_commands import get_by_name
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import (
    ConditionalContainer,
    Dimension,
    HSplit,
    VerticalAlign,
    Window,
)
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.lexers import Lexer
from prompt_toolkit.output import create_output
from prompt_toolkit.output.color_depth import ColorDepth
from prompt_toolkit.patch_stdout import patch_stdout
from prompt_toolkit.shortcuts import print_formatted_text

from .. import plugins
from .. import trust as trust_mod
from ..boundary.policy import (
    APPROVAL_NEVER,
    APPROVAL_ON_REQUEST,
    MODE_FULL,
)
from ..config import instances as instances_mod
from ..config.loader import SECRET_FILE, ConfigError, load_config, save_config
from ..config.migration import (
    legacy_layout_present,
    migrate_legacy_layout,
    migration_notice,
)
from ..config.paths import (
    ANIMATIONS_DIR,
    HISTORY_FILE,
)
from ..config.settings import ConfigConflictError, load_settings
from ..context.params import compact_threshold
from ..memory import MemoryEngineError
from ..model.catalog import (
    Ambiguous,
    Resolved,
    max_images_of,
    resolve_model_spec,
    vision_of,
)
from ..runtime.logging_setup import setup_logging, strip_agno_terminal_handlers
from ..sessions.goals import STATUS_ACTIVE, STATUS_PAUSED
from ..sessions.query import (
    find_session,
    latest_session_for_cwd,
    new_session_id,
    remember_session,
)
from ..todo_contract import normalize
from ..tools.builtin.processes import shutdown_all_managed_jobs
from . import banner as banner_view
from . import images as images_mod
from . import paste as paste_mod
from . import picker
from . import renderers as renderers_mod
from . import report as report_panel
from .args import Options, parse_args
from .commands import configure, handle_command
from .commands.memory import memory_distill_notice
from .commands.passthrough import neutralize_tag
from .commands.work import work_command
from .compaction import (
    COMPACTION_LABEL,
    STAGE_LABELS,
    TOOL_FALLBACK_LABEL,
)
from .controller import Controller
from .errors import display_message, identify_exc
from .git_status import GitStatusPoller
from .goal import format_elapsed
from .key_input import (
    create_cli_input,
    extended_keys,
    is_shift_enter,
    newline_hint,
    restore_terminal_keys,
)
from .prediction import (
    PredictionAutoSuggest,
    PredictionStore,
    apply_prediction_suggestion,
)
from .render import render_markdown, sanitize
from .run import (
    ALWAYS_ALLOW,
    TRUST_UNSANDBOXED_SESSION,
    HumanEmitter,
    JsonEmitter,
    PlainEmitter,
    code_theme_for,
    format_approval_card,
    markdown_theme,
    stream_run,
    tool_action,
)
from .session_coordinator import (
    _BACKGROUND_PROMPT,
    InteractiveCoordinator,
    fit_images,
)
from .session_coordinator import (
    last_completed_run_id as last_completed_run_id,
)
from .state import AppState
from .tool_details import ToolDetails
from .turn import TurnContext
from .ui import (
    COMMANDS,
    EDITOR_PROMPT,
    GLYPH,
    HELP_HINT,
    THEME_TOKENS,
    clear_terminal,
    completion_rows,
    display_width,
    editor_status,
    ellipsize,
    reset_cursor_color,
    set_cursor_color,
    style_for,
    todo_lines,
    token_ansi,
    wrap,
)
from .uninstall import run_uninstall
from .update import run_update
from .work_mode_runtime import notify_work_mode_switch

# 退出码：0 成功，1 运行失败/会话不存在，2 用法/配置问题，130 被中断。
logger = logging.getLogger(__name__)
EXIT_OK = 0
EXIT_RUN_FAILED = 1
EXIT_USAGE = 2
EXIT_CANCELLED = 130


def _parse_cli_model_arg(catalog, raw: str):
    """解析 `--model <ref>[:<thinking>]`：先完整匹配模型 id，防止含冒号模型名（如 qwen3:32b）被误切。"""
    from ..model.provider import MODEL_KIND_LLM

    return resolve_model_spec(catalog, raw, kind=MODEL_KIND_LLM)


def apply_options(state: AppState, options: Options) -> None:
    """把启动参数落到状态上：模型（单次进程覆盖不写盘）、权限模式、续接的会话。"""
    state.trust_repo = bool(options.trust_repo)
    from ..model.governance import CHAT_TABLES, ModelTargetUnavailableError

    changed = False
    if options.model:
        arg = options.model.strip()
        if arg.lower() in CHAT_TABLES:
            try:
                state.set_model_table(arg.lower(), persist=False)
            except (ModelTargetUnavailableError, ValueError) as exc:
                _fail(str(exc), options, type(exc).__name__)
        else:
            result, thinking = _parse_cli_model_arg(state.catalog, arg)
            if isinstance(result, Ambiguous):
                names = "、".join(ref.display for ref in result.candidates)
                _fail(f"模型引用有歧义：{options.model} 命中 {names}，请加渠道前缀。", options)
            if not isinstance(result, Resolved):
                _fail(f"没有匹配的 LLM 模型：{options.model}", options)
            try:
                state.set_model(result.ref.provider, result.ref.model_id, persist=False, thinking=thinking)
            except (ModelTargetUnavailableError, ValueError) as exc:
                _fail(str(exc), options, type(exc).__name__)
    if options.permission and options.permission != state.mode:
        state.mode = options.permission
        changed = True
    if options.approval and options.approval != getattr(state, "approval", APPROVAL_ON_REQUEST):
        state.set_approval(options.approval)
    if changed:
        try:
            state.rebuild_runnable()
        except ValueError as exc:
            _fail(str(exc), options, type(exc).__name__)

    try:
        if options.continue_session:
            session = latest_session_for_cwd(state.runnable, str(Path.cwd()), state.settings)
            if session is None:
                _fail(f"当前目录没有可续聊的 Agent 会话：{Path.cwd()}", options)
            state.select_session(session)
        elif options.resume:
            session = find_session(state.runnable, options.resume, state.settings)
            if session is None:
                _fail(f"没有匹配的会话：{options.resume}", options)
            state.select_session(session)
    except instances_mod.SessionBusyError as exc:
        _fail(f"{exc} 直接运行 aaa 可新建对话。", options, type(exc).__name__)


def _fail(
    message: str,
    options: Optional[Options] = None,
    error_type: Optional[str] = "ConfigError",
    error_id: Optional[str] = None,
) -> None:
    if options is not None:
        _emit_startup_error(options, message, error_type, error_id)
    print(message, file=sys.stderr)
    raise SystemExit(EXIT_USAGE)


def _emit_startup_error(
    options: Options, message: str,
    error_type: Optional[str], error_id: Optional[str] = None,
) -> None:
    """`--mode json` 下把启动致命错误写成与运行错误同形状的一行。"""
    if options.output != "json":
        return
    print(json.dumps({
        "type": "error",
        "message": message,
        "error_type": error_type,
        "error_id": error_id,
    }, ensure_ascii=False), flush=True)


def read_message(options: Options) -> Optional[str]:
    """非交互模式的消息：位置参数优先，其次 stdin。"""
    if options.message:
        return options.message
    if sys.stdin.isatty():
        return None
    return sys.stdin.read().strip() or None


IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif"}


def load_images(paths: List[str]) -> Optional[List]:
    """把本地图片路径转成 Agno Image；路径无效直接报用法错误。"""
    from agno.media import Image

    out: List = []
    for raw in paths:
        path = Path(raw).expanduser()
        if not path.is_file() or path.suffix.lower() not in IMAGE_SUFFIXES:
            print(f"图片不存在或格式不支持：{raw}", file=sys.stderr)
            sys.exit(2)
        out.append(Image(filepath=path))
    return out or None


def pasted_file_reference(text: str) -> Optional[str]:
    """粘贴单个本地图片或文本文件路径时转成 `@路径`；其他内容返回 None。"""
    raw = text.strip()
    if not raw or "\n" in raw or "\r" in raw:
        return None
    candidates = [raw]
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in "\"'":
        candidates.insert(0, raw[1:-1])
    candidates.extend(item.replace("\\ ", " ") for item in candidates if "\\ " in item)
    for candidate in candidates:
        path = Path(candidate).expanduser()
        if not path.is_file() or not _attachable_file(path):
            continue
        if '"' in candidate:
            return None
        quoted = any(ch.isspace() or ch == "@" for ch in candidate)
        return f'@"{candidate}"' if quoted else f"@{candidate}"
    return None


def _attachable_file(path: Path) -> bool:
    """图片或可按 UTF-8 文本读取的文件；目录、二进制和不可读文件不自动附加。"""
    if path.suffix.lower() in IMAGE_SUFFIXES:
        return True
    try:
        with path.open("r", encoding="utf-8") as handle:
            sample = handle.read(4096)
    except (OSError, UnicodeError):
        return False
    return "\x00" not in sample


AT_FILE_TOKEN = re.compile(r'(?<!\S)@(?:"([^"\n]+)"|([^\s"@]+))')
AT_FILE_CHAR_CAP = 100_000
# `$技能名` 显式调用：只匹配行首或空白之后的 `$<token>`（全角人民币符 ¥ 等价），未命中技能时静默原样保留。
SKILL_MENTION_TOKEN = re.compile(r"(?<!\S)[\$¥]([a-z0-9][a-z0-9_-]*)")


class InputTokenLexer(Lexer):
    """输入行 token 着色（A 版配色）：$技能 accent、@文件 暖黄、行首透传 `>` 暖警。

    匹配正则与展开逻辑（SKILL_MENTION_TOKEN / AT_FILE_TOKEN）同源；$技能仅在命中
    已启用技能时着色，与「未命中静默保留」语义一致。技能名集合构造时缓存一次，
    打字扫描只做集合查询；补全器被整体替换时经 `follow` 同步（会话目录迁移会换一批项目技能）。
    """

    def __init__(self, completer) -> None:
        self._completer = completer
        try:
            self._skill_names = {name for name, _ in completer._skill_entries()}
        except Exception:
            self._skill_names = set()

    def follow(self, completer) -> None:
        """补全器被整体替换后同步技能名集合：会话目录迁移会换一批项目技能。"""
        if completer is not self._completer:
            self.__init__(completer)

    def lex_document(self, document):
        text = document.text
        # (起, 止, 样式, 显示文本)：display 非 None 时以等宽字符替换显示（$→✦、@→▤），
        # 源文本不变，光标与选区安全；其余段落按原文着色。
        spans: list = [[] for _ in text.split("\n")]

        def line_col(index: int) -> tuple[int, int]:
            line = text.count("\n", 0, index)
            return line, index - (text.rfind("\n", 0, index) + 1)

        def mark(start: int, length: int, cls: str, display: str = "") -> None:
            line, col = line_col(start)
            if display:
                spans[line].append((col, col + 1, cls, display))
                if length > 1:
                    spans[line].append((col + 1, col + length, cls, ""))
            else:
                spans[line].append((col, col + length, cls, ""))

        lead = re.match(r"\s*>", text)
        if lead:
            mark(lead.end() - 1, 1, "class:input.shell")
        for match in SKILL_MENTION_TOKEN.finditer(text):
            if match.group(1) in self._skill_names:
                mark(match.start(), len(match.group(0)), "class:input.skill", "✦")
        for match in AT_FILE_TOKEN.finditer(text):
            mark(match.start(), len(match.group(0)), "class:input.file", "▤")

        def get_line(lineno: int):
            result, pos, source = [], 0, text.split("\n")[lineno]
            for start, end, cls, display in sorted(spans[lineno]):
                if start > pos:
                    result.append(("", source[pos:start]))
                result.append((cls, source[start:end] if not display else display))
                pos = end
            if pos < len(source):
                result.append(("", source[pos:]))
            return result

        return get_line


def collect_skill_blocks(text: str, skills) -> List[str]:
    """扫描用户原始输入里的 `$技能名`；命中已发现技能时返回正文块（去重保序）。

    只扫原始输入，绝不扫 `@文件` 展开后的附件正文；`$HOME`、`$100` 等
    未命中任何技能的 token 不产生块、不告警。`references/` 不自动展开。
    """
    if skills is None or ("$" not in text and "¥" not in text):
        return []
    blocks: List[str] = []
    seen: set = set()
    for match in SKILL_MENTION_TOKEN.finditer(text):
        name = match.group(1)
        if name in seen:
            continue
        try:
            skill = skills.get_skill(name)
        except Exception:
            skill = None
        body = str(getattr(skill, "instructions", "") or "").strip() if skill is not None else ""
        if not body:
            continue
        seen.add(name)
        blocks.append(f'<skill name="{name}">\n{neutralize_tag(body, "skill")}\n</skill>')
    return blocks


# 消息里已经带着的附件、技能与透传记录块：再次经过展开时原样保留，块内不扫描。
_EMBEDDED_BLOCK = re.compile(r"<(file|skill|shell_output)\b[^>]*>.*?</\1>", re.DOTALL)


def expand_user_message(text: str, skills=None) -> tuple[str, Optional[List], List[str]]:
    """发送前消息展开：`@文件` 附件与 `$技能` 正文都只扫描用户原始输入，统一拼到消息尾部。

    消息里已经带着的 `<file>`、`<skill>`、`<shell_output>` 块（上一次展开或 `>` 透传留下的）
    不参与扫描：打断后重发的消息会带着上一轮的全文再经过这里一次，块内的 `@`、`$` 不能被再展开。
    块在扫描期间换成带一次性记号的占位符，不会与用户原文撞车。
    """
    kept: List[str] = []
    token = os.urandom(8).hex()
    slot = re.compile(f"\ue000{token}(\\d+)\ue001")

    def hold(match: "re.Match[str]") -> str:
        kept.append(match.group(0))
        return f"\ue000{token}{len(kept) - 1}\ue001"

    masked = _EMBEDDED_BLOCK.sub(hold, text)
    skill_blocks = collect_skill_blocks(masked, skills)
    masked, images, notices = expand_at_files(masked)
    if kept:
        masked = slot.sub(lambda match: kept[int(match.group(1))], masked)
    if skill_blocks:
        masked = masked.rstrip() + "\n\n" + "\n\n".join(skill_blocks)
    return masked, images, notices


def expand_at_files(text: str) -> tuple[str, Optional[List], List[str]]:
    """把消息里的 `@路径` 换成真实附件：图片进 images，文本文件以 `<file>` 块拼到消息尾部。

    token 以空白为界，支持 `"@带空格的路径"`；图片按后缀
    走图片通道，文本读取后截断到 10 万字符。路径不存在、是目录或读不了时
    原样保留；带 `/` 的缺失路径给一条提示。返回 (新文本, 附加的图片, 提示)。
    """
    from agno.media import Image

    images: List = []
    blocks: List[str] = []
    notices: List[str] = []

    def replace(match: "re.Match[str]") -> str:
        token, inner = match.group(0), match.group(1) or match.group(2)
        path = Path(inner).expanduser()
        if not path.is_file():
            if "/" in inner:
                reason = "目录不能附加" if path.is_dir() else "文件不存在"
                notices.append(f"@{inner}：{reason}，未附加")
            return token
        if path.suffix.lower() in IMAGE_SUFFIXES:
            try:
                images.append(Image(filepath=path))
            except Exception as exc:
                notices.append(f"@{inner}：图片读取失败（{exc}）")
            return token
        try:
            content = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            notices.append(f"@{inner}：不是可读文本，未附加")
            return token
        if len(content) > AT_FILE_CHAR_CAP:
            size = path.stat().st_size
            content = content[:AT_FILE_CHAR_CAP] + f"\n…（已截断，完整文件 {size} 字节，可用 read 工具读取）"
        blocks.append(f'<file path="{path}">\n{neutralize_tag(content, "file")}\n</file>')
        return token

    text = AT_FILE_TOKEN.sub(replace, text)
    if blocks:
        text = text.rstrip() + "\n\n" + "\n\n".join(blocks)
    return text, (images or None), notices


def run_once(
    state: AppState, message: str, output: str,
    images: Optional[List] = None,
) -> int:
    """非交互执行一轮，按输出形态渲染并给出退出码。"""
    if output == "json":
        strip_agno_terminal_handlers()
        emitter: PlainEmitter | JsonEmitter = JsonEmitter()
    else:
        emitter = PlainEmitter()
    remember_session(str(Path.cwd()), state.session_id)
    message, at_images, at_notices = expand_user_message(message, getattr(state, "plugin_skills", None))
    for notice in at_notices:
        print(f"@ 附件：{notice}", file=sys.stderr)
    if at_images:
        images = [*(images or []), *at_images]
    message, images = fit_images(
        message, images,
        vision=vision_of(state.catalog, state.provider, state.model_id),
        limit=max_images_of(state.catalog, state.provider, state.model_id, state.settings),
    )
    ctx = TurnContext.from_state(state, approval=APPROVAL_NEVER)

    def run_turn(text, *, files=None, results=None):
        return stream_run(
            ctx.agent, text, ctx.session_id, state.approved, emitter,
            **ctx.kwargs(), images=files,
            delegation_results=results, background_wake=results is not None,
        )

    background = getattr(state, "background_delegation", None)

    async def run_with_background():
        background.attach(asyncio.get_running_loop(), None)
        try:
            summary = await asyncio.to_thread(run_turn, message, files=images)
            while not any(summary.get(key) for key in ("error", "cancelled", "interrupted")):
                await background.drain()
                results = background.take(state.delegation_owner)
                if not results:
                    break
                next_summary = await asyncio.to_thread(run_turn, _BACKGROUND_PROMPT, results=results)
                for key in ("tokens", "duration"):
                    next_summary[key] = (summary.get(key) or 0) + (next_summary.get(key) or 0)
                summary = next_summary
            return summary
        finally:
            await background.close()

    summary = asyncio.run(run_with_background()) if background is not None else run_turn(message, files=images)

    def empty_output(s):
        return (
            not s.get("error")
            and not s.get("cancelled")
            and not (s.get("content") or "").strip()
        )

    if empty_output(summary):
        # 终态已到但本轮无可读输出：可能是上游瞬时故障返回的空响应（2026-12-11 评测
        # 事故：5 题因此被记为正常完成）。非交互没有人工复核，原样重发同一轮一次；
        # 仍为空才按运行失败处理。交互模式不适用，用户直接看得到空回复。
        retry_notice = "模型返回空输出；重试一次"
        if isinstance(emitter, JsonEmitter):
            emitter.event("warning", message=retry_notice)
        else:
            print(retry_notice, file=sys.stderr)
        summary = asyncio.run(run_with_background()) if background is not None else run_turn(message, files=images)
    if empty_output(summary):
        summary["error"] = True
        summary["error_type"] = "EmptyFinalResponse"
        emitter.event("error", message="模型返回空输出；结果不可作为完成依据",
                      error_type="EmptyFinalResponse", error_id=None)
    if output == "json":
        print(json.dumps({
            "type": "result",
            "session_id": state.session_id,
            "content": summary.get("content", ""),
            "tokens": summary.get("tokens", 0),
            "duration_s": round(float(summary.get("duration", 0) or 0), 3),
            "error": bool(summary.get("error")),
            "cancelled": bool(summary.get("cancelled")),
            "error_type": summary.get("error_type"),
            "error_id": summary.get("error_id"),
        }, ensure_ascii=False), flush=True)
    if summary.get("cancelled") or summary.get("interrupted"):
        return EXIT_CANCELLED
    return EXIT_RUN_FAILED if summary.get("error") else EXIT_OK




APPROVAL_ARM_SECONDS = 0.5


class ApprovalSelection:
    """审批选择状态：新审批重置选中项，并给挂载保护期防止误确认；到时触发刷新，换单/关闭取消定时器。"""

    def __init__(self) -> None:
        self.index = 0
        self.current = None
        self.armed_until = 0.0
        self.blocked_notice = False
        self._arm_timer = None

    def cancel_timer(self) -> None:
        if self._arm_timer is not None:
            self._arm_timer.cancel()
            self._arm_timer = None

    def sync(self, approval, now: Optional[float] = None, *, on_ready: Optional[Callable[[], None]] = None) -> None:
        now = time.monotonic() if now is None else now
        if approval is not self.current:
            self.cancel_timer()
            self.current = approval
            self.index = 0
            self.blocked_notice = False
            if approval is None:
                self.armed_until = 0.0
                return
            self.armed_until = now + APPROVAL_ARM_SECONDS
            if on_ready is not None:
                try:
                    loop = asyncio.get_running_loop()
                except RuntimeError:
                    return

                def _expire(expected=approval) -> None:
                    self._arm_timer = None
                    if self.current is expected:
                        self.blocked_notice = False
                        on_ready()

                self._arm_timer = loop.call_later(APPROVAL_ARM_SECONDS, _expire)

    def move(self, delta: int, count: int = 2) -> None:
        self.index = (self.index + delta) % count

    def mark_blocked(self) -> None:
        self.blocked_notice = True

    def ready(self, now: Optional[float] = None) -> bool:
        now = time.monotonic() if now is None else now
        return now >= self.armed_until

    def arm_hint(self, now: Optional[float] = None) -> str:
        now = time.monotonic() if now is None else now
        if now >= self.armed_until:
            return ""
        if self.blocked_notice:
            return "防误触保护中，请稍后再按 Enter · Esc 可立即拒绝"
        return "防误触保护中（约 0.5 秒后可确认）· Esc 拒绝 · Ctrl-O 详情"


class _DeferredReject:
    """审批待决时 Esc 的延迟拒绝。

    Alt+Enter 以 Esc 加 Enter 两个键到达，而审批期间的 Esc 一到就触发。草稿是 `>` 透传时，
    先把拒绝推迟一小段：随后的 Enter 到来就撤销它，只提示；没有后续按键就照常拒绝。
    推迟的时间要盖得住两个键分两次读取到达（网络或终端抖动），又不能让单独的 Esc 显得迟钝。
    """

    DELAY = 0.2

    def __init__(self) -> None:
        self.handle = None

    def schedule(self, controller) -> None:
        self.cancel()
        self.handle = asyncio.get_running_loop().call_later(self.DELAY, controller.answer, False)

    def cancel(self) -> None:
        if self.handle is not None:
            self.handle.cancel()
            self.handle = None


def idle_editor_hint(env=None) -> str:
    """空闲输入提示：SSH、tmux 或能力未知终端附加简洁 Ctrl+J 换行提示。"""
    base = "输入 / 查看常用操作"
    hint = newline_hint(env)
    return f"{base} · {hint}" if hint else base


def enter_action(buffer: Buffer, data: Optional[str], commands: Optional[set] = None) -> None:
    """Shift+Enter 只换行；补全只有经 ↑↓ 选中过才接受，命令名随后提交。"""
    if is_shift_enter(data):
        buffer.insert_text("\n")
        return
    state = buffer.complete_state
    if state is not None and state.completions:
        current = state.current_completion
        if current is not None:
            buffer.apply_completion(current)
            selected = current.text or ""
            if commands is not None and selected.startswith("/") and selected[1:] in commands:
                buffer.validate_and_handle()
            return
        buffer.cancel_completion()
    buffer.validate_and_handle()


class PasteAwareFileHistory(FileHistory):
    """输入历史只落盘展开后的纯文本，不保存粘贴标签。"""

    def __init__(self, filename, expand: Callable[[str], str]) -> None:
        super().__init__(filename)
        self._expand = expand

    def append_string(self, string: str) -> None:
        super().append_string(self._expand(string))


class PasteBufferGuard:
    """把折叠标签当作整体编辑单元的最小 Buffer 适配。"""

    def __init__(self, buffer: Buffer) -> None:
        self.buffer = buffer
        self.tags: List[paste_mod.PasteTag] = []
        self.refs: List[paste_mod.TextSpan] = []
        self._last_text = buffer.text
        self._last_cursor = buffer.cursor_position
        self._guarding = False
        self._undo_tags: List[List[paste_mod.PasteTag]] = []
        self._undo_refs: List[List[paste_mod.TextSpan]] = []
        self._redo_tags: List[List[paste_mod.PasteTag]] = []
        self._redo_refs: List[List[paste_mod.TextSpan]] = []
        self._active_index = buffer.working_index
        self._working_lines_count = len(buffer._working_lines)
        self._tags_by_index: Dict[int, tuple] = {}
        self.lock_check: Optional[Callable[[], bool]] = None
        self.on_edit: Optional[Callable[[], None]] = None
        self._orig_insert_text = buffer.insert_text
        self._orig_delete_before = buffer.delete_before_cursor
        self._orig_delete = buffer.delete
        self._orig_cut_selection = buffer.cut_selection
        self._orig_copy_selection = buffer.copy_selection
        self._orig_reset = buffer.reset
        self._orig_save_undo = buffer.save_to_undo_stack
        self._orig_undo = buffer.undo
        self._orig_redo = buffer.redo
        buffer.insert_text = self._insert_text
        buffer.delete_before_cursor = self._delete_before_cursor
        buffer.delete = self._delete
        buffer.cut_selection = self._cut_selection
        buffer.copy_selection = self._copy_selection
        buffer.reset = self._reset
        buffer.save_to_undo_stack = self._save_to_undo_stack
        buffer.undo = self._undo
        buffer.redo = self._redo
        buffer.on_text_changed += self._on_text_changed
        buffer.on_cursor_position_changed += self._on_cursor_changed

    def _set_text(self, text: str, cursor: int) -> None:
        self._guarding = True
        try:
            self.buffer.document = Document(text, max(0, min(cursor, len(text))))
        finally:
            self._guarding = False
        self._last_text = self.buffer.text
        self._last_cursor = self.buffer.cursor_position

    def _spans(self):
        return [*self.tags, *self.refs]

    def _replace_range(self, start: int, end: int, insert: str, cursor: int) -> None:
        old = self.buffer.text
        new = old[:start] + insert + old[end:]
        self.tags = paste_mod.sync_tags(old, new, self.tags)
        self.refs = paste_mod.sync_tags(old, new, self.refs)
        self._set_text(new, cursor)

    def clear(self) -> None:
        self.tags.clear()
        self.refs.clear()
        self._last_text = self.buffer.text
        self._last_cursor = self.buffer.cursor_position

    def expand_text(self, text: str) -> str:
        return paste_mod.submission(text, self.tags).expanded_text

    def submission(self, text: Optional[str] = None):
        return paste_mod.submission(self.buffer.text if text is None else text, self.tags)

    def _on_text_changed(self, buffer: Buffer) -> None:
        if self._guarding:
            return
        count = len(buffer._working_lines)
        if buffer.working_index != self._active_index:
            if (count > self._working_lines_count and buffer.text == self._last_text):
                # 历史异步载入会前插条目并整体抬升索引；条目数增加才说明是载入而非切行。
                self._active_index = buffer.working_index
                self._working_lines_count = count
                self._last_cursor = buffer.cursor_position
                return
            self._tags_by_index[self._active_index] = (
                self._last_text,
                [replace(tag) for tag in self.tags],
                [replace(span) for span in self.refs],
            )
            saved = self._tags_by_index.get(buffer.working_index)
            if saved is not None and saved[0] == buffer.text:
                self.tags = [replace(tag) for tag in saved[1]]
                self.refs = [replace(span) for span in saved[2]]
            else:
                self.tags = []
                self.refs = []
            self._active_index = buffer.working_index
            self._working_lines_count = count
            self._last_text = buffer.text
            self._last_cursor = buffer.cursor_position
            return
        old, new = self._last_text, buffer.text
        if old == new:
            return
        self.tags = paste_mod.sync_tags(old, new, self.tags)
        self.refs = paste_mod.sync_tags(old, new, self.refs)
        self._last_text = new
        pos = buffer.cursor_position
        fixed = paste_mod.clamp_cursor(pos, self._last_cursor, self._spans())
        if fixed != pos:
            self._guarding = True
            try:
                buffer.cursor_position = fixed
            finally:
                self._guarding = False
        self._last_cursor = fixed

    def _on_cursor_changed(self, buffer: Buffer) -> None:
        if self._guarding:
            return
        if self.lock_check is not None and self.lock_check():
            previous = self._last_cursor
            if buffer.cursor_position != previous:
                self._guarding = True
                try:
                    buffer.cursor_position = previous
                finally:
                    self._guarding = False
            return
        pos = buffer.cursor_position
        fixed = paste_mod.clamp_cursor(pos, self._last_cursor, self._spans())
        if fixed != pos:
            self._guarding = True
            try:
                buffer.cursor_position = fixed
            finally:
                self._guarding = False
        self._last_cursor = fixed

    def _sync_loaded_index(self) -> None:
        buffer = self.buffer
        count = len(buffer._working_lines)
        if (buffer.working_index != self._active_index and count > self._working_lines_count
                and buffer.text == self._last_text):
            self._active_index = buffer.working_index
            self._working_lines_count = count

    def _insert_text(self, data: str, overwrite: bool = False, move_cursor: bool = True,
                     fire_event: bool = True) -> None:
        if self.on_edit is not None:
            self.on_edit()
        self._sync_loaded_index()
        buffer = self.buffer
        pos = paste_mod.clamp_cursor(buffer.cursor_position, self._last_cursor, self._spans())
        old = buffer.text
        if overwrite:
            self._orig_insert_text(
                data, overwrite=overwrite, move_cursor=move_cursor, fire_event=fire_event,
            )
            self.tags = paste_mod.sync_tags(old, buffer.text, self.tags)
            self.refs = paste_mod.sync_tags(old, buffer.text, self.refs)
            self._last_text, self._last_cursor = buffer.text, buffer.cursor_position
            return
        self._guarding = True
        try:
            buffer.cursor_position = pos
            self._orig_insert_text(
                data, overwrite=False, move_cursor=move_cursor, fire_event=fire_event,
            )
        finally:
            self._guarding = False
        self.tags = paste_mod.shift_tags_on_insert(self.tags, pos, len(data))
        self.refs = paste_mod.shift_tags_on_insert(self.refs, pos, len(data))
        self._last_text = buffer.text
        self._last_cursor = paste_mod.clamp_cursor(buffer.cursor_position, pos, self._spans())

    def _delete_range(self, start: int, end: int, cursor: int) -> str:
        self._sync_loaded_index()
        old = self.buffer.text
        deleted = old[start:end]
        new = old[:start] + old[end:]
        self.tags = paste_mod.drop_tags_in_range(self.tags, start, end)
        self.refs = paste_mod.drop_tags_in_range(self.refs, start, end)
        self._set_text(new, cursor)
        return deleted

    def _delete_before_cursor(self, count: int = 1) -> str:
        if count <= 0 or self.buffer.cursor_position <= 0:
            return ""
        start = max(0, self.buffer.cursor_position - count)
        end = self.buffer.cursor_position
        start, end = paste_mod.snap_range(start, end, self._spans())
        return self._delete_range(start, end, start)

    def _delete(self, count: int = 1) -> str:
        if count <= 0 or self.buffer.cursor_position >= len(self.buffer.text):
            return ""
        start = self.buffer.cursor_position
        end = min(len(self.buffer.text), start + count)
        start, end = paste_mod.snap_range(start, end, self._spans())
        return self._delete_range(start, end, start)

    def _snap_selection(self) -> None:
        sel = self.buffer.selection_state
        if sel is None:
            return
        anchor, cursor = sel.original_cursor_position, self.buffer.cursor_position
        forward = cursor >= anchor
        start, end = sorted((anchor, cursor))
        start, end = paste_mod.snap_range(start, end, self._spans())
        self._guarding = True
        try:
            if forward:
                sel.original_cursor_position = start
                self.buffer.cursor_position = end
            else:
                sel.original_cursor_position = end
                self.buffer.cursor_position = start
        finally:
            self._guarding = False
        self._last_cursor = self.buffer.cursor_position

    def _copy_selection(self, _cut: bool = False) -> ClipboardData:
        sel = self.buffer.selection_state
        if sel is None:
            return self._orig_copy_selection(_cut=_cut)
        self._snap_selection()
        start, end = sorted((sel.original_cursor_position, self.buffer.cursor_position))
        text = self.buffer.text[start:end]
        self.buffer.selection_state = None
        if _cut:
            self._delete_range(start, end, start)
        return ClipboardData(text, sel.type)

    def _cut_selection(self) -> ClipboardData:
        sel = self.buffer.selection_state
        if sel is None:
            return self._orig_cut_selection()
        self._snap_selection()
        start, end = sorted((sel.original_cursor_position, self.buffer.cursor_position))
        text = self.buffer.text[start:end]
        self.buffer.selection_state = None
        self._delete_range(start, end, start)
        return ClipboardData(text, sel.type)

    def _save_to_undo_stack(self, clear_redo_stack: bool = True) -> None:
        buffer = self.buffer
        snapshot = [replace(tag) for tag in self.tags]
        ref_snapshot = [replace(span) for span in self.refs]
        before = len(buffer._undo_stack)
        self._orig_save_undo(clear_redo_stack)
        after = len(buffer._undo_stack)
        while len(self._undo_tags) > after:
            self._undo_tags.pop()
        while len(self._undo_refs) > after:
            self._undo_refs.pop()
        if after > before:
            while len(self._undo_tags) < before:
                self._undo_tags.append([])
            while len(self._undo_refs) < before:
                self._undo_refs.append([])
            self._undo_tags.append(snapshot)
            self._undo_refs.append(ref_snapshot)
        elif after == before and after > 0:
            while len(self._undo_tags) < after:
                self._undo_tags.append([])
            while len(self._undo_refs) < after:
                self._undo_refs.append([])
            self._undo_tags[-1] = snapshot
            self._undo_refs[-1] = ref_snapshot
        if clear_redo_stack:
            self._redo_tags.clear()
            self._redo_refs.clear()

    def _undo(self) -> None:
        buffer = self.buffer
        while buffer._undo_stack:
            text, pos = buffer._undo_stack.pop()
            tags = self._undo_tags.pop() if self._undo_tags else []
            refs = self._undo_refs.pop() if self._undo_refs else []
            if text != buffer.text:
                buffer._redo_stack.append((buffer.text, buffer.cursor_position))
                self._redo_tags.append([replace(tag) for tag in self.tags])
                self._redo_refs.append([replace(span) for span in self.refs])
                self.tags = [replace(tag) for tag in tags]
                self.refs = [replace(span) for span in refs]
                self._guarding = True
                try:
                    buffer.document = Document(text, cursor_position=pos)
                finally:
                    self._guarding = False
                self._last_text, self._last_cursor = buffer.text, buffer.cursor_position
                break

    def _redo(self) -> None:
        buffer = self.buffer
        if not buffer._redo_stack:
            return
        self._save_to_undo_stack(clear_redo_stack=False)
        text, pos = buffer._redo_stack.pop()
        tags = self._redo_tags.pop() if self._redo_tags else []
        refs = self._redo_refs.pop() if self._redo_refs else []
        self.tags = [replace(tag) for tag in tags]
        self.refs = [replace(span) for span in refs]
        self._guarding = True
        try:
            buffer.document = Document(text, cursor_position=pos)
        finally:
            self._guarding = False
        self._last_text, self._last_cursor = buffer.text, buffer.cursor_position

    def _reset(self, document: Optional[Document] = None, append_to_history: bool = False) -> None:
        self._orig_reset(document, append_to_history)
        self.tags.clear()
        self.refs.clear()
        self._undo_tags.clear()
        self._undo_refs.clear()
        self._redo_tags.clear()
        self._redo_refs.clear()
        self._tags_by_index.clear()
        self._active_index = self.buffer.working_index
        self._working_lines_count = len(self.buffer._working_lines)
        self._last_text = self.buffer.text
        self._last_cursor = self.buffer.cursor_position

    def insert_fold(self, text: str, lines: int, chars: int) -> None:
        label = paste_mod.fold_label(lines)
        self._insert_tag(text, lines, chars, label, "fold")

    def insert_file(self, path: str, lines: int, chars: int) -> None:
        label = paste_mod.file_label(lines)
        self._insert_tag(path, lines, chars, label, "file")

    def insert_ref(self, reference: str) -> None:
        """插入粘贴生成的 `@路径` 并把它记录成不可分割的编辑单元。"""
        self._sync_loaded_index()
        old = self.buffer.text
        pos = paste_mod.clamp_cursor(
            self.buffer.cursor_position, self._last_cursor, self._spans(),
        )
        new = old[:pos] + reference + old[pos:]
        self.tags = paste_mod.shift_tags_on_insert(self.tags, pos, len(reference))
        self.refs = paste_mod.shift_tags_on_insert(self.refs, pos, len(reference))
        self.refs.append(paste_mod.TextSpan(pos, pos + len(reference)))
        self.refs.sort(key=lambda span: span.start)
        self._active_index = self.buffer.working_index
        self._working_lines_count = len(self.buffer._working_lines)
        self._set_text(new, pos + len(reference))

    def _insert_tag(self, payload: str, lines: int, chars: int, label: str, kind: str) -> None:
        old = self.buffer.text
        pos = paste_mod.clamp_cursor(
            self.buffer.cursor_position, self._last_cursor, self._spans(),
        )
        new = old[:pos] + label + old[pos:]
        self.refs = paste_mod.shift_tags_on_insert(self.refs, pos, len(label))
        shifted = []
        for tag in self.tags:
            if tag.start >= pos:
                shifted.append(replace(tag, start=tag.start + len(label), end=tag.end + len(label)))
            else:
                shifted.append(tag)
        shifted.append(paste_mod.PasteTag(
            start=pos, end=pos + len(label), kind=kind, lines=lines, chars=chars,
            payload=payload, label=label,
        ))
        shifted.sort(key=lambda tag: tag.start)
        self.tags = shifted
        self._sync_loaded_index()
        self._active_index = self.buffer.working_index
        self._working_lines_count = len(self.buffer._working_lines)
        self._set_text(new, pos + len(label))


def approval_enter(buffer: Buffer, data: Optional[str], ready: bool, selected: bool, answer) -> None:
    """审批待决时的 Enter：Shift+Enter 只换行；草稿非空先拒绝并发送这条消息。

    `>` 草稿例外：透传在审批待决时不能执行，而走「拒绝并发送」会先放掉这次审批，
    所以只提示，审批与草稿都原样保留。
    """
    if is_shift_enter(data):
        buffer.insert_text("\n")
        return
    draft = buffer.text.strip()
    if draft.startswith(">"):
        print(f"{GLYPH['dot']} 运行中不能执行透传，请空闲后重试。")
        return
    if draft:
        answer(False)
        buffer.validate_and_handle()
        return
    if ready:
        answer(selected)

def clear_credentials(runnable) -> None:
    """退出前清空 Agent 模型持有的密钥。"""
    if runnable.model is not None:
        runnable.model.api_key = None


def force_exit(state: Optional[AppState] = None, *, exit_fn=os._exit) -> None:
    """强制退出当前 aaa 进程：跳过卡死等待，强杀本进程全部受管子进程并还原终端状态。"""
    shutdown_all_managed_jobs()
    plugins.force_close_mcp_sessions(timeout=0.5)
    if state is not None and getattr(state, "runnable", None) is not None:
        clear_credentials(state.runnable)
    restore_terminal_keys()
    reset_cursor_color()
    raw = getattr(sys.stdout, "original_stdout", sys.stdout)
    if getattr(raw, "isatty", lambda: False)():
        try:
            raw.write("\x1b[?25h\x1b[0m\n")
            raw.flush()
        except OSError:
            pass
    exit_fn(EXIT_OK)


def build_restart_argv(
    orig_argv: Optional[List[str]] = None,
    cli_argv: Optional[List[str]] = None,
    *,
    resume_session_id: Optional[str] = None,
) -> List[str]:
    """构造原地重启参数：保留启动器前缀（含 `python -m aaa`）与 `--trust-repo`，按需附加 `-r <id>`。"""
    orig = list(sys.orig_argv if orig_argv is None else orig_argv)
    argv = list(sys.argv if cli_argv is None else cli_argv)
    app_args = argv[1:] if len(argv) > 1 else []
    if orig and len(orig) >= len(app_args) and (not app_args or orig[len(orig) - len(app_args):] == app_args):
        launcher = orig[: len(orig) - len(app_args)]
    else:
        launcher = [sys.executable, *argv[:1]]
    if not launcher:
        launcher = [sys.executable, "-m", "aaa"]
    preserved: List[str] = []
    for index, arg in enumerate(app_args):
        if arg == "--agent" and index + 1 < len(app_args):
            preserved.extend(["--agent", app_args[index + 1]])
        elif arg.startswith("--agent="):
            preserved.append(arg)
    if "--trust-repo" in app_args:
        preserved.append("--trust-repo")
    if resume_session_id:
        preserved.extend(["-r", resume_session_id])
    return [*launcher, *preserved]


def exec_restart(resume_session_id: Optional[str] = None) -> None:
    """在当前资源清理完成后原地重启进程（POSIX 走 execv，Windows 走子进程透传退出码）。"""
    new_argv = build_restart_argv(resume_session_id=resume_session_id)
    if os.name == "nt":
        raise SystemExit(subprocess.call(new_argv))
    os.execv(new_argv[0], new_argv)


def _ensure_data_layout(*, interactive: bool, post_install: bool) -> None:
    prefix = "程序已安装，升级尚未完成：" if post_install else ""
    try:
        if not legacy_layout_present():
            return
        if not interactive or not sys.stdin.isatty() or not sys.stdout.isatty():
            print(f"{prefix}检测到旧版数据布局，请在终端运行 aaa 确认迁移。", file=sys.stderr)
            raise SystemExit(EXIT_USAGE)
        # 选择器标题只有一行，不要把删除范围藏在截断的标题中。
        print(migration_notice(), flush=True)
        choice = picker.confirm("确认迁移并删除其余旧数据？", default=False)
        if choice is not True:
            print(f"{prefix}已取消迁移，未修改旧数据。", file=sys.stderr)
            raise SystemExit(EXIT_USAGE)
        if migrate_legacy_layout():
            print("已迁移到新布局并删除旧数据。")
    except (KeyboardInterrupt, EOFError):
        print(f"{prefix}迁移中断。", file=sys.stderr)
        raise SystemExit(130) from None
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"{prefix}迁移失败：{exc}", file=sys.stderr)
        raise SystemExit(EXIT_USAGE) from exc


def _display_miniviking_value(path: str, value: object) -> str:
    lowered = path.lower()
    if any(token in lowered for token in ("api_key", "token", "secret", "password")):
        return "***" if value else "（空）"
    shown = json.dumps(value, ensure_ascii=False)
    return shown if len(shown) <= 80 else shown[:77] + "…"


def _set_miniviking_path(config: dict, path: str, value: object) -> None:
    parts = path.split(".")
    current = config
    for part in parts[:-1]:
        child = current.get(part)
        if not isinstance(child, dict):
            child = {}
            current[part] = child
        current = child
    current[parts[-1]] = value


def _unify_miniviking_config(configs: Dict[str, dict]) -> Optional[dict]:
    """逐项选择各 Agent 旧 miniviking 配置的统一值；取消返回 None。"""
    from ..memory.migration import config_differences

    differences = config_differences(configs)
    if not differences:
        return copy.deepcopy(next(iter(configs.values())))
    print("检测到各 Agent 的旧 miniviking 配置不一致，请逐项选择统一值（Esc 取消迁移）：")
    unified = copy.deepcopy(next(iter(configs.values())))
    for path, present in differences:
        grouped: list[tuple[object, list[str]]] = []
        index: dict[str, int] = {}
        for agent, value in present:
            key = json.dumps(value, sort_keys=True, ensure_ascii=False)
            if key not in index:
                index[key] = len(grouped)
                grouped.append((value, []))
            grouped[index[key]][1].append(agent)
        items = [
            picker.Item(
                value,
                f"{', '.join(agents)}：{_display_miniviking_value(path, value)}",
            )
            for value, agents in grouped
        ]
        picked = picker.choose(f"{path} 统一为", items)
        if picked in (picker.BACK, picker.ABORT):
            return None
        _set_miniviking_path(unified, path, picked)
    return unified


def _ensure_miniviking_migration(*, post_install: bool) -> None:
    """检查旧 per-Agent miniviking 数据；确认后迁移到共享引擎根。"""
    from ..memory.migration import MigrationCancelled, legacy_entries, migrate_all

    try:
        entries = legacy_entries()
    except OSError as exc:
        print(f"检查旧 miniviking 数据失败：{exc}", file=sys.stderr)
        return
    if not entries:
        return
    prefix = "程序已安装，升级尚未完成：" if post_install else ""
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print(f"{prefix}检测到旧 miniviking 数据，请在终端运行 aaa 确认迁移。", file=sys.stderr)
        return
    print("检测到以下旧 miniviking 数据，将迁移到共享引擎：")
    for entry in entries:
        print(f"  - Agent {entry.agent_id}：{entry.data_dir}")
    choice = picker.confirm("确认迁移并清理旧 miniviking 数据？", default=False)
    if choice is not True:
        print(f"{prefix}已取消迁移，未修改旧数据。", file=sys.stderr)
        return
    try:
        migrated = migrate_all(resolve_conflict=_unify_miniviking_config)
    except MigrationCancelled:
        print(f"{prefix}已取消迁移，未修改旧数据。", file=sys.stderr)
        return
    except Exception as exc:
        print(f"{prefix}miniviking 迁移失败：{exc}", file=sys.stderr)
        if post_install:
            raise SystemExit(EXIT_USAGE) from exc
        return
    if migrated:
        print(f"已迁移 miniviking 数据：{', '.join(migrated)}。")


def main(argv: Optional[List[str]] = None) -> None:
    if os.name == "nt":
        # Windows 按控制台代码页（cp1252/gbk 等）编码重定向输出，中文界面会直接抛错；
        # 控制台本身走 WriteConsoleW，不受影响。统一改用 UTF-8。
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8")
            except (AttributeError, ValueError, OSError):
                pass
    current_instance = instances_mod.current_instance_id()
    invalid_raw = os.environ.get("AAA_AGENT_INVALID")
    if invalid_raw:
        if invalid_raw == "main":
            message = "main 不再作为 Agent 标识；请用不带参数的 aaa 打开当前 Main Agent。"
        else:
            message = f"Agent 标识无效：{invalid_raw}"
        print(f"{GLYPH['fail']} {message}", file=sys.stderr)
        raise SystemExit(EXIT_USAGE)
    if current_instance == "main":
        print(
            f"{GLYPH['fail']} main 不再作为 Agent 标识；请用不带参数的 aaa 打开当前 Main Agent。",
            file=sys.stderr,
        )
        raise SystemExit(EXIT_USAGE)
    pre_options = parse_args("workspace-write", argv, default_approval=APPROVAL_ON_REQUEST)
    if pre_options.agent == "main":
        print(
            f"{GLYPH['fail']} main 不再作为 Agent 标识；请用不带参数的 aaa 打开当前 Main Agent。",
            file=sys.stderr,
        )
        raise SystemExit(EXIT_USAGE)
    if pre_options.post_install:
        _ensure_data_layout(interactive=True, post_install=True)
        _ensure_miniviking_migration(post_install=True)
        return
    if pre_options.update:
        raise SystemExit(run_update())
    if pre_options.uninstall:
        raise SystemExit(run_uninstall(yes=pre_options.yes))
    _ensure_data_layout(interactive=pre_options.interactive, post_install=False)
    _ensure_miniviking_migration(post_install=False)
    try:
        instances_mod.get_instance(current_instance)
    except instances_mod.InstanceError as exc:
        print(f"{GLYPH['fail']} {exc}", file=sys.stderr)
        raise SystemExit(EXIT_USAGE)
    settings = load_settings()
    for warning in settings.warnings:
        print(warning, file=sys.stderr)
    options = parse_args(
        str(settings.get("boundary.default_mode")),
        argv,
        default_approval=str(settings.get("boundary.default_approval")),
    )
    if options.agent and options.agent != current_instance:
        print(
            f"{GLYPH['fail']} Agent 选择需要在启动命令中传入：aaa --agent {options.agent}",
            file=sys.stderr,
        )
        raise SystemExit(EXIT_USAGE)
    instances_mod.ensure_default_agent()
    setup_logging(settings)

    # 首次启动或配置不完整：交互模式进入向导，非交互模式直接报错。
    # 配置文件存在却读不出来时一律报错退出，绝不进向导（保存会覆盖原文件）。
    try:
        config = load_config(settings)
    except ConfigError as exc:
        error_type, error_id = identify_exc(exc)
        logger.error("config error: error_type=%s error_id=%s message=%s",
                     error_type, error_id, exc)
        _emit_startup_error(options, str(exc), error_type, error_id)
        print(f"{GLYPH['fail']} {display_message(str(exc), error_type, error_id, fallback='启动失败')}",
              file=sys.stderr)
        print("请用备份恢复该文件后重新启动。原文件未被覆盖。", file=sys.stderr)
        raise SystemExit(EXIT_USAGE)
    first_setup = config is None
    if first_setup:
        if not options.interactive:
            message = "尚未配置渠道，先运行 aaa 进入配置向导。"
            logger.error("config error: error_type=ConfigError error_id=None message=%s", message)
            _emit_startup_error(options, message, "ConfigError")
            print(message, file=sys.stderr)
            raise SystemExit(EXIT_USAGE)
        print("首次启动，先完成渠道配置。")
        try:
            config = configure(None, settings, persist=False)
        except (EOFError, KeyboardInterrupt):
            print("\n已取消配置。")
            return
        if config is None:
            print("未完成配置，退出。")
            return

    project = plugins.project_dirs() if settings.get("project.enabled") else None
    trusted = trust_mod.ensure(project, interactive=options.interactive, always=options.trust_repo)

    session_id = new_session_id(settings)
    try:
        writer = instances_mod.acquire_initial_writer(current_instance, session_id)
    except (instances_mod.InstanceError, OSError) as exc:
        _fail(str(exc), options, type(exc).__name__)
    state = None
    try:
        try:
            state = AppState.start(
                config, settings, trusted=trusted, interactive=options.interactive,
                session_id=session_id, session_writer=writer,
            )
        except MemoryEngineError as exc:
            error_type, error_id = identify_exc(exc)
            logger.error("startup error: error_type=%s error_id=%s message=%s",
                         error_type, error_id, exc)
            _emit_startup_error(options, str(exc), error_type, error_id)
            print(f"{GLYPH['fail']} {display_message(str(exc), error_type, error_id, fallback='启动失败')}",
                  file=sys.stderr)
            print("用 /memory（或 /memory engine <引擎>）重新选择记忆引擎后重启；也可以直接改 ~/.aaa/config.toml。", file=sys.stderr)
            raise SystemExit(EXIT_USAGE)
        except (ConfigConflictError, instances_mod.SessionBusyError) as exc:
            _fail(str(exc), options, type(exc).__name__)
        except Exception:
            if not first_setup:
                raise
            plugins.close_mcp_sessions()
            print("无法启用所选模型，请检查平台和模型后重新接入。", file=sys.stderr)
            raise SystemExit(EXIT_USAGE) from None
        restart_request: Optional[Dict[str, Optional[str]]] = None
        try:
            if first_setup:
                save_config(config, settings=settings)
                print(f"已保存 {SECRET_FILE}")
            restart_request = _run_application(state, options, project=project, trusted=trusted)
        except ConfigConflictError as exc:
            _fail(str(exc), options, type(exc).__name__)
        finally:
            state.close_memory()
            state.close_knowledge()
            if state.background_delegation is not None:
                state.background_delegation.dispose()
            plugins.close_mcp_sessions()
            shutdown_all_managed_jobs()
            clear_credentials(state.runnable)
    finally:
        if state is None:
            instances_mod.release_lock(writer)
        else:
            state.close_session_writer()
    if restart_request is not None:
        exec_restart(restart_request.get("resume_id"))


def _disable_builtin_completion_menus(container) -> int:
    """关闭 PromptSession 自带的全部补全浮层（CompletionsMenu / MultiColumnCompletionsMenu）。

    注意：`CompletionsMenu` 本身继承自 `ConditionalContainer`，必须先判断菜单类型再剥壳，
    否则会剥到内层 `Window` 而漏关自带单列浮层，导致双补全菜单重叠。
    """
    from prompt_toolkit.layout import FloatContainer
    from prompt_toolkit.layout.menus import CompletionsMenu, MultiColumnCompletionsMenu

    def is_menu(node) -> bool:
        current = node
        while True:
            if isinstance(current, (CompletionsMenu, MultiColumnCompletionsMenu)):
                return True
            if isinstance(current, ConditionalContainer):
                current = current.content
                continue
            return False

    disabled = 0
    visited: set = set()

    def walk(node) -> None:
        nonlocal disabled
        if node is None or id(node) in visited:
            return
        visited.add(id(node))
        if isinstance(node, FloatContainer):
            for item in node.floats:
                if is_menu(item.content):
                    item.content = Window(FormattedTextControl(lambda: FormattedText([])), height=0)
                    disabled += 1
        if hasattr(node, "get_children"):
            for child in node.get_children():
                walk(child)

    walk(container)
    return disabled


def _run_application(
    state: AppState, options: Options, *, project=None, trusted=frozenset()
) -> Optional[Dict[str, Optional[str]]]:
    settings = state.settings
    apply_options(state, options)

    if options.interactive:
        # 许多终端不回 CPR 响应；内联布局不依赖它，默认关闭探测（用户可显式设 0）。
        os.environ.setdefault("PROMPT_TOOLKIT_NO_CPR", "1")

    if options.interactive and state.project_note:
        print(f"{GLYPH['dot']} {state.project_note}")
    degraded = state.degraded_notice() if hasattr(state, "degraded_notice") else ""
    if options.interactive and degraded:
        print(f"{GLYPH['dot']} {degraded}")
    distill_notice = memory_distill_notice(state) if options.interactive else ""
    if options.interactive and distill_notice:
        print(f"{GLYPH['dot']} {distill_notice}")

    if not options.interactive:
        message = read_message(options)
        if not message:
            raise SystemExit("非交互模式需要提示词：aaa -p \"...\" 或从 stdin 传入。")
        images = load_images(options.images)
        sys.exit(run_once(state, message, options.output, images=images))

    # 当前会话状态，只由交互循环更新。
    hud: Dict = {"cost": None, "items": [], "git": None, "usage": (0, 0, 0, 0), "controller": None}
    def display_cwd() -> str:
        """状态条里的当前目录；会话目录可经 `> cd` 迁移，每次渲染现取。"""
        cwd = os.getcwd()
        home = str(Path.home())
        return "~" + cwd[len(home):] if cwd == home or cwd.startswith(home + os.sep) else cwd

    def status_line(width: int) -> FormattedText:
        channel, model = state.selection()
        window = state.window()
        sandbox_ok = state.sandbox_probe().available if hasattr(state, "sandbox_probe") else True
        if hasattr(state, "status_model_parts"):
            model_text, thinking_level = state.status_model_parts()
        elif hasattr(state, "status_model_label"):
            model_text, thinking_level = state.status_model_label(), ""
        else:
            model_text, thinking_level = f"{model.id} ({channel.name or channel.id})", ""
        motion = "none" if os.environ.get("NO_COLOR") else str(settings.get("ui.motion"))
        active_ctrl = hud.get("controller")
        pulse_phase = (
            time.monotonic()
            if (
                active_ctrl is not None
                and active_ctrl.busy
                and active_ctrl.approval is None
                and motion == "full"
                and not theme_state["low"]
            )
            else None
        )
        detail = settings.get("ui.status_detail")
        return FormattedText(editor_status(
            width,
            logo=str(settings.get("ui.logo") or "α"),
            work_mode=getattr(state, "work_mode", "default") or "default",
            model=model_text,
            detail=detail,
            warning_ratio=settings.get("ui.context_warning_ratio"),
            cwd=ellipsize(display_cwd() if detail else Path.cwd().name or os.sep,
                          int(settings.get("ui.toolbar_width"))),
            git=hud["git"],
            usage=hud["usage"] if settings.get("ui.token_counters") else None,
            tokens=state.context_tokens,
            window=window,
            compact_at=compact_threshold(window, settings) if state.context_tokens is not None else 0,
            bar_min=int(settings.get("ui.bar_min_width")),
            bar_max=int(settings.get("ui.bar_max_width")),
            mode=state.mode,
            approval=getattr(state, "approval", APPROVAL_ON_REQUEST),
            sandbox_available=sandbox_ok,
            unsandboxed_trusted=bool(
                not sandbox_ok
                and callable(getattr(state, "has_unsandboxed_session_grant", None))
                and state.has_unsandboxed_session_grant()
            ),
            thinking=thinking_level,
            thinking_phase=pulse_phase,
            theme=theme_state["current"],
            truecolor=not theme_state["low"] and not os.environ.get("NO_COLOR"),
        ))

    def panel_lines() -> FormattedText:
        """扩展面板插槽：活动面板的渲染行；渲染异常降级为一行提示。"""
        registry = getattr(state, "extension_registry", None)
        name = getattr(registry, "active_panel", None)
        spec = registry.panel(name) if (registry is not None and name) else None
        if spec is None:
            return FormattedText([])
        _, model = state.selection()
        view = {
            "mode": state.mode,
            "model": model.id,
            "session_id": state.session_id,
            "cwd": os.getcwd(),
        }
        try:
            lines = list(spec.render(view))[:8]
        except Exception:
            logger.exception("扩展面板 %s 渲染失败", spec.name)
            lines = [f"面板 {spec.name} 渲染失败（详见日志）"]
        return FormattedText([("class:status.hint", f" {spec.title}│ {ln}") for ln in lines])

    if settings.get("ui.banner_enabled"):
        print(f"欢迎使用 aaa · {sanitize(os.getcwd())}")
    # 启动信息与提示行是辅助信息，按主题 muted 置淡（NO_COLOR 时保持纯文本）。
    dim = "" if os.environ.get("NO_COLOR") else token_ansi("muted", str(settings.get("ui.theme")))
    reset = "\x1b[0m" if dim else ""
    if settings.get("ui.startup_info"):
        print()
        for line in state.startup_lines():
            print(f"{dim}{line}{reset}" if dim else line)
    hint = "试试「帮我整理这个文件夹里的资料」。"
    print(f"{dim}{hint}{reset}" if dim else hint)
    theme_state = {"current": str(settings.get("ui.theme")), "low": False}

    def apply_cursor(theme: str) -> None:
        """光标色随主题 token；`default` 恢复终端默认，不硬编码颜色。"""
        color = str(THEME_TOKENS.get(theme, THEME_TOKENS["default"]).get("cursor", "default"))
        if not color or color == "default":
            reset_cursor_color()
        else:
            set_cursor_color(color)

    named: set = set()
    restart_state: Dict[str, Optional[str]] = {"requested": "", "resume_id": None}

    async def interactive(terminal_input) -> None:
        kb = KeyBindings()
        controller = None
        coordinator: Optional[InteractiveCoordinator] = None
        tool_details = ToolDetails()
        approval_ui = ApprovalSelection()
        approval_choices = (("批准", True), ("本会话总是允许", ALWAYS_ALLOW), ("拒绝", False))

        def _approval_choices(approval) -> tuple:
            """越界动作不提供「本会话总是允许」；无系统隔离常规前台命令可提供本会话放行。"""
            if approval is not None and getattr(approval, "allow_session_unsandboxed", False):
                return (
                    ("仅批准本次", True),
                    ("本会话信任常规命令执行（无系统隔离）", TRUST_UNSANDBOXED_SESSION),
                    ("拒绝", False),
                )
            if approval is not None and getattr(approval, "allow_always", True):
                return approval_choices
            return approval_choices[:1] + approval_choices[2:]

        def approval_active() -> bool:
            active = controller is not None and controller.approval is not None
            if not active:
                approval_ui.cancel_timer()
            return active

        approval_filter = Condition(approval_active)
        deferred_reject = _DeferredReject()

        # 计划审查面板：复用审批面板的选择状态（含 500ms 防误触挂载保护）。
        PLAN_CHOICES = ("执行当前会话", "清空上下文并执行", "留在 Plan 模式继续规划", "退出 Plan 模式但不执行")

        def plan_active() -> bool:
            return controller is not None and controller.plan_proposal is not None

        plan_filter = Condition(plan_active)
        plan_ui = ApprovalSelection()

        def sync_plan_selection() -> None:
            plan_ui.sync(controller.plan_proposal)

        def sync_approval() -> None:
            approval_ui.sync(controller.approval if controller is not None else None, on_ready=invalidate)

        paste_files = paste_mod.TempPasteFiles()
        paste_ui = {"pending": None, "index": 0, "swallow_until": 0.0}
        paste_filter = Condition(lambda: paste_ui["pending"] is not None)
        swallow_filter = Condition(lambda: time.monotonic() < float(paste_ui["swallow_until"]))
        accepted_submission = {"value": None}
        paste_guard = None  # 在 PromptSession 建好后绑定，回调按调用时解析

        def paste_conflict_active() -> bool:
            return approval_active() or plan_active() or tool_details.expanded

        def cancel_paste_with_notice(message: Optional[str] = None) -> None:
            if paste_ui["pending"] is None:
                return
            paste_ui["pending"] = None
            print(
                f"{GLYPH['dot']} "
                + (message or "当前有审批或面板占用按键，本次粘贴已取消，请处理后再粘贴。")
            )

        def apply_paste_action(action: str, pending: paste_mod.PendingPaste, *, from_menu: bool) -> bool:
            """把一段待决粘贴落地；文件写入失败且来自菜单时保留待决供重新选择。"""
            if action == "file":
                try:
                    path = paste_files.save(pending.text)
                except OSError as exc:
                    print(f"{GLYPH['fail']} 保存粘贴文件失败：{exc}")
                    return not from_menu
                paste_ui["pending"] = None
                paste_guard.insert_file(str(path), pending.lines, pending.chars)
                print(f"{GLYPH['dot']} 粘贴文本已保存到 {path}")
            elif action == "fold":
                paste_ui["pending"] = None
                paste_guard.insert_fold(pending.text, pending.lines, pending.chars)
            else:
                paste_ui["pending"] = None
                paste_guard.buffer.insert_text(pending.text)
            if session is not None:
                session.app.invalidate()
            return True

        def sync_paste_conflict() -> None:
            if paste_ui["pending"] is not None and (approval_active() or plan_active()):
                cancel_paste_with_notice()

        approval_size = {"rows": 0, "visible": False}

        def approval_rows() -> FormattedText:
            """审批卡片以通俗中文显示动作、目标与风险摘要，防误触等待可见反馈，窄屏优先保选项。"""
            sync_approval()
            approval = controller.approval
            size = session.app.output.get_size()
            cap = max(0, size.rows - 4 - (3 if tool_details.expanded else 0))
            choices = _approval_choices(approval)
            required = len(choices) + 2
            approval_size["visible"] = cap >= required
            if not approval_size["visible"]:
                lines = [[("class:picker.hint", "窗口太矮，放大后才能批准；Esc 拒绝")]]
            else:
                title, target, risk_lines = format_approval_card(
                    approval.name if approval is not None else "",
                    approval.args if approval is not None else None,
                    getattr(approval, "description", None) if approval is not None else None,
                    allow_session_unsandboxed=bool(getattr(approval, "allow_session_unsandboxed", False)),
                )
                desc_lines: List[str] = []
                if target:
                    desc_lines.extend(wrap(f"目标：{target}", size.columns))
                for risk in risk_lines:
                    desc_lines.extend(wrap(risk, size.columns))
                budget = cap - required
                shown = desc_lines[:budget]
                if len(desc_lines) > budget and budget:
                    shown = desc_lines[:budget - 1] + ["… 按 Ctrl-O 查看完整详情"]
                lines = [[("class:picker.title", f"确认操作：{title}")]]
                lines.extend([[("class:picker.description", line)] for line in shown])
                for index, (label, _) in enumerate(choices):
                    selected = index == approval_ui.index
                    lines.append([
                        ("class:picker.pointer" if selected else "", GLYPH["pointer"] + " " if selected else "  "),
                        ("class:picker.selected" if selected else "class:picker.description", label),
                    ])
                hint = approval_ui.arm_hint() or "↑↓ 选择 · Enter 确认 · Esc 拒绝 · Ctrl-O 详情"
                hint_style = "class:status.mode.danger" if approval_ui.blocked_notice else "class:picker.hint"
                lines.append([(hint_style, ellipsize(hint, size.columns))])
            approval_size["rows"] = len(lines)
            fragments = []
            for index, line in enumerate(lines):
                if index:
                    fragments.append(("", "\n"))
                fragments.extend(line)
            return FormattedText(fragments)

        @kb.add("up", filter=approval_filter, eager=True)
        def _(event) -> None:
            sync_approval()
            approval_ui.move(-1, len(_approval_choices(controller.approval if controller is not None else None)))

        @kb.add("down", filter=approval_filter, eager=True)
        def _(event) -> None:
            sync_approval()
            approval_ui.move(1, len(_approval_choices(controller.approval if controller is not None else None)))

        @kb.add("enter", filter=approval_filter, eager=True)
        def _(event) -> None:
            sync_approval()
            data = getattr(event.key_sequence[-1], "data", None) if event.key_sequence else None
            if not is_shift_enter(data):
                # Alt+Enter 的后半：前面那下 Esc 没有拒绝审批。Shift+Enter 只是换行，不算。
                deferred_reject.cancel()
            approval = controller.approval if controller is not None else None
            is_ready = approval_ui.ready() and approval_size["visible"]
            if (
                not is_shift_enter(data)
                and not event.current_buffer.text.strip()
                and not approval_ui.ready()
                and approval_size["visible"]
            ):
                approval_ui.mark_blocked()
                event.app.invalidate()
                return
            approval_enter(
                event.current_buffer,
                data,
                is_ready,
                _approval_choices(approval)[approval_ui.index][1],
                controller.answer,
            )

        @kb.add("escape", filter=approval_filter, eager=True)
        def _(event) -> None:
            # 审批挂起期间若已打开详情抽屉，Esc 优先收起抽屉，避免误拒审批。
            if tool_details.expanded:
                tool_details.toggle()
                event.app.invalidate()
                return
            if event.current_buffer.text.lstrip().startswith(">"):
                # 草稿是透传时 Alt+Enter 也是 Esc 加 Enter：Esc 这一下先不拒绝，给随后的 Enter 撤销的机会。
                deferred_reject.schedule(controller)
                return
            controller.answer(False)

        @kb.add("c-c", filter=approval_filter, eager=True)
        def _(event) -> None:
            buffer = event.current_buffer
            if buffer.text:
                buffer.reset()
            else:
                controller.answer(False)

        @kb.add("pageup", filter=approval_filter & Condition(lambda: not tool_details.expanded), eager=True)
        @kb.add("pagedown", filter=approval_filter & Condition(lambda: not tool_details.expanded), eager=True)
        def _(event) -> None:
            """审批期间不把 PageUp/PageDown 交给历史，避免替换草稿。"""

        review_filter = plan_filter

        # 计划审查面板的选择状态与键位。
        for attribute, panel_filter, panel_ui, choices_of, choose in (
            ("plan_proposal", plan_filter, plan_ui, lambda: PLAN_CHOICES,
             lambda index: coordinator.plan_choice(index)),
        ):
            def sync_selection(ui=panel_ui, name=attribute) -> None:
                ui.sync(getattr(controller, name))

            @kb.add("up", filter=panel_filter & ~approval_filter & ~paste_filter, eager=True)
            def _(event, ui=panel_ui, choices=choices_of, sync=sync_selection) -> None:
                sync()
                ui.move(-1, len(choices()))

            @kb.add("down", filter=panel_filter & ~approval_filter & ~paste_filter, eager=True)
            def _(event, ui=panel_ui, choices=choices_of, sync=sync_selection) -> None:
                sync()
                ui.move(1, len(choices()))

            @kb.add("enter", filter=panel_filter & ~approval_filter & ~paste_filter, eager=True)
            def _(event, ui=panel_ui, pick=choose) -> None:
                data = getattr(event.key_sequence[-1], "data", None) if event.key_sequence else None
                if is_shift_enter(data):
                    event.current_buffer.insert_text("\n")
                    return
                buffer = event.current_buffer
                if buffer.text.strip():
                    # 草稿非空：按普通提交处理；dispatch 会先关闭面板并清除待确认提议。
                    buffer.validate_and_handle()
                    return
                if not ui.ready():
                    return
                pick(ui.index)

            @kb.add("escape", filter=panel_filter & ~approval_filter & ~paste_filter, eager=True)
            def _(event, pick=choose) -> None:
                # Esc 等同第 3 项：留在当前模式继续修改 / 保留当前目标。
                pick(2)

        paste_key_filter = paste_filter & ~approval_filter & ~review_filter & Condition(
            lambda: not tool_details.expanded
        )

        def _paste_menu_fits() -> bool:
            return paste_menu_fits()

        @kb.add("up", filter=paste_key_filter, eager=True)
        def _(event) -> None:
            if paste_ui["pending"] is None or not _paste_menu_fits():
                return
            count = len(paste_mod.PASTE_CHOICES)
            paste_ui["index"] = (paste_ui["index"] - 1) % count
            event.app.invalidate()

        @kb.add("down", filter=paste_key_filter, eager=True)
        def _(event) -> None:
            if paste_ui["pending"] is None or not _paste_menu_fits():
                return
            count = len(paste_mod.PASTE_CHOICES)
            paste_ui["index"] = (paste_ui["index"] + 1) % count
            event.app.invalidate()

        @kb.add("enter", filter=paste_key_filter, eager=True)
        def _(event) -> None:
            data = getattr(event.key_sequence[-1], "data", None) if event.key_sequence else None
            if is_shift_enter(data):
                return
            pending = paste_ui["pending"]
            if pending is None or not _paste_menu_fits():
                return
            action = paste_mod.PASTE_CHOICES[paste_ui["index"]][0]
            apply_paste_action(action, pending, from_menu=True)

        @kb.add("escape", filter=paste_key_filter, eager=True)
        def _(event) -> None:
            cancel_paste_with_notice("已放弃本次粘贴。")
            # Alt+Enter/Alt+Up 以 Esc 加下一键到达：吞掉随后立刻到达的那一键，避免误提交或翻历史。
            paste_ui["swallow_until"] = time.monotonic() + 0.15

        @kb.add("c-c", filter=paste_key_filter, eager=True)
        def _(event) -> None:
            cancel_paste_with_notice("已放弃本次粘贴。")

        @kb.add("enter", filter=swallow_filter & ~paste_filter, eager=True)
        @kb.add("up", filter=swallow_filter & ~paste_filter, eager=True)
        def _(event) -> None:
            paste_ui["swallow_until"] = 0.0

        def _ignore_paste_key(event) -> None:
            return None

        for _key in (
            "c-j", "c-d", "c-g", "c-o", "tab", "s-tab", "left", "right",
            "home", "end", "pageup", "pagedown", "delete", "backspace",
            "c-a", "c-b", "c-e", "c-f", "c-k", "c-u", "c-w", "c-y", "c-z",
            "c-t", "c-x", "c-v", "c-q", "c-r", "c-s", "c-l", "c-n", "c-p",
            "c-delete", "c-left", "c-right", "c-home", "c-end", "insert",
            "s-left", "s-right", "s-up", "s-down",
        ):
            kb.add(_key, filter=paste_key_filter, eager=True)(_ignore_paste_key)

        @kb.add(Keys.BracketedPaste)
        def _(event) -> None:
            data = event.data or ""
            if not data:
                return
            text = paste_mod.normalize_paste(data)
            if not text:
                return
            if paste_ui["pending"] is not None:
                print(f"{GLYPH['dot']} 请先处理当前粘贴选择。")
                return
            file_reference = pasted_file_reference(text)
            if file_reference is not None:
                paste_guard.insert_ref(file_reference)
                return
            lines_threshold = int(settings.get("ui.paste_trigger_lines"))
            chars_threshold = int(settings.get("ui.paste_trigger_chars"))
            if not paste_mod.is_large_paste(text, lines_threshold, chars_threshold):
                paste_guard.buffer.insert_text(text)
                return
            lines, chars, nbytes = paste_mod.paste_stats(text)
            pending = paste_mod.PendingPaste(text, lines, chars, nbytes)
            mode = str(settings.get("ui.paste_mode"))
            default_action = str(settings.get("ui.paste_default"))
            if mode == "silent":
                apply_paste_action(default_action, pending, from_menu=False)
                return
            if paste_conflict_active():
                print(f"{GLYPH['dot']} 当前有审批或面板占用按键，本次粘贴已取消，请处理后再粘贴。")
                return
            event.current_buffer.cancel_completion()
            actions = [item[0] for item in paste_mod.PASTE_CHOICES]
            paste_ui["index"] = actions.index(default_action) if default_action in actions else 0
            paste_ui["pending"] = pending
            event.app.invalidate()

        SPINNER_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
        motion_state = {"frame": 0, "task": None}

        def _motion_glyph(motion: str) -> str:
            if motion == "full":
                return SPINNER_FRAMES[motion_state["frame"] % len(SPINNER_FRAMES)]
            return GLYPH["working"]

        def activity() -> str:
            if controller is None:
                return ""
            motion = "none" if os.environ.get("NO_COLOR") else str(settings.get("ui.motion"))
            parts = []
            if controller.compacting:
                parts.append(
                    f"{_motion_glyph(motion)} {COMPACTION_LABEL} · "
                    f"{controller.compaction_elapsed_seconds()}s"
                )
            elif controller.phase == "stopping":
                parts.append(f"{_motion_glyph(motion)} {controller.stopping_label()} · {controller.elapsed_seconds()}s")
            elif controller.busy and controller.approval is None:
                # stage 由事件显式迁移（controller._track_tools），这里只做状态名到文案的映射。
                label = STAGE_LABELS.get(controller.stage)
                if controller.stage == "tooling":
                    label = tool_action(controller.current_tool) if controller.current_tool else TOOL_FALLBACK_LABEL
                elif controller.stage == "activity":
                    # 轮末活动标签（压缩上下文 / 整理记忆 / 压缩工具结果 / 钩子名）
                    label = controller.current_activity or "正在收尾…"
                parts.append(f"{_motion_glyph(motion)} {label} · {controller.elapsed_seconds()}s")
            if controller.queue:
                parts.append(f"排队 {len(controller.queue)}")
            counts = controller.background_counts()
            if counts and (counts.get("running") or counts.get("pending")):
                parts.append(f"⑂ 后台 {counts['running']}/{counts['pending']}")
            return " · ".join(parts)

        async def _motion_tick() -> None:
            """低帧率刷新：full 步进 spinner 帧（~8fps），reduced 仅按秒更新耗时。"""
            try:
                while True:
                    motion = "none" if os.environ.get("NO_COLOR") else str(settings.get("ui.motion"))
                    if controller is None or not controller.busy or controller.approval is not None or motion == "none":
                        return
                    if motion == "full":
                        motion_state["frame"] += 1
                    invalidate()
                    await asyncio.sleep(0.125 if motion == "full" else 1.0)
            finally:
                motion_state["task"] = None

        def sync_motion() -> None:
            if (motion_state["task"] is None and controller is not None and controller.busy
                    and controller.approval is None and not os.environ.get("NO_COLOR")
                    and str(settings.get("ui.motion")) != "none"):
                motion_state["task"] = asyncio.ensure_future(_motion_tick())

        idle_hint_text = idle_editor_hint()

        def editor_hint() -> FormattedText:
            if is_done() or controller is None or controller.phase == "stopping" or controller.compacting:
                return FormattedText([])
            if paste_ui["pending"] is not None:
                return FormattedText([])
            if controller.approval is not None:
                text = "↑↓ 选择 · Enter 确认 · Esc 拒绝"
            elif controller.busy:
                text = "Enter 插话 · Alt+Enter 排队 · Esc 打断" if session.default_buffer.text.strip() else "Esc 打断"
            else:
                text = idle_hint_text
            return FormattedText([("class:status.hint", " " + text)])

        def invalidate() -> None:
            session.app.invalidate()

        @kb.add("c-o", filter=~approval_filter & ~paste_filter)
        def _(event) -> None:
            if not tool_details.toggle():
                print(f"{GLYPH['dot']} 暂无本轮详情。")
            elif tool_details.expanded and detail_height() == 0:
                tool_details.toggle()
                print(f"{GLYPH['dot']} 窗口太矮：收起草稿或放大窗口后再按 Ctrl-O。")
            event.app.invalidate()

        @kb.add("c-o", filter=approval_filter)
        def _(event) -> None:
            """审批挂起期间展开/收起本轮详情，不退出、不拒绝当前审批。"""
            if not tool_details.toggle():
                print(f"{GLYPH['dot']} 暂无本轮详情。")
            event.app.invalidate()

        details_open = Condition(lambda: tool_details.expanded)

        @kb.add("up", filter=details_open & ~approval_filter & ~review_filter & ~paste_filter, eager=True)
        def _(event) -> None:
            tool_details.scroll_lines(-1)
            event.app.invalidate()

        @kb.add("down", filter=details_open & ~approval_filter & ~review_filter & ~paste_filter, eager=True)
        def _(event) -> None:
            tool_details.scroll_lines(1)
            event.app.invalidate()

        @kb.add("left", filter=details_open & ~review_filter & ~paste_filter, eager=True)
        def _(event) -> None:
            tool_details.step(-1)
            event.app.invalidate()

        @kb.add("right", filter=details_open & ~review_filter & ~paste_filter, eager=True)
        def _(event) -> None:
            tool_details.step(1)
            event.app.invalidate()

        @kb.add("pageup", filter=details_open & ~paste_filter, eager=True)
        def _(event) -> None:
            tool_details.scroll(-1)
            event.app.invalidate()

        @kb.add("pagedown", filter=details_open & ~paste_filter, eager=True)
        def _(event) -> None:
            tool_details.scroll(1)
            event.app.invalidate()

        @kb.add("escape", filter=~approval_filter & ~review_filter & ~paste_filter)
        def _(event) -> None:
            if event.current_buffer.complete_state:
                event.current_buffer.cancel_completion()
            elif tool_details.expanded:
                tool_details.toggle()
                event.app.invalidate()
            elif controller.compacting:
                # 压缩任务不可中断：不打断、不停目标、不提示假取消。
                return
            elif controller.busy:
                # Esc 只打断：草稿原样留在编辑器，绝不读取或清空；温和插话挂起时升级为立即打断。
                if state.goal is not None and state.goal.status == STATUS_ACTIVE:
                    try:
                        state.pause_goal("user")
                        print(f"{GLYPH['dot']} 目标已暂停")
                    except Exception as exc:
                        logger.exception("pausing goal on cancel failed")
                        print(f"{GLYPH['fail']} 暂停目标失败：{exc}")
                elif (spec := state.work_mode_spec(state.work_mode)) and spec.runtime:
                    try:
                        work_command(state, "pause")
                    except Exception as exc:
                        logger.exception("pausing work mode failed")
                        print(f"{GLYPH['fail']} 暂停工作模式失败：{exc}")
                controller.cancel()


        @kb.add(
            "backspace",
            filter=~approval_filter & ~review_filter & ~paste_filter,
            save_before=lambda e: not e.is_repeat,
        )
        def _(event) -> None:
            # prompt_toolkit 只在插入文字时触发 complete_while_typing；删除后手动补一次补全。
            buffer = event.current_buffer
            before = buffer.text
            get_by_name("backward-delete-char").call(event)
            if buffer.text != before:
                buffer.start_completion(select_first=False)

        @kb.add("tab", filter=~approval_filter & ~paste_filter)
        def _(event) -> None:
            # 初始未选态补全：优先补历史灰色建议（buffer.suggestion）；有补全菜单但尚未
            # 选中任何项（complete_index is None）且无历史建议时，插入当前候选的命令名。
            # 已进入候选循环（↓ 选择过）后 Tab 仍无操作，候选循环等既有设计不动。
            buffer = event.current_buffer
            state = buffer.complete_state
            suggestion = buffer.suggestion
            if (suggestion and buffer.cursor_position == len(buffer.text)
                    and (state is None or state.complete_index is None)):
                buffer.insert_text(suggestion.text)
            elif state and state.complete_index is None and state.completions:
                buffer.apply_completion(state.completions[0])

        @kb.add("s-tab", filter=~approval_filter & ~paste_filter)
        def _(event) -> None:
            if controller.busy:
                print(f"{GLYPH['dot']} 运行中不能切换工作模式，请空闲后重试。")
                return
            if len([m for m in state.work_modes if m.enabled]) < 2:
                return
            try:
                target = state.cycle_work_mode()
            except ValueError as exc:
                print(f"{GLYPH['fail']} {exc}")
                return
            print(f"{GLYPH['ok']} 工作模式：{target}")
            session.completer = state.completer
            event.app.invalidate()

        @kb.add("c-j", filter=~approval_filter & ~paste_filter)
        def _(event) -> None:
            event.current_buffer.insert_text("\n")

        @kb.add("enter", filter=~approval_filter & ~review_filter & ~paste_filter)
        def _(event) -> None:
            data = getattr(event.key_sequence[-1], "data", None) if event.key_sequence else None
            known = {item[0][1:] for item in COMMANDS} | set(state.plugin_commands)
            enter_action(event.current_buffer, data, known)

        cleared: List[str] = []
        last_interrupt = [0.0]

        @kb.add("c-c", filter=~approval_filter & ~paste_filter)
        def _(event) -> None:
            """Ctrl-C：清草稿可召回；900ms 内再次按下才退出。"""
            buffer = event.current_buffer
            now = time.monotonic()
            window = float(settings.get("ui.exit_confirm_window"))
            if buffer.text:
                cleared.append(paste_guard.expand_text(buffer.text))
                buffer.reset()
                print(f"{GLYPH['dot']} 已清空草稿；按 Up 取回")
                last_interrupt[0] = 0.0
                return
            if now - last_interrupt[0] <= window:
                event.app.exit(exception=EOFError())
                return
            last_interrupt[0] = now
            print(f"{GLYPH['dot']} 再按一次 Ctrl-C 退出")

        @kb.add("up", filter=~approval_filter & ~review_filter & ~details_open & ~paste_filter)
        def _(event) -> None:
            buffer = event.current_buffer
            if buffer.complete_state:
                buffer.complete_previous()
                return
            if buffer.text or not cleared:
                buffer.history_backward()
                return
            buffer.insert_text(cleared.pop())

        @kb.add("c-g", filter=~approval_filter & ~paste_filter)
        def _(event) -> None:
            buffer = event.current_buffer
            original = buffer.text
            expanded = paste_guard.expand_text(original)

            async def edit_draft() -> None:
                path = None
                try:
                    fd, path = tempfile.mkstemp(suffix=".md")
                    with os.fdopen(fd, "w", encoding="utf-8") as file:
                        file.write(expanded)
                    editor = shlex.split(os.environ.get("VISUAL") or os.environ.get("EDITOR") or "vi")
                    async with in_terminal():
                        result = await asyncio.to_thread(subprocess.run, [*editor, path], check=False)
                    if result.returncode:
                        print(f"{GLYPH['fail']} 编辑器退出码 {result.returncode}，草稿未改变。")
                        return
                    with open(path, encoding="utf-8") as file:
                        new_text = file.read()
                    paste_guard.clear()
                    buffer.text = new_text
                except Exception as exc:
                    print(f"{GLYPH['fail']} 编辑器失败：{exc}；草稿未改变。")
                finally:
                    if path is not None:
                        try:
                            os.unlink(path)
                        except OSError:
                            logger.exception("removing editor temporary file failed")

            asyncio.create_task(edit_draft())

        @kb.add("escape", "up", filter=~approval_filter & ~paste_filter)
        def _(event) -> None:
            if event.current_buffer.text:
                print(f"{GLYPH['dot']} 请先处理当前草稿。")
            elif controller.queue:
                text = controller.take_queued(state.session_id)
                if text is None:
                    owners = ", ".join(dict.fromkeys(owner for _, owner in controller.queue))
                    print(f"{GLYPH['dot']} 队列属于会话 {owners}；切回所属会话后按 Alt+Up 取回。")
                else:
                    event.current_buffer.insert_text(text)

        @kb.add("escape", "enter", filter=~approval_filter & ~paste_filter)
        def _(event) -> None:
            """运行中把草稿排队（等待中的轮次结束后自动执行）。"""
            raw_text = event.current_buffer.text
            text = raw_text.strip()
            if text == "/exit":
                event.app.exit(result=text)
                return
            if not controller.busy and not controller.queue:
                print(f"{GLYPH['dot']} 空闲时无需排队，Enter 直接执行。")
                return
            if not text:
                print(f"{GLYPH['dot']} 草稿为空，没有可排队的消息。")
                return
            if event.current_buffer.complete_state:
                event.current_buffer.cancel_completion()
            submission = paste_guard.submission(raw_text)
            coordinator.dispatch(raw_text, queue_only=True, submission=submission)
            event.current_buffer.reset()

        @kb.add("c-d", filter=~approval_filter & ~paste_filter)
        def _(event) -> None:
            if event.current_buffer.text:
                event.current_buffer.delete()
            elif not controller.busy:
                event.app.exit(exception=EOFError())

        cli_output = create_output()
        depth = banner_view._color_depth(cli_output)
        theme_state["low"] = depth is None or depth in (ColorDepth.DEPTH_1_BIT, ColorDepth.DEPTH_4_BIT)
        try:
            cli_output.default_color_depth = (
                ColorDepth.DEPTH_1_BIT if os.environ.get("NO_COLOR") else
                ColorDepth.DEPTH_4_BIT if theme_state["low"] or theme_state["current"] == "ansi" else depth
            )
        except AttributeError:
            pass
        apply_cursor(theme_state["current"] if not theme_state["low"] else "ansi")
        def expand_history_text(string: str) -> str:
            sub = accepted_submission["value"]
            if sub is not None and sub.raw_text == string:
                return sub.expanded_text
            return string

        prediction_store = PredictionStore()
        prediction_auto = PredictionAutoSuggest(
            prediction_store,
            AutoSuggestFromHistory(),
            session_id_getter=lambda: state.session_id,
        )

        session = PromptSession(
            input=terminal_input,
            output=cli_output,
            history=PasteAwareFileHistory(str(HISTORY_FILE), expand_history_text),
            auto_suggest=prediction_auto,
            completer=state.completer,
            lexer=InputTokenLexer(state.completer),
            complete_while_typing=True,
            reserve_space_for_menu=0,
            style=style_for(theme_state["current"], low_color=theme_state["low"]),
            prompt_continuation=lambda width, *_: "▎ " + " " * max(0, width - 2),
            rprompt=editor_hint,
            key_bindings=kb,
        )
        paste_guard = PasteBufferGuard(session.default_buffer)
        paste_guard.lock_check = lambda: paste_ui["pending"] is not None
        paste_guard.on_edit = lambda: paste_ui.__setitem__("swallow_until", 0.0)
        session.default_buffer.read_only = paste_filter
        original_accept_handler = session.default_buffer.accept_handler

        def accept_with_paste(buffer: Buffer) -> bool:
            accepted_submission["value"] = paste_guard.submission(buffer.text)
            return original_accept_handler(buffer) if original_accept_handler is not None else False

        session.default_buffer.accept_handler = accept_with_paste
        editor = session.layout.current_window
        # 通栏淡底色带：只铺输入区窗口背景，无左右边框字符，复制零污染。
        editor.style = "class:composer.band"
        completion_open = Condition(lambda: session.default_buffer.complete_state is not None)
        # 自建菜单替换自带全部补全浮层（单列与多列）：需要指针、对齐列与滚动条。
        _disable_builtin_completion_menus(session.layout.container)

        def paste_menu_lines():
            pending = paste_ui["pending"]
            if pending is None:
                return []
            columns = max(20, session.app.output.get_size().columns)
            if not paste_menu_fits():
                return [[("class:picker.hint", ellipsize(
                    "窗口太矮，放大后选择 · Esc 放弃本次粘贴", columns,
                ))]]
            lines = [[("class:picker.title", ellipsize(
                f"已粘贴 {pending.lines} 行 · {pending.size_text}", columns,
            ))]]
            for index, (_action, label, description) in enumerate(paste_mod.PASTE_CHOICES):
                selected = index == paste_ui["index"]
                row_style = "class:picker.selected" if selected else "class:picker.description"
                lines.append([
                    ("class:picker.pointer" if selected else "",
                     GLYPH["pointer"] + " " if selected else "  "),
                    (row_style, label),
                    (row_style, f"  {description}"),
                ])
            lines.append([("class:picker.hint", ellipsize(
                "↑↓ 选择 · Enter 确认 · Esc 放弃本次粘贴", columns,
            ))])
            return lines

        def paste_rows() -> FormattedText:
            lines = paste_menu_lines()
            fragments = []
            for index, line in enumerate(lines):
                if index:
                    fragments.append(("", "\n"))
                fragments.extend(line)
            return FormattedText(fragments)

        def paste_menu_fits() -> bool:
            if paste_ui["pending"] is None:
                return False
            size = session.app.output.get_size()
            above = (2 + bool(activity())
                     + (approval_size["rows"] if controller and controller.approval else 0)
                     + (len(plan_lines()) if plan_active() else 0)
                     + (1 if bool(work_mode_badge()) else 0))
            return size.rows - above - 1 - 5 >= 1

        def menu_rows():
            if paste_ui["pending"] is not None:
                return []
            complete_state = session.default_buffer.complete_state
            if complete_state is None or not complete_state.completions:
                return []
            rows = completion_rows(
                complete_state.completions,
                complete_state.complete_index,
                session.app.output.get_size().columns,
                int(settings.get("ui.completion_rows")),
            )

            if session.default_buffer.text == "/":
                rows.append([("class:status.hint", HELP_HINT)])
            return rows

        def menu_text():
            rows = menu_rows()
            fragments = []
            for index, row in enumerate(rows):
                fragments.extend(row)
                if index < len(rows) - 1:
                    fragments.append(("", "\n"))
            return FormattedText(fragments)

        @kb.add("pageup", filter=completion_open & ~details_open & ~approval_filter & ~paste_filter)
        def _(event) -> None:
            event.current_buffer.complete_previous(count=5)

        @kb.add("pagedown", filter=completion_open & ~details_open & ~approval_filter & ~paste_filter)
        def _(event) -> None:
            event.current_buffer.complete_next(count=5)

        def layout_rows() -> tuple[int, int]:
            size = session.app.output.get_size()
            above = (2 + bool(activity())
                     + (approval_size["rows"] if controller and controller.approval else 0)
                     + (len(plan_lines()) if plan_active() else 0)
                     + (1 if bool(work_mode_badge()) else 0))
            # Leave a terminal line outside the active area; long drafts scroll in the editor.
            available = max(
                1,
                size.rows - above - 1 - len(menu_rows()) - len(paste_menu_lines()),
            )
            draft_rows = editor.content.preferred_height(
                max(1, size.columns), available, wrap_lines=True, get_line_prefix=editor.get_line_prefix,
            ) or 1
            return draft_rows, available - draft_rows

        session.app.before_render += lambda app: (
            sync_approval(), approval_rows() if approval_active() else None,
            sync_plan_selection(), sync_paste_conflict(), sync_motion(),
            coordinator.sync_prediction() if coordinator is not None else None,
        )

        def pane_rows() -> int:
            return max(0, layout_rows()[1])

        def detail_height():
            if not tool_details.expanded:
                return 0
            available = min(int(settings.get("ui.tool_detail_lines")), pane_rows())
            return available if available >= 3 else 0

        def visible_todos():
            lines = todo_lines(hud["items"], session.app.output.get_size().columns)
            budget = max(0, pane_rows() - detail_height())
            if len(lines) > budget:
                if not budget:
                    return []
                current = next((line for line in lines if line[0] == "class:todo.in_progress"), None)
                if budget == 1:
                    lines = [current or lines[0]]
                else:
                    kept = lines[:budget - 1]
                    if current and current not in kept:
                        kept[-1] = current
                    lines = [*kept, ("class:todo.pending", ellipsize("… /todos 查看全部", session.app.output.get_size().columns))]
            return lines

        def editor_height() -> Dimension:
            if is_done():
                return Dimension()
            # 菜单收起后，输入区不占用菜单释放的空行。
            draft_rows, _ = layout_rows()
            return Dimension(max=draft_rows)

        editor.height = editor_height

        def formatted_lines(lines):
            return FormattedText([
                (style, text + ("\n" if index < len(lines) - 1 else ""))
                for index, (style, text) in enumerate(lines)
            ])

        todo_view = ConditionalContainer(
            Window(FormattedTextControl(lambda: formatted_lines(visible_todos())), height=lambda: len(visible_todos())),
            filter=~is_done & Condition(lambda: bool(visible_todos())),
        )
        detail_view = ConditionalContainer(
            Window(
                FormattedTextControl(lambda: formatted_lines(tool_details.render(
                    session.app.output.get_size().columns, detail_height(),
                ))),
                height=detail_height,
                wrap_lines=False,
            ),
            filter=~is_done & Condition(lambda: bool(detail_height())),
        )
        activity_view = ConditionalContainer(
            Window(FormattedTextControl(activity, style="class:status.activity"), height=1, wrap_lines=False),
            filter=~is_done & Condition(lambda: bool(activity())),
        )
        approval_view = ConditionalContainer(
            Window(FormattedTextControl(approval_rows), height=lambda: max(approval_size["rows"], 1), wrap_lines=False),
            filter=~is_done & approval_filter,
        )

        def work_mode_badge() -> FormattedText:
            spec = state.work_mode_spec(state.work_mode)
            parts = []
            if (spec is not None and spec.badge and state.work_mode not in ("default", "goal")):
                parts.append(("class:picker.selected", f" {GLYPH['title']} {spec.badge}"))
            goal = state.goal
            if goal is not None and goal.status in (STATUS_ACTIVE, STATUS_PAUSED):
                running = goal.status == STATUS_ACTIVE and not state.goal_clarifying
                elapsed = goal.elapsed_ms
                if running and controller and controller.busy and controller.work_started_at is not None:
                    now = controller.approval_started_at or time.monotonic()
                    elapsed += int((now - controller.work_started_at) * 1000)
                label = "GOAL " + ("运行" if running else "暂停")
                label += f" · 轮次 {goal.turns}/{goal.max_turns} · {format_elapsed(elapsed)}"
                parts.append(("class:picker.selected", f" {GLYPH['title']} {label}"))
            return FormattedText(parts)

        badge_view = ConditionalContainer(
            Window(FormattedTextControl(work_mode_badge), height=1, wrap_lines=False),
            filter=~is_done & Condition(lambda: bool(work_mode_badge())),
        )

        def plan_lines() -> list:
            """计划审查面板的行：标题 + 正文预览 + 四个选项 + 操作提示。"""
            sync_plan_selection()
            proposal = controller.plan_proposal
            columns = max(20, session.app.output.get_size().columns)
            lines = [[("class:picker.title", f"计划 · {proposal.title}")]]
            for ln in [item for item in proposal.content.splitlines() if item.strip()][:2]:
                lines.append([("class:picker.description", ellipsize(sanitize(ln), columns))])
            for index, label in enumerate(PLAN_CHOICES):
                selected = index == plan_ui.index
                lines.append([
                    ("class:picker.pointer" if selected else "", GLYPH["pointer"] + " " if selected else "  "),
                    ("class:picker.selected" if selected else "class:picker.description", label),
                ])
            lines.append([("class:picker.hint", "↑↓ 选择 · Enter 确认 · Esc 继续规划 · 直接输入可放弃本面板")])
            return lines

        def plan_rows() -> FormattedText:
            fragments = []
            for index, line in enumerate(plan_lines()):
                if index:
                    fragments.append(("", "\n"))
                fragments.extend(line)
            return FormattedText(fragments)

        plan_view = ConditionalContainer(
            Window(FormattedTextControl(plan_rows), height=lambda: len(plan_lines()), wrap_lines=False),
            filter=~is_done & plan_filter,
        )

        panel_height = Condition(lambda: bool(panel_lines()))
        panel_view = ConditionalContainer(
            Window(
                FormattedTextControl(panel_lines),
                height=lambda: max(len(panel_lines()), 1), wrap_lines=False,
            ),
            filter=~is_done & panel_height,
        )

        def composer_rule() -> FormattedText:
            """顶部全宽语义细线：全权限或无沙箱降级时切换暖警色，并持续标明无系统隔离。"""
            columns = max(1, session.app.output.get_size().columns)
            sandbox_ok = state.sandbox_probe().available if hasattr(state, "sandbox_probe") else True
            alert = state.mode == MODE_FULL or not sandbox_ok
            style = "class:composer.rule.alert" if alert else "class:composer.rule"
            if not sandbox_ok:
                trusted = bool(
                    callable(getattr(state, "has_unsandboxed_session_grant", None))
                    and state.has_unsandboxed_session_grant()
                )
                label = " 无系统隔离 · 已放行 " if trusted else " 无系统隔离 "
                if columns <= display_width(label):
                    return FormattedText([(style, ellipsize(label.strip(), columns))])
                fill = columns - display_width(label)
                left = min(2, fill)
                right = fill - left
                return FormattedText([(style, "─" * left + label + "─" * right)])
            return FormattedText([(style, "─" * columns)])

        rule_view = ConditionalContainer(
            Window(FormattedTextControl(composer_rule), height=1, wrap_lines=False),
            filter=~is_done,
        )
        status_view = ConditionalContainer(
            Window(
                FormattedTextControl(lambda: status_line(session.app.output.get_size().columns)),
                height=1, wrap_lines=False,
            ),
            filter=~is_done,
        )
        menu_view = ConditionalContainer(
            Window(FormattedTextControl(menu_text), height=lambda: len(menu_rows()), wrap_lines=False),
            filter=~is_done & completion_open,
        )
        paste_view = ConditionalContainer(
            Window(
                FormattedTextControl(paste_rows),
                height=lambda: len(paste_menu_lines()), wrap_lines=False,
            ),
            filter=~is_done & paste_filter,
        )
        # 复用编辑器的绘制与键盘循环，首键撤掉动画并照常送入编辑器。
        frame = [ANSI("")]
        animation_view = Window(FormattedTextControl(lambda: frame[0]), dont_extend_height=True,
                                height=lambda: len(frame[0].value.splitlines()), wrap_lines=False)

        async def play_banner():
            try:
                dirs = (project["animations"], ANIMATIONS_DIR) if project and "animations" in trusted else None
                async for current in banner_view.startup_frames(settings, cli_output, dirs):
                    frame[0] = current
                    invalidate()
            except Exception:
                logger.exception("banner rendering failed")
            finally:
                frame[0] = ANSI("")
                invalidate()

        def start_banner():
            if (settings.get("ui.banner_enabled") and settings.get("ui.banner_animate")
                    and not theme_state["low"] and not os.environ.get("NO_COLOR")):
                task = session.app.create_background_task(play_banner())
                keys = session.app.key_processor.before_key_press

                def stop(_):
                    task.cancel()

                keys += stop
                task.add_done_callback(lambda _: keys.remove_handler(stop))

        session.layout.container = HSplit(
            [
                animation_view, todo_view, detail_view, approval_view, plan_view,
                activity_view, panel_view,
                badge_view, rule_view, status_view,
                session.layout.container, paste_view, menu_view,
            ],
            align=VerticalAlign.TOP,
        )

        def run_report(text: str) -> bool:
            buffer = io.StringIO()
            state.report_lines = []
            try:
                with redirect_stdout(buffer):
                    handled = handle_command(state, text)
                collected = state.report_lines or []
            finally:
                pages = getattr(state, "report_pages", None)
                groups = getattr(state, "report_groups", None)
                state.report_lines = None
                state.report_pages = None
                state.report_groups = None
            lines = collected or buffer.getvalue().rstrip("\n").split("\n")
            if handled and sys.stdout.isatty() and (pages or (lines and lines != [""])):
                try:
                    report_panel.show(text, lines, settings.get("ui.theme"), pages=pages, groups=groups)
                    return handled
                except Exception:
                    logger.exception("report panel failed")
            for item in lines:
                if isinstance(item, list):
                    print("".join(value for _, value in item))
                else:
                    print(item[0] if isinstance(item, tuple) else item)
            return handled

        prefill: List[str] = []

        protocol = images_mod.detect_protocol()
        image_max_bytes = int(settings.get("ui.image_max_kb")) * 1024

        def show_images(paths) -> None:
            """终端内显示本地图片：协议可用则内联，否则打一行占位。"""
            if not paths or not bool(settings.get("ui.images")):
                return
            for path in paths:
                try:
                    data = path.read_bytes()
                except OSError:
                    continue
                if len(data) > image_max_bytes:
                    print_formatted_text(f"[图片] {path.name} 超过 {settings.get('ui.image_max_kb')}KB，未内联显示")
                    continue
                if protocol is None:
                    print_formatted_text(images_mod.label(path, data))
                    continue
                columns = session.app.output.get_size().columns
                sequence = (
                    images_mod.encode_iterm2(data, path.name, columns)
                    if protocol == images_mod.ITERM2
                    else images_mod.encode_kitty(data, columns)
                )
                session.app.output.write_raw(sequence + "\n")
            session.app.invalidate()

        def show_media_images(media_items, *, seen: Optional[set] = None) -> None:
            """展示 Agno 工具/回复附带的 Image 列表（支持本地路径与原始字节）。"""
            if not media_items or not bool(settings.get("ui.images")):
                return
            paths: List[Path] = []
            shown = seen if seen is not None else set()
            for item in media_items:
                fp = getattr(item, "filepath", None)
                if fp:
                    path = Path(str(fp))
                    if path.is_file() and path not in shown:
                        shown.add(path)
                        paths.append(path)
                        continue
                raw = getattr(item, "content", None)
                if isinstance(raw, (bytes, bytearray)) and raw:
                    data = bytes(raw)
                    name = str(getattr(item, "id", None) or "image.png")
                    if len(data) > image_max_bytes:
                        print_formatted_text(f"[图片] {name} 超过 {settings.get('ui.image_max_kb')}KB，未内联显示")
                        continue
                    if protocol is None:
                        print_formatted_text(images_mod.label(Path(name), data))
                        continue
                    columns = session.app.output.get_size().columns
                    sequence = (
                        images_mod.encode_iterm2(data, name, columns)
                        if protocol == images_mod.ITERM2
                        else images_mod.encode_kitty(data, columns)
                    )
                    session.app.output.write_raw(sequence + "\n")
                    session.app.invalidate()
            if paths:
                show_images(paths)

        class AppRenderer(HumanEmitter):
            """事件先更新 HUD，再按统一渲染输出。"""

            def __init__(self) -> None:
                super().__init__(
                    theme=lambda: str(settings.get("ui.theme")),
                    settings_get=settings.get,
                )

            def _write(self, text: str) -> None:
                # Only renderer-owned ANSI reaches the formatted terminal sink.
                with set_app(session.app):
                    print_formatted_text(ANSI(text), end="", output=session.app.output)

            def _terminal_width(self) -> int:
                return session.app.output.get_size().columns

            def preview_approval(self, name, args, description=None, *, allow_session_unsandboxed=False) -> None:
                tool_details.update("approval", tool=name, args=args, description=description)
                super().preview_approval(
                    name, args, description, allow_session_unsandboxed=allow_session_unsandboxed,
                )

            def event(self, kind: str, **data) -> None:
                tool_details.update(kind, **data)
                if kind == "tool_done" and str(data.get("tool", "")).startswith("todo") and isinstance(data.get("result"), str):
                    try:
                        payload = json.loads(data["result"])
                        if payload.get("ok") and isinstance(payload.get("todos"), list):
                            hud["items"] = normalize(payload["todos"])
                    except (ValueError, TypeError):
                        pass
                if kind == "media_images":
                    show_media_images(data.get("images"))
                    return
                if kind != "model_start":
                    super().event(kind, **data)
                if kind == "tool_done" and not data.get("error"):
                    found = images_mod.find_image_paths(
                        str(data.get("result") or ""), max_bytes=image_max_bytes,
                    )
                    if found:
                        show_images(found)
                    if data.get("images"):
                        show_media_images(data.get("images"), seen=set(found))

        renderer = AppRenderer()

        def apply_theme() -> None:
            """`ui.theme` 即时生效：重建样式对象、同步光标色与 Markdown 主题，不重建 Agent。"""
            theme = str(settings.get("ui.theme"))
            if theme == theme_state["current"]:
                return
            theme_state["current"] = theme
            try:
                cli_output.default_color_depth = (
                    ColorDepth.DEPTH_1_BIT if os.environ.get("NO_COLOR") else
                    ColorDepth.DEPTH_4_BIT if theme_state["low"] or theme == "ansi" else depth
                )
            except AttributeError:
                pass
            session.app.style = style_for(theme, low_color=theme_state["low"])
            renderer.markdown.retarget(markdown_theme(theme), code_theme_for(theme))
            apply_cursor(theme if not theme_state["low"] else "ansi")
            session.app.invalidate()

        class _PromptSessionUI:
            """把 prompt_toolkit 会话细节收口成窄 SessionUI 适配器。"""

            def invalidate(self) -> None:
                invalidate()

            def prefill_text(self, text: str) -> None:
                prefill.append(text)

            def clear_screen(self) -> None:
                clear_terminal()

            def clear_tool_details(self) -> None:
                tool_details.clear()

            def clear_suggestion(self) -> None:
                session.default_buffer.suggestion = None

            def apply_prediction(self, store: PredictionStore, session_id: str) -> None:
                apply_prediction_suggestion(session.default_buffer, store, session_id=session_id)

            def has_draft(self) -> bool:
                return bool(session.default_buffer.text.strip())

            def write_recap(self, text: str) -> None:
                dim = "" if os.environ.get("NO_COLOR") else token_ansi(
                    "muted", theme_state["current"], italic=True,
                )
                line = f"※ recap: {sanitize(text)}"
                renderer._write(f"{dim}{line}\x1b[0m\n" if dim else f"{line}\n")

            def sync_completer(self) -> None:
                session.completer = state.completer
                session.lexer.follow(state.completer)

            def run_report(self, text: str) -> bool:
                return run_report(text)

            def choose_fork_turn(self, turns):
                picked = picker.choose(
                    "回到哪一句之前",
                    [picker.Item(turn, f"{turn.number}  {' '.join(turn.text.split())}") for turn in turns],
                    subtitle="Enter 选择 · Esc 取消",
                    theme=str(settings.get("ui.theme")),
                )
                if picked in (picker.BACK, picker.ABORT):
                    return None
                return picked

            def force_exit(self) -> None:
                force_exit(state)

            def request_restart(self, resume_id: Optional[str]) -> None:
                restart_state["requested"] = "1"
                restart_state["resume_id"] = resume_id

            def apply_theme(self) -> None:
                apply_theme()

        ui_adapter = _PromptSessionUI()
        coordinator = InteractiveCoordinator(
            state=state,
            settings=settings,
            ui=ui_adapter,
            hud=hud,
            named=named,
            prediction_store=prediction_store,
            expand_message=expand_user_message,
        )
        coordinator.reload_session_hud()
        if bool(settings.get("ui.external_renderers")) and protocol is not None:
            specs = renderers_mod.available()
            if specs:
                loop = asyncio.get_running_loop()
                cache = Path(tempfile.gettempdir()) / "aaa-render"

                def render_block(language: str, code: str) -> bool:
                    """接管该围栏：后台渲染成图片；失败时回落为源码块。"""
                    spec = specs.get(language)
                    if spec is None:
                        return False

                    def work() -> None:
                        png = renderers_mod.render(
                            spec, code, timeout=float(settings.get("ui.render_timeout")), cache_dir=cache,
                        )
                        if png is not None:
                            loop.call_soon_threadsafe(show_images, [png])
                        else:
                            fallback = render_markdown(f"```{language}\n{code}\n```", renderer.markdown.width, renderer.colors)
                            loop.call_soon_threadsafe(renderer._write, "\n" + fallback)

                    threading.Thread(target=work, name="aaa-render", daemon=True).start()
                    return True

                renderer.markdown.on_code_block = render_block
        controller = coordinator.attach_controller(
            Controller(
                state,
                asyncio.get_running_loop(),
                coordinator.refresh_hud,
                coordinator.dispatch,
                ui_adapter.invalidate,
                render=renderer,
                usage=coordinator.child_usage,
            )
        )

        def can_accept_prediction() -> bool:
            buffer = session.default_buffer
            return bool(
                buffer.suggestion
                and buffer.cursor_position == len(buffer.text)
                and buffer.complete_state is None
                and buffer.selection_state is None
                and not details_open()
            )

        @kb.add(
            "right",
            filter=~approval_filter & ~review_filter & ~paste_filter & Condition(can_accept_prediction),
        )
        def _(event) -> None:
            buffer = event.current_buffer
            suggestion = buffer.suggestion
            if suggestion:
                buffer.insert_text(suggestion.text)

        background = state.background_delegation

        def publish_git_status(status) -> None:
            hud["git"] = status
            controller.redraw()

        git = GitStatusPoller(
            publish_git_status, interval=float(settings.get("ui.git_interval")),
            timeout=float(settings.get("ui.git_timeout")),
        )

        def on_turn_done(summary, user_turn, healthy) -> None:
            coordinator.on_turn_done(summary, user_turn, healthy)
            git.refresh(Path.cwd())

        controller.turn_done = on_turn_done
        git.refresh(Path.cwd())
        if options.continue_session or options.resume:
            coordinator.maybe_start_resume_handoff()
        pending = options.message
        banner_start = start_banner if pending is None else None
        draft = ""
        turn_ran = False
        try:
            while not controller.shutdown:
                from_startup = pending is not None
                submission = None
                if from_startup:
                    text, pending = pending, None
                    # 补显行与输入带同底色：用户消息行在转录里保持通栏色带形态。
                    band = token_ansi("band_bg", theme_state["current"], bg=True) \
                        if renderer.colors and not theme_state["low"] else ""
                    print(f"{band}{EDITOR_PROMPT}{sanitize(text)}\x1b[0m" if band else EDITOR_PROMPT + text)
                else:
                    if turn_ran:
                        # 回合之间保留 1 空行；用户消息以左竖条锚定回合起点。
                        print()
                        turn_ran = False
                    accepted_submission["value"] = None
                    try:
                        text = await session.prompt_async(
                            FormattedText([
                                ("class:transcript.user_bar", "▎ "),
                                ("class:prompt", EDITOR_PROMPT),
                            ]),
                            default=draft, pre_run=banner_start,
                        )
                        banner_start = None
                    except KeyboardInterrupt:
                        coordinator.cancel_auxiliary()
                        continue
                    except EOFError:
                        controller.request_exit()
                        break
                    coordinator.cancel_auxiliary()
                    submission = accepted_submission["value"]
                    accepted_submission["value"] = None
                coordinator.handle_submission(text, from_startup=from_startup, submission=submission)
                git.refresh(Path.cwd())
                if text.strip():
                    turn_ran = True
                draft = prefill.pop(0) if prefill else ""
        finally:
            approval_ui.cancel_timer()
            plan_ui.cancel_timer()
            deferred_reject.cancel()
            motion_task = motion_state.get("task")
            if motion_task is not None:
                motion_task.cancel()
            coordinator.cancel_auxiliary()
            controller.request_exit()
            if background is not None:
                await background.close()
            if controller.busy:
                await controller.done.wait()
            notify_work_mode_switch(state, state.work_mode, "default", state.session_id)
            await git.close()
            try:
                paste_files.cleanup()
            except OSError:
                logger.exception("cleaning paste temporary files failed")
            renderer.close()

    try:
        with extended_keys(), patch_stdout(), closing(create_cli_input()) as terminal_input:
            asyncio.run(interactive(terminal_input))
    finally:
        reset_cursor_color()
    if restart_state["requested"]:
        return {"resume_id": restart_state["resume_id"]}
    return None
