"""设置面板：6 页签全覆盖、常用/高级分层折叠、控件分化（开关/子菜单/独立行编辑）、
外观实时配色预览与全局搜索闭环。

与选择器和报告面板同构：全屏 Application 在独立线程运行，关闭后回到输入区。
写入走 `commands.set_setting`（校验 + 落盘 + 按 apply 语义生效）。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Set, Tuple

from prompt_toolkit.application import get_app
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import Layout, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.styles import DynamicStyle

from ..config.settings import BY_PATH, KEYS
from .ui import (
    FullScreenApplication,
    display_width,
    editor_status,
    ellipsize,
    pad,
    style_for,
    wrap,
)

# 6 个语义页签，覆盖全部 `/config` 管辖的配置项（由单测强制校验零遗漏）；
# 权限与审批项由 `/permissions` 独占管理，不在 `/config` 重复展示。
EXCLUDED_KEYS: Set[str] = {"boundary.default_mode", "boundary.default_approval"}

TABS: Tuple[Tuple[str, str, str], ...] = (
    ("ui", "外观", "◈"),
    ("model", "模型与上下文", "◆"),
    ("memory", "记忆与知识", "❖"),
    ("tools", "工具与委派", "⚒"),
    ("boundary", "会话与确认", "▶"),
    ("extensions", "扩展与日志", "⌗"),
)
TAB_LABEL = {name: label for name, label, _icon in TABS}
TAB_ICON = {name: icon for name, _label, icon in TABS}
GROUP_KEYS: Dict[str, Tuple[str, ...]] = {
    "ui": ("ui",),
    "model": ("model", "context", "images"),
    "memory": ("memory", "knowledge"),
    "tools": ("tools", "delegation"),
    "boundary": ("cli", "sessions", "goal", "modes"),
    "extensions": ("project", "skills", "extensions", "log"),
}

# 每页默认展示的「常用设置」有序白名单；其余键自动归入同页「高级调优」折叠段。
COMMON_KEYS: Dict[str, Tuple[str, ...]] = {
    "ui": (
        "ui.theme",
        "ui.thinking_detail",
        "ui.tool_detail",
        "ui.activity_detail",
        "ui.motion",
        "ui.images",
        "ui.external_renderers",
        "ui.paste_mode",
        "ui.paste_default",
        "ui.banner_enabled",
        "ui.banner_animate",
        "ui.banner_animation",
        "ui.logo",
        "ui.token_counters",
    ),
    "model": (
        "context.history_runs",
        "context.threshold_ratio",
        "context.compaction_budget",
        "images.max_per_request",
        "model.timeout",
        "model.retries",
    ),
    "memory": (
        "memory.source",
        "memory.user_id",
        "memory.delete_memories",
        "memory.clear_memories",
        "knowledge.source",
        "knowledge.vector_db",
    ),
    "tools": (
        "tools.web_search",
        "tools.shell_timeout",
        "tools.file_max_lines",
        "delegation.background_max_parallel",
        "delegation.timeout",
    ),
    "boundary": (
        "cli.confirm_detail",
        "sessions.list_limit",
        "goal.token_budget",
        "goal.max_turns",
    ),
    "extensions": (
        "project.enabled",
        "project.instructions_max_chars",
        "skills.user_enabled",
        "skills.user_dirs",
        "log.level",
    ),
}

# 由专用命令管理的只读展示项（点击给引导提示，不在 /config 内直接编辑报错）。
READONLY_HINTS: Dict[str, str] = {
    "memory.source": "请通过 /memory 命令切换记忆引擎",
    "knowledge.source": "请通过 /knowledge 命令切换知识库引擎",
}

# 枚举子菜单选项说明（键名 -> {选项值: 中文说明}）。
OPTION_DESCRIPTIONS: Dict[str, Dict[str, str]] = {
    "ui.theme": {
        "default": "默认深色配色",
        "contrast": "高对比配色（适配投影或低对比终端）",
        "neon": "霓虹深色配色（品红 / 青色点缀）",
        "light": "浅色终端专用配色",
        "ansi": "终端原生 16 色，无背景色块",
    },
    "ui.thinking_detail": {
        "off": "隐藏思考过程，仅在状态行显示思考中",
        "summary": "思考中状态行显示字数，结束后落一行摘要（Ctrl-O 看全文）",
        "full": "在对话主流流式输出完整思考过程（弱化斜体）",
    },
    "ui.tool_detail": {
        "minimal": "仅保留合并后的单行执行结果",
        "compact": "树状两行展示调用意图与结果摘要",
        "verbose": "展开结构化参数、着色 diff 与返回正文前 N 行预览",
    },
    "ui.activity_detail": {
        "off": "仅保留模型降级切换告警，其余活动静默",
        "compact": "显示自动压缩、内置记忆更新与文末引用来源",
        "verbose": "额外显示钩子起止耗时与每步模型请求指标",
    },
    "ui.motion": {
        "full": "低帧率动态旋转与按秒计时",
        "reduced": "静态图标与按秒计时",
        "none": "纯静态提示，无定时器刷新",
    },
    "ui.banner_animation": {
        "sharingan": "写轮眼，启动！",
        "skyblock": "空岛",
    },
    "ui.paste_mode": {
        "ask": "长文本粘贴时弹菜单选择处理方式",
        "silent": "长文本粘贴时不询问，直接使用默认动作",
    },
    "ui.paste_default": {
        "fold": "输入框只留标签，发送时在原位置展开全文",
        "raw": "把原文直接插入输入框，可以继续编辑",
        "file": "保存为本地临时文件，消息里只给路径，模型按需读取",
    },
    "tools.web_search": {
        "off": "关闭公开网页搜索工具",
    },
    "knowledge.vector_db": {
        "lancedb": "内置本地 LanceDB 向量存储",
    },
    "log.level": {
        "DEBUG": "详细调试日志",
        "INFO": "常规运行日志",
        "WARNING": "仅告警与错误",
        "ERROR": "仅错误日志",
    },
}

# 额外提供子菜单候选的键（例如在 settings.py 为自由 str 但有明确可选集）。
EXTRA_CHOICES: Dict[str, Tuple[str, ...]] = {
    "log.level": ("DEBUG", "INFO", "WARNING", "ERROR"),
}

# 短中文名覆盖（未列出的键自动取 key.label 括号前摘要）。
SHORT_LABELS: Dict[str, str] = {
    "ui.theme": "配色主题",
    "ui.thinking_detail": "思考过程显露",
    "ui.tool_detail": "工具过程显露",
    "ui.activity_detail": "系统活动显露",
    "ui.tool_preview_lines": "工具预览行数",
    "ui.motion": "运行态动效",
    "ui.logo": "状态条标识",
    "ui.token_counters": "状态条用量计数",
    "ui.images": "终端内联图片",
    "ui.external_renderers": "外部渲染器",
    "ui.banner_enabled": "启动横幅",
    "ui.banner_animate": "横幅动画",
    "ui.banner_animation": "启动动画风格",
    "ui.banner_duration": "动画时长",
    "ui.git_interval": "Git 刷新间隔",
    "ui.git_timeout": "Git 查询超时",
    "ui.exit_confirm_window": "双击退出窗口",
    "ui.tool_detail_lines": "工具详情行数",
    "ui.image_max_kb": "图片体积上限",
    "ui.render_timeout": "外部渲染超时",
    "ui.completion_rows": "补全菜单行数",
    "ui.paste_mode": "长文本粘贴处理",
    "ui.paste_default": "粘贴默认动作",
    "ui.paste_trigger_lines": "粘贴触发行数",
    "ui.paste_trigger_chars": "粘贴触发字符数",
    "ui.toolbar_width": "状态条目录宽",
    "ui.bar_min_width": "上下文条最小宽",
    "ui.bar_max_width": "上下文条最大宽",
    "context.history_runs": "保留尾轮数",
    "context.compaction_budget": "压缩保留预算",
    "context.threshold_ratio": "压缩触发比例",
    "context.threshold_reserve": "压缩预留余量",
    "images.max_per_request": "单轮图片预算",
    "model.timeout": "模型请求超时",
    "model.retries": "模型重试次数",
    "model.retry_delay": "重试等待间隔",
    "model.default_context_window": "默认上下文窗口",
    "memory.source": "记忆引擎",
    "memory.user_id": "记忆用户标识",
    "memory.data_root": "记忆数据目录",
    "memory.delete_memories": "允许删单条记忆",
    "memory.clear_memories": "允许清空记忆",
    "memory.recall_limit": "每轮召回条数",
    "memory.recall_chars": "召回字符预算",
    "memory.recall_timeout": "召回超时",
    "memory.observe_timeout": "观察提交超时",
    "memory.tool_timeout": "记忆工具超时",
    "memory.close_timeout": "记忆退出超时",
    "memory.list_limit": "记忆每页条数",
    "knowledge.source": "知识库引擎",
    "knowledge.data_root": "知识库目录",
    "knowledge.vector_db": "向量存储后端",
    "knowledge.embed_timeout": "嵌入请求超时",
    "knowledge.search_limit": "检索返回条数",
    "knowledge.search_chars": "检索字符预算",
    "knowledge.search_timeout": "检索超时",
    "tools.web_search": "网页搜索服务",
    "tools.shell_timeout": "命令执行超时",
    "tools.shell_output_bytes": "命令输出上限",
    "tools.shell_tail": "命令末尾行数",
    "tools.file_max_lines": "文件读取行数",
    "tools.file_max_length": "文件字符上限",
    "tools.file_max_image_bytes": "读图字节上限",
    "delegation.background_max_parallel": "后台委派并发",
    "delegation.timeout": "委派取消等待",
    "delegation.cancel_poll": "取消轮询间隔",
    "delegation.wait_min_ms": "等待下限",
    "delegation.wait_default_ms": "默认等待时长",
    "delegation.wait_max_ms": "等待上限",
    "delegation.summary_max_chars": "委派摘要上限",
    "cli.confirm_detail": "委派详情确认",
    "cli.passthrough_output_max_chars": "透传输出上限",
    "sessions.list_limit": "会话列表条数",
    "sessions.id_length": "会话 ID 长度",
    "sessions.title_length": "会话标题上限",
    "sessions.search_limit": "会话扫描上限",
    "project.enabled": "项目级扩展发现",
    "project.instructions_max_chars": "AGENTS.md 上限",
    "skills.user_enabled": "用户级技能发现",
    "skills.user_dirs": "用户级技能目录",
    "extensions.mcp_timeout": "MCP 调用超时",
    "extensions.hook_timeout": "扩展拦截超时",
    "log.level": "日志级别",
    "log.max_bytes": "日志轮转大小",
    "log.db_warn_bytes": "会话库告警大小",
}

_ADV_PREFIX = "__advanced__:"


@dataclass
class View:
    tab: str = TABS[0][0]
    selected: Optional[str] = None
    query: str = ""
    scroll: int = 0
    expanded_tabs: Set[str] = field(default_factory=set)
    editing: Optional[dict] = None
    preview_theme: Optional[str] = None
    message: str = ""
    matches: int = 0


@dataclass
class Row:
    kind: str  # header | item | toggle
    label: str
    path: Optional[str] = None
    key: object = None
    tab: str = ""


def short_title(key) -> str:
    """列表行展示的简明中文名。"""
    if key.path in SHORT_LABELS:
        return SHORT_LABELS[key.path]
    label = str(getattr(key, "label", key.short) or key.short)
    for sep in ("（", "("):
        if sep in label:
            label = label.split(sep, 1)[0]
    return label.strip() or key.short


def format_value(value) -> str:
    if isinstance(value, bool):
        return "开" if value else "关"
    return str(value)


def _raw_format(value) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)


def tab_of_key(path: str) -> str:
    prefix = path.split(".", 1)[0]
    for tab_id, groups in GROUP_KEYS.items():
        if prefix in groups:
            return tab_id
    return TABS[-1][0]


def _tab_keys(settings, tab_id: str) -> Tuple[List[object], List[object]]:
    """把指定页签的键分成 (常用列表, 高级列表)，按白名单保序；不含 `/permissions` 独占键。"""
    groups = set(GROUP_KEYS.get(tab_id, (tab_id,)))
    all_keys: List[object] = [
        key for key in KEYS
        if key.group in groups and key.path not in EXCLUDED_KEYS
    ]
    by_path = {key.path: key for key in all_keys}
    common_paths = COMMON_KEYS.get(tab_id, ())
    common = [by_path[path] for path in common_paths if path in by_path]
    common_set = {key.path for key in common}
    advanced = [key for key in all_keys if key.path not in common_set]
    return common, advanced


def choices_for(key, runtime_choices: Optional[Dict[str, Sequence[str]]] = None) -> List[str]:
    """该配置项的候选列表；非空表示打开枚举子菜单。"""
    if key.path in READONLY_HINTS or key.kind == "bool":
        return []
    if runtime_choices and key.path in runtime_choices:
        return list(runtime_choices[key.path])
    if key.choices is not None:
        return [str(item) for item in key.choices()]
    if key.path in EXTRA_CHOICES:
        return list(EXTRA_CHOICES[key.path])
    return []


def option_description(path: str, value: str, *, default_value: object = None) -> str:
    desc = OPTION_DESCRIPTIONS.get(path, {}).get(value, "")
    is_default = _raw_format(default_value) == value
    if is_default and desc:
        return f"{desc}（默认）"
    if is_default:
        return "默认"
    return desc


def _search_matches(settings, query: str) -> Tuple[List[Row], Dict[str, int]]:
    q = query.strip().lower()
    rows: List[Row] = []
    counts: Dict[str, int] = {}
    for tab_id, tab_label, _icon in TABS:
        common, advanced = _tab_keys(settings, tab_id)
        matched = []
        for key in (*common, *advanced):
            haystack = f"{short_title(key)} {key.path} {key.label} {_raw_format(settings.get(key.path))}".lower()
            if q in haystack:
                matched.append(key)
        counts[tab_id] = len(matched)
        if matched:
            rows.append(Row("header", f"{TAB_ICON[tab_id]} {tab_label}（{len(matched)}）", tab=tab_id))
            rows.extend(Row("item", short_title(key), key.path, key, tab=tab_id) for key in matched)
    return rows, counts


def build_rows(settings, view: View) -> List[Row]:
    if view.query.strip():
        rows, _counts = _search_matches(settings, view.query)
        return rows
    common, advanced = _tab_keys(settings, view.tab)
    rows: List[Row] = [Row("item", short_title(key), key.path, key, tab=view.tab) for key in common]
    if advanced:
        expanded = view.tab in view.expanded_tabs
        glyph = "▾" if expanded else "▸"
        rows.append(Row(
            "toggle",
            f"{glyph} 高级调优（{len(advanced)} 项）",
            f"{_ADV_PREFIX}{view.tab}",
            tab=view.tab,
        ))
        if expanded:
            rows.extend(Row("item", short_title(key), key.path, key, tab=view.tab) for key in advanced)
    return rows


def _selectable(rows: List[Row]) -> List[int]:
    return [index for index, row in enumerate(rows) if row.kind in ("item", "toggle")]


def ensure_selection(rows: List[Row], view: View) -> None:
    indexes = _selectable(rows)
    if not indexes:
        view.selected = None
        return
    if view.selected is None or not any(rows[i].path == view.selected for i in indexes):
        view.selected = rows[indexes[0]].path


def move(rows: List[Row], view: View, delta: int) -> None:
    indexes = _selectable(rows)
    if not indexes:
        return
    ensure_selection(rows, view)
    current = next((i for i in indexes if rows[i].path == view.selected), indexes[0])
    position = indexes.index(current)
    view.selected = rows[indexes[(position + delta) % len(indexes)]].path


def _active_search_tab(rows: List[Row], view: View) -> str:
    row = next((r for r in rows if r.path == view.selected), None)
    if row is not None and row.tab:
        return row.tab
    first = next((r for r in rows if r.tab), None)
    return first.tab if first is not None else view.tab


def _tab_line(settings, view: View, rows: List[Row], columns: int) -> List[tuple]:
    """自适应顶栏页签：超宽时从离当前页最远的页签先缩为纯图标，永不静默丢页。"""
    searching = bool(view.query.strip())
    counts: Dict[str, int] = {}
    if searching:
        _matched_rows, counts = _search_matches(settings, view.query)
        active_tab = _active_search_tab(rows, view)
        ordered = [t for t in TABS if counts.get(t[0], 0) > 0] + [t for t in TABS if counts.get(t[0], 0) == 0]
    else:
        active_tab = view.tab
        ordered = list(TABS)

    active_idx = next((i for i, t in enumerate(ordered) if t[0] == active_tab), 0)
    full_labels = []
    short_labels = []
    for tab_id, label, icon in ordered:
        if searching and counts.get(tab_id, 0) > 0:
            n = counts[tab_id]
            full_labels.append(f"{icon}{label}({n})")
            short_labels.append(f"{icon}{n}")
        else:
            full_labels.append(f"{icon}{label}")
            short_labels.append(icon)

    labels = list(full_labels)

    def total_width() -> int:
        return 1 + sum(display_width(text) for text in labels) + 3 * max(0, len(labels) - 1)

    if total_width() > columns:
        shrink_order = sorted(
            (i for i in range(len(labels)) if i != active_idx),
            key=lambda i: abs(i - active_idx),
            reverse=True,
        )
        for idx in shrink_order:
            labels[idx] = short_labels[idx]
            if total_width() <= columns:
                break

    fragments: List[tuple] = [("", " ")]
    used = 1
    for idx, (tab_id, _label, _icon) in enumerate(ordered):
        if idx:
            sep = " · "
            if used + 3 > columns:
                break
            fragments.append(("class:status.sep", sep))
            used += 3
        text = labels[idx]
        if used + display_width(text) > columns:
            text = ellipsize(text, max(1, columns - used))
        if tab_id == active_tab:
            style = "class:picker.title"
        elif searching and counts.get(tab_id, 0) == 0:
            style = "class:status.sep"
        else:
            style = "class:picker.description"
        fragments.append((style, text))
        used += display_width(text)
    return fragments


def _fit_fragments(fragments: List[tuple], width: int) -> List[tuple]:
    """把多段 (style, text) 裁剪并右侧补齐到精确列宽 `width`。"""
    out: List[tuple] = []
    used = 0
    for style, text in fragments:
        if used >= width:
            break
        remaining = width - used
        w = display_width(text)
        if w <= remaining:
            out.append((style, text))
            used += w
        else:
            cut = ellipsize(text, remaining)
            out.append((style, cut))
            used += display_width(cut)
            break
    if used < width:
        out.append(("", " " * (width - used)))
    return out


def _preview_fragments(settings, state, width: int) -> List[tuple]:
    """外观页的真实着色状态行预览（保留主题样式片段，不再剥成纯文本）。"""
    if width < 16:
        return []
    try:
        channel, model = state.selection()
        cwd = os.getcwd()
        prefix = [("class:picker.hint", "预览  ")]
        body = editor_status(
            max(16, width - 6),
            logo=str(settings.get("ui.logo") or "α"),
            model=f"{model.id} ({channel.name or channel.id})",
            cwd=cwd,
            git=None,
            usage=(12345, 678, 234567, 0) if settings.get("ui.token_counters") else None,
            tokens=None,
            window=state.window(),
            compact_at=0,
            bar_min=int(settings.get("ui.bar_min_width")),
            bar_max=int(settings.get("ui.bar_max_width")),
            mode=state.mode,
        )
        return _fit_fragments(prefix + body, width)
    except Exception:
        return []


def _body_list(settings, view: View, rows: List[Row], width: int, height: int) -> List[List[tuple]]:
    inner_list = max(12, width - 1)  # 留 1 列滚动条
    indexes = _selectable(rows)
    ensure_selection(rows, view)
    current = next((i for i in indexes if rows[i].path == view.selected), indexes[0] if indexes else 0)
    view.scroll = max(0, min(view.scroll, max(0, len(rows) - height)))
    if current < view.scroll:
        view.scroll = current
    elif current >= view.scroll + height:
        view.scroll = current - height + 1
    visible = rows[view.scroll:view.scroll + height]

    item_rows = [row for row in rows if row.kind == "item"]
    title_width = min(max((display_width(row.label) for row in item_rows), default=8), max(10, inner_list // 3))
    path_width = min(max((display_width(row.path or "") for row in item_rows), default=10), max(12, inner_list // 3))
    show_path = inner_list - 2 - title_width - 2 - path_width - 2 >= 12
    value_width = max(
        8,
        inner_list - 2 - title_width - (2 + path_width if show_path else 0) - 2,
    )

    overflow = len(rows) > height
    thumb = max(1, round(height * height / max(1, len(rows))))
    thumb_start = 0 if not overflow else round(view.scroll * (height - thumb) / max(1, len(rows) - height))

    out: List[List[tuple]] = []
    if not rows:
        out.append(_fit_fragments([("class:picker.description", "  无匹配配置项")], width))
    for offset, row in enumerate(visible):
        selected = row.path == view.selected
        bar_char = " " if not overflow else ("█" if thumb_start <= offset < thumb_start + thumb else "│")
        bar_style = "class:completion-icon" if overflow and bar_char == "█" else "class:status.sep"
        if row.kind == "header":
            line_frags = [("class:table.header", pad(ellipsize(row.label, inner_list), inner_list))]
        elif row.kind == "toggle":
            marker = "❯ " if selected else "  "
            style = "class:picker.title" if selected else "class:picker.header"
            line_frags = [(style, marker + ellipsize(row.label, inner_list - 2))]
        else:
            key = row.key
            val = settings.get(row.path)
            modified = val != key.default
            readonly = row.path in READONLY_HINTS
            marker = "❯ " if selected else "  "
            title_style = "class:picker.title" if selected else ""
            val_text = format_value(val)
            if readonly:
                val_text = f"{val_text}（只读）"
                val_style = "class:picker.description"
            elif modified:
                val_text = f"· {val_text}"
                val_style = "class:picker.title" if selected else "class:status.activity"
            else:
                val_style = "class:picker.title" if selected else "class:picker.description"
            line_frags = [
                ("class:picker.pointer" if selected else "", marker),
                (title_style, pad(ellipsize(row.label, title_width), title_width)),
            ]
            if show_path:
                line_frags.append(("class:status.sep", "  " + pad(ellipsize(row.path or "", path_width), path_width)))
            line_frags.append((val_style, "  " + pad(ellipsize(val_text, value_width), value_width)))
        out.append([*_fit_fragments(line_frags, inner_list), (bar_style, bar_char)])
    while len(out) < height:
        out.append([("", " " * inner_list), ("class:status.sep", "│" if overflow else " ")])
    return out


def _body_choice_editor(settings, state, view: View, width: int, height: int) -> List[List[tuple]]:
    ed = view.editing
    key = ed["key"]
    options: List[str] = ed["options"]
    selected_idx: int = ed["index"]
    lines: List[List[tuple]] = []

    tag = "重启生效" if str(getattr(key, "apply", "")) == "restart" else "立即生效"
    lines.append(_fit_fragments([
        ("class:picker.title", f"  {short_title(key)}"),
        ("class:status.sep", f"  {key.path}  "),
        ("class:picker.hint", f"[{tag}]"),
    ], width))
    for chunk in wrap(key.label, max(12, width - 4))[:2]:
        lines.append(_fit_fragments([("class:picker.description", f"  {chunk}")], width))
    lines.append([("", " " * width)])

    preview_rows: List[List[tuple]] = []
    if key.path == "ui.theme":
        prev = _preview_fragments(settings, state, max(16, width - 2))
        if prev:
            preview_rows = [
                [("", " " * width)],
                _fit_fragments([("", "  "), *prev], width),
            ]

    list_budget = max(3, height - len(lines) - len(preview_rows))
    start = max(0, min(len(options) - list_budget, selected_idx - list_budget // 2))
    shown = options[start:start + list_budget]
    opt_width = min(max((display_width(o) for o in shown), default=8), max(10, width // 3))
    overflow = len(options) > list_budget
    inner_list = width - (1 if overflow else 0)
    thumb = max(1, round(list_budget * list_budget / max(1, len(options))))
    thumb_start = 0 if not overflow else round(start * (list_budget - thumb) / max(1, len(options) - list_budget))

    for offset, opt in enumerate(shown):
        idx = start + offset
        is_sel = idx == selected_idx
        marker = "❯ " if is_sel else "  "
        desc = option_description(key.path, opt, default_value=key.default)
        row_frags = [
            ("class:picker.pointer" if is_sel else "", "  " + marker),
            ("class:picker.title" if is_sel else "", pad(ellipsize(opt, opt_width), opt_width)),
        ]
        if desc:
            row_frags.append(("class:picker.description", "  " + desc))
        fitted = _fit_fragments(row_frags, inner_list)
        if overflow:
            bar_char = "█" if thumb_start <= offset < thumb_start + thumb else "│"
            bar_style = "class:completion-icon" if bar_char == "█" else "class:status.sep"
            fitted.append((bar_style, bar_char))
        lines.append(fitted)

    lines.extend(preview_rows)
    while len(lines) < height:
        lines.append([("", " " * width)])
    return lines[:height]


def _input_fragments(text: str, cursor: int, width: int) -> List[tuple]:
    """带反色光标的单行输入框。"""
    prompt = "  ❯ "
    room = max(4, width - display_width(prompt))
    pos = max(0, min(cursor, len(text)))
    shown = text + " " if pos == len(text) else text
    # 若光标超出可见宽，从左侧裁出包含光标的窗口。
    start = 0
    while start < pos and display_width(shown[start:pos + 1]) > room:
        start += 1
    before = shown[start:pos]
    under = shown[pos]
    after = shown[pos + 1:]
    used = display_width(before) + display_width(under)
    tail = ellipsize(after, max(0, room - used)) if display_width(after) > max(0, room - used) else after
    frags = [
        ("class:picker.pointer", prompt),
        ("", before),
        ("reverse", under),
        ("", tail),
    ]
    return _fit_fragments(frags, width)


def _body_text_editor(view: View, width: int, height: int) -> List[List[tuple]]:
    ed = view.editing
    key = ed["key"]
    tag = "重启生效" if str(getattr(key, "apply", "")) == "restart" else "立即生效"
    lines: List[List[tuple]] = []
    lines.append(_fit_fragments([
        ("class:picker.title", f"  {short_title(key)}"),
        ("class:status.sep", f"  {key.path}  "),
        ("class:picker.hint", f"[{tag}]"),
    ], width))

    desc = key.label
    if key.kind in ("int", "float") and (key.minimum is not None or key.maximum is not None):
        low = "-" if key.minimum is None else str(key.minimum)
        high = "-" if key.maximum is None else str(key.maximum)
        desc += f"（范围：{low} ~ {high}；默认：{_raw_format(key.default)}）"
    else:
        desc += f"（默认：{_raw_format(key.default)}）"
    for chunk in wrap(desc, max(12, width - 4))[:3]:
        lines.append(_fit_fragments([("class:picker.description", f"  {chunk}")], width))
    lines.append([("", " " * width)])
    lines.append(_input_fragments(ed["text"], ed["cursor"], width))
    if ed.get("error"):
        lines.append([("", " " * width)])
        for chunk in wrap(f"错误：{ed['error']}", max(12, width - 4))[:2]:
            lines.append(_fit_fragments([("class:transcript.error", f"  {chunk}")], width))
    while len(lines) < height:
        lines.append([("", " " * width)])
    return lines[:height]


def description_lines(settings, view: View, rows: List[Row], width: int) -> List[List[tuple]]:
    """底部固定 2 行说明区（含路径、中文说明、取值范围与生效标记）。"""
    row = next((r for r in rows if r.path == view.selected), None)
    if row is None:
        msg = view.message or "没有匹配项；按 Esc 清空搜索"
        return [_fit_fragments([("class:picker.hint", msg)], width), [("", " " * width)]]
    if row.kind == "toggle":
        hint = "按 Enter 展开或收起本页高级调优项；直接输入文字可全局搜索全部配置"
        return [_fit_fragments([("class:picker.hint", hint)], width), [("", " " * width)]]

    key = row.key
    tag = "重启生效" if str(getattr(key, "apply", "")) == "restart" else "立即生效"
    readonly = READONLY_HINTS.get(key.path)
    line1_left = f"{key.path} · 默认 {_raw_format(key.default)}"
    if key.kind in ("int", "float") and (key.minimum is not None or key.maximum is not None):
        low = "-" if key.minimum is None else str(key.minimum)
        high = "-" if key.maximum is None else str(key.maximum)
        line1_left += f" · 范围 {low}~{high}"
    if view.message:
        line1_left += f" · {view.message}"
    tag_w = display_width(tag)
    left_w = max(1, width - tag_w - 1)
    row1 = [
        ("class:picker.hint", pad(ellipsize(line1_left, left_w), left_w)),
        ("", " "),
        ("class:picker.title", tag),
    ]
    desc_text = readonly if readonly else key.label
    row2 = _fit_fragments([("class:picker.description", desc_text)], width)
    return [row1, row2]


def _footer_text(view: View) -> str:
    if view.editing is not None:
        if view.editing["kind"] == "choice":
            return "↑↓ 选择 · Enter 确认 · Esc 取消"
        return "←→ 移动光标 · Enter 保存 · 留空回车恢复默认 · Esc 取消"
    if view.query.strip():
        return "↑↓ 选择 · ←→ 切命中页 · Enter 修改 · Esc 退出搜索并定位"
    return "↑↓ 选择 · ←→ 切页 · Enter 修改 · Space 开关 · 直接输入搜索 · Esc 关闭"


def render(settings, state, view: View, columns: int, rows_total: int) -> List[List[tuple]]:
    width = max(44, columns)
    inner = width - 4
    rows = build_rows(settings, view)
    view.matches = sum(1 for row in rows if row.kind == "item")
    searching = bool(view.query.strip())

    # 顶框(1) + 页签(1) + 分隔(1) + [搜索栏(1)] + 主体 + [分隔(1)+说明(2)+预览(1)] + 分隔(1) + 底栏(1) + 底框(1)
    in_editor = view.editing is not None
    show_search_bar = searching and not in_editor
    show_desc = not in_editor
    show_preview = (not in_editor) and (not searching) and view.tab == "ui"
    fixed_rows = 6 + (1 if show_search_bar else 0) + (3 if show_desc else 0) + (1 if show_preview else 0)
    body_height = max(4, rows_total - fixed_rows)

    head = " 设置 "
    out: List[List[tuple]] = [[
        ("class:status.sep", "╭─"),
        ("class:picker.title", head),
        ("class:status.sep", "─" * max(0, width - 3 - display_width(head)) + "╮"),
    ]]
    tabs = _fit_fragments(_tab_line(settings, view, rows, inner), inner)
    out.append([("class:status.sep", "│ "), *tabs, ("class:status.sep", " │")])
    out.append([("class:status.sep", "├" + "─" * (width - 2) + "┤")])

    if show_search_bar:
        search_frags = _fit_fragments([
            ("class:picker.title", "搜索："),
            ("class:picker.query", view.query),
            ("class:picker.hint", f"   （命中 {view.matches} 项）"),
        ], inner)
        out.append([("class:status.sep", "│ "), *search_frags, ("class:status.sep", " │")])

    if in_editor:
        if view.editing["kind"] == "choice":
            body = _body_choice_editor(settings, state, view, inner, body_height)
        else:
            body = _body_text_editor(view, inner, body_height)
    else:
        body = _body_list(settings, view, rows, inner, body_height)

    for fragments in body:
        out.append([("class:status.sep", "│ "), *fragments, ("class:status.sep", " │")])

    if show_desc:
        out.append([("class:status.sep", "├" + "─" * (width - 2) + "┤")])
        for dline in description_lines(settings, view, rows, inner):
            out.append([("class:status.sep", "│ "), *dline, ("class:status.sep", " │")])
        if show_preview:
            prev = _preview_fragments(settings, state, inner)
            out.append([("class:status.sep", "│ "), *(prev or [("", " " * inner)]), ("class:status.sep", " │")])

    out.append([("class:status.sep", "├" + "─" * (width - 2) + "┤")])
    footer = _footer_text(view)
    out.append([("class:status.sep", "│ "), ("class:picker.hint", pad(ellipsize(footer, inner), inner)), ("class:status.sep", " │")])
    out.append([("class:status.sep", "╰" + "─" * (width - 2) + "╯")])
    return out


def run(
    state,
    apply: Callable,
    theme: str = "default",
    *,
    runtime_choices: Optional[Dict[str, Sequence[str]]] = None,
) -> Dict[str, str]:
    """打开设置面板；返回本次修改记录 `{path: apply_mode}` 供调用方打印退出汇总。"""
    view = View()
    changed: Dict[str, str] = {}
    rows_cache: List[Row] = []

    def current_rows() -> List[Row]:
        nonlocal rows_cache
        rows_cache = build_rows(state.settings, view)
        ensure_selection(rows_cache, view)
        return rows_cache

    def save_change(path: str, raw: str) -> Tuple[bool, str]:
        ok, message = apply(state, path, raw)
        view.message = ("" if ok else "错误：") + message
        if ok:
            key = BY_PATH.get(path)
            apply_mode = str(getattr(key, "apply", "")) if key is not None else ""
            changed[path] = apply_mode
        return ok, message

    def open_row(row: Row, *, space_only: bool = False) -> None:
        if row.kind == "toggle":
            if view.tab in view.expanded_tabs:
                view.expanded_tabs.remove(view.tab)
            else:
                view.expanded_tabs.add(view.tab)
            view.message = ""
            return
        if row.path in READONLY_HINTS:
            view.message = READONLY_HINTS[row.path]
            return
        key = row.key
        if key.kind == "bool":
            save_change(row.path, "false" if state.settings.get(row.path) else "true")
            return
        if space_only:
            return
        opts = choices_for(key, runtime_choices)
        if opts:
            current_val = _raw_format(state.settings.get(row.path))
            idx = opts.index(current_val) if current_val in opts else 0
            view.editing = {"kind": "choice", "key": key, "options": opts, "index": idx}
            view.message = ""
            if key.path == "ui.theme":
                view.preview_theme = opts[idx]
            return
        initial = _raw_format(state.settings.get(row.path))
        view.editing = {"kind": "text", "key": key, "text": initial, "cursor": len(initial), "error": ""}
        view.message = ""

    def exit_search_to_selection() -> None:
        rows = current_rows()
        row = next((r for r in rows if r.path == view.selected and r.kind == "item"), None)
        view.query = ""
        if row is not None and row.path:
            target_tab = tab_of_key(row.path)
            view.tab = target_tab
            common, _adv = _tab_keys(state.settings, target_tab)
            if not any(k.path == row.path for k in common):
                view.expanded_tabs.add(target_tab)
            view.selected = row.path
        view.scroll = 0

    def step_search_tab(delta: int) -> None:
        rows = current_rows()
        matched_tabs: List[str] = []
        for row in rows:
            if row.kind == "item" and row.tab and row.tab not in matched_tabs:
                matched_tabs.append(row.tab)
        if len(matched_tabs) <= 1:
            return
        active = _active_search_tab(rows, view)
        idx = matched_tabs.index(active) if active in matched_tabs else 0
        nxt = matched_tabs[(idx + delta) % len(matched_tabs)]
        first = next((r for r in rows if r.kind == "item" and r.tab == nxt), None)
        if first is not None:
            view.selected = first.path

    kb = KeyBindings()

    def refresh() -> None:
        get_app().invalidate()

    @kb.add("escape", eager=True)
    def _(event) -> None:
        if view.editing is not None:
            view.editing = None
            view.preview_theme = None
            view.message = ""
        elif view.query:
            exit_search_to_selection()
        else:
            event.app.exit()
        refresh()

    @kb.add("c-c", eager=True)
    def _(event) -> None:
        view.preview_theme = None
        event.app.exit()

    @kb.add("left", eager=True)
    @kb.add("right", eager=True)
    def _(event) -> None:
        step = -1 if event.key_sequence[-1].key == "left" else 1
        if view.editing is not None:
            if view.editing["kind"] == "text":
                ed = view.editing
                ed["cursor"] = max(0, min(len(ed["text"]), ed["cursor"] + step))
                refresh()
            return
        if view.query:
            step_search_tab(step)
            refresh()
            return
        order = [tab_id for tab_id, _label, _icon in TABS]
        view.tab = order[(order.index(view.tab) + step) % len(order)]
        view.selected = None
        view.scroll = 0
        view.message = ""
        refresh()

    @kb.add("tab", eager=True)
    @kb.add("s-tab", eager=True)
    def _(event) -> None:
        if view.editing is not None:
            return
        step = -1 if event.key_sequence[-1].key == "s-tab" else 1
        if view.query:
            step_search_tab(step)
            refresh()
            return
        order = [tab_id for tab_id, _label, _icon in TABS]
        view.tab = order[(order.index(view.tab) + step) % len(order)]
        view.selected = None
        view.scroll = 0
        view.message = ""
        refresh()

    @kb.add("up", eager=True)
    @kb.add("down", eager=True)
    def _(event) -> None:
        delta = -1 if event.key_sequence[-1].key == "up" else 1
        if view.editing is not None:
            if view.editing["kind"] == "choice":
                ed = view.editing
                opts = ed["options"]
                if opts:
                    ed["index"] = (ed["index"] + delta) % len(opts)
                    if ed["key"].path == "ui.theme":
                        view.preview_theme = opts[ed["index"]]
                refresh()
            return
        move(current_rows(), view, delta)
        view.message = ""
        refresh()

    @kb.add("home", eager=True)
    @kb.add("c-a", eager=True)
    def _(event) -> None:
        if view.editing is not None and view.editing["kind"] == "text":
            view.editing["cursor"] = 0
            refresh()

    @kb.add("end", eager=True)
    @kb.add("c-e", eager=True)
    def _(event) -> None:
        if view.editing is not None and view.editing["kind"] == "text":
            view.editing["cursor"] = len(view.editing["text"])
            refresh()

    @kb.add("c-u", eager=True)
    def _(event) -> None:
        if view.editing is not None and view.editing["kind"] == "text":
            view.editing["text"] = ""
            view.editing["cursor"] = 0
            view.editing["error"] = ""
            refresh()

    @kb.add("enter", eager=True)
    def _(event) -> None:
        if view.editing is not None:
            ed = view.editing
            key = ed["key"]
            if ed["kind"] == "choice":
                chosen = ed["options"][ed["index"]]
                view.preview_theme = None
                view.editing = None
                save_change(key.path, chosen)
                refresh()
                return
            raw = ed["text"].strip()
            target = _raw_format(key.default) if raw == "" else raw
            ok, message = save_change(key.path, target)
            if ok:
                if raw == "":
                    view.message = f"{key.path} 已恢复默认（{target}）"
                view.editing = None
            else:
                ed["error"] = message
            refresh()
            return
        rows = current_rows()
        row = next((r for r in rows if r.path == view.selected), None)
        if row is not None:
            open_row(row)
        refresh()

    @kb.add(" ", eager=True)
    def _(event) -> None:
        if view.editing is not None:
            if view.editing["kind"] == "text":
                ed = view.editing
                pos = ed["cursor"]
                ed["text"] = ed["text"][:pos] + " " + ed["text"][pos:]
                ed["cursor"] = pos + 1
                ed["error"] = ""
                refresh()
            return
        if view.query:
            view.query += " "
            refresh()
            return
        rows = current_rows()
        row = next((r for r in rows if r.path == view.selected), None)
        if row is not None:
            open_row(row, space_only=True)
        refresh()

    @kb.add("backspace", eager=True)
    def _(event) -> None:
        if view.editing is not None:
            if view.editing["kind"] == "text":
                ed = view.editing
                pos = ed["cursor"]
                if pos > 0:
                    ed["text"] = ed["text"][:pos - 1] + ed["text"][pos:]
                    ed["cursor"] = pos - 1
                    ed["error"] = ""
                refresh()
            return
        if view.query:
            view.query = view.query[:-1]
            refresh()

    @kb.add("delete", eager=True)
    def _(event) -> None:
        if view.editing is not None and view.editing["kind"] == "text":
            ed = view.editing
            pos = ed["cursor"]
            if pos < len(ed["text"]):
                ed["text"] = ed["text"][:pos] + ed["text"][pos + 1:]
                ed["error"] = ""
            refresh()

    @kb.add(Keys.BracketedPaste)
    def _(event) -> None:
        pasted = (event.data or "").replace("\r", "").replace("\n", "")
        if not pasted:
            return
        if view.editing is not None:
            if view.editing["kind"] == "text":
                ed = view.editing
                pos = ed["cursor"]
                ed["text"] = ed["text"][:pos] + pasted + ed["text"][pos:]
                ed["cursor"] = pos + len(pasted)
                ed["error"] = ""
                refresh()
            return
        view.query += pasted
        refresh()

    @kb.add(Keys.Any)
    def _(event) -> None:
        data = event.data
        if not data or not data.isprintable():
            return
        if view.editing is not None:
            if view.editing["kind"] == "text":
                ed = view.editing
                pos = ed["cursor"]
                ed["text"] = ed["text"][:pos] + data + ed["text"][pos:]
                ed["cursor"] = pos + len(data)
                ed["error"] = ""
                refresh()
            return
        view.query += data
        refresh()

    def active_style():
        current_theme = view.preview_theme or str(state.settings.get("ui.theme") or theme)
        return style_for(current_theme)

    def text() -> FormattedText:
        size = get_app().output.get_size()
        rows = render(state.settings, state, view, size.columns, size.rows)
        fragments: List[tuple] = []
        for index, row in enumerate(rows):
            fragments.extend(row)
            if index < len(rows) - 1:
                fragments.append(("", "\n"))
        return FormattedText(fragments)

    current_rows()
    FullScreenApplication(
        layout=Layout(Window(FormattedTextControl(text), wrap_lines=False)),
        key_bindings=kb,
        style=DynamicStyle(active_style),
        full_screen=True,
        erase_when_done=True,
        mouse_support=False,
    ).run(in_thread=True)
    return changed
