"""终端表现：命令表、符号、样式、状态条与光标。"""

import math
import os
import sys
from typing import Dict, Optional

import questionary
from prompt_toolkit import Application as PromptApplication
from prompt_toolkit.renderer import Renderer
from prompt_toolkit.styles import Style as PromptStyle
from prompt_toolkit.utils import get_cwidth

from . import usage_stats
from .render import sanitize


class _ExitRenderer(Renderer):
    """退出全屏面板时直接离开副屏，不在副屏内清屏。

    prompt_toolkit 默认退出前会把光标移到左上角再清屏；在 iTerm2 默认
    「清屏时写入滚动历史」设置下，这会把整块面板写进 scrollback。
    """

    def erase(self, leave_alternate_screen: bool = True) -> None:
        if self.full_screen and self._in_alternate_screen and leave_alternate_screen:
            self.output.reset_attributes()
            self.output.enable_autowrap()
            self.output.flush()
            self.reset(leave_alternate_screen=True)
            return
        super().erase(leave_alternate_screen=leave_alternate_screen)


class FullScreenApplication(PromptApplication):
    """全屏面板应用：退出时直接切回主屏，不留滚动历史。"""

    def __init__(self, *args, **kwargs) -> None:
        kwargs.setdefault("full_screen", True)
        kwargs.setdefault("erase_when_done", True)
        super().__init__(*args, **kwargs)
        self.renderer = _ExitRenderer(
            self._merged_style,
            self.output,
            full_screen=self.full_screen,
            mouse_support=self.mouse_support,
            cpr_not_supported_callback=self.cpr_not_supported_callback,
        )


# 配置向导与菜单的样式：只加粗关键位置，不使用主题色。
UI_STYLE = questionary.Style([
    ("qmark", "bold"),
    ("pointer", "bold"),
    ("highlighted", "bg:default bold"),
    ("selected", "bg:default bold"),
    ("separator", "bold fg:ansibrightblack"),
])

COMMANDS = [
    ("/help", "查看常用操作", "/help all 查看全部命令"),
    ("/config", "查看或修改配置", "/config <键> <值> 修改；/config start <动画名> 切启动动画"),
    ("/provide", "编辑渠道与模型", "协议、地址、Key、模型种类与维度；先试构再写盘"),
    ("/model", "切换主对话模型", "/model <模型> [思考档]；fast/default/deep 直切档位表；list/types 治理"),
    ("/agents", "管理 Agent 与角色库", "/agents 面板：Agent 实例与共享角色库（新建/编辑/复制/删除）；启动参数 --agent <标识>"),
    ("/permissions", "查看与切换权限", "写边界与审批偏好，切换即持久化；danger-full-access 需二次确认"),
    ("/default", "[工作模式] 默认模式：直接对话与执行，不附加模式指令", "/plan 等工作模式再敲一次可切回"),
    ("/goal", "[工作模式] 目标模式：先澄清并批准契约，再无人值守推进到达成", "/goal [--turns N] <完成条件>；无参数审阅契约或管理目标"),
    ("/work", "管理工作模式与任务", "/work [模式名] status|pause|resume|stop|clear；无参数打开管理面板"),
    ("/workflow", "独立 Workflow 资产", "/workflow [list | show <名称> | run <名称> [输入] | runs [名称|run_id]]"),
    ("/todos", "查看会话任务清单", ""),
    ("/export", "导出会话", "导出为 markdown，可跟路径"),
    ("/plugin", "批量启停插件", "覆盖 MCP 插件、技能包与工作模式，重启生效"),
    ("/mcp", "管理 MCP 插件", "add <名> <命令|--url <地址>> / remove <名> / test [名]"),
    ("/skills", "列出发现的技能", "模型可用 get_skill_instructions 读取"),
    ("/panel", "扩展面板开关", "/panel <名> 打开，off 关闭"),
    ("/redo", "重新生成最后一轮回复", ""),
    ("/edit", "编辑上一条消息重发", "/edit [新消息]，分叉、原轮保留"),
    ("/fork", "分叉新会话", "/fork [轮次] [新消息]，回到某轮之前"),
    ("/compact", "压缩当前会话上下文", ""),
    ("/usage", "查看用量与花费", "默认今天，可跟 day / 3d / week / month / all"),
    ("/insight", "查看上下文分段占用", "只读估算"),
    ("/trust", "管理项目信任记录", "查看或撤销项目代码扩展的信任"),
    ("/memory", "查看与切换记忆引擎", "空闲时弹菜单，重启生效"),
    ("/knowledge", "查看与切换知识库引擎", "空闲时弹菜单，重启生效"),
    ("/session", "切换历史会话", "子命令 rename / delete / results"),
    ("/new", "新建会话", ""),
    ("/restart", "重启并续接会话", "使配置/插件/记忆变更生效"),
    ("/exit", "退出", "别名 /q；加 ! 强制退出"),
]

COMMON_COMMANDS = ("/new", "/session", "/model", "/provide", "/permissions", "/config", "/export", "/exit")
HELP_HINT = "/help all 查看全部命令 · > 直接执行本机命令"

# 符号表：全平台共用同一套最简线条符号，不依赖 Nerd Font。
# 终端字体缺字时由终端显示方框，不降级成 ASCII——多平台观感必须一致。
GLYPH = {
    "prompt": "❯",
    "ok": "✔",
    "fail": "✘",
    "dot": "·",
    "working": "⎋",
    "bar": "─",
    "mark": "╎",
    "branch": "└",
    "warn": "!",
    "title": "▸",
    "pointer": "❯",
    "mode": "▣",
    "tok_in": "↓",
    "tok_read": "≡",
    "tok_out": "↑",
    "tok_total": "Σ",
}
EDITOR_PROMPT = "❯ "

# 命令图标：全平台一致。
ICONS = {
    "/help": "?",
    "/config": "≡",
    "/provide": "⚙",
    "/model": "◆",
    "/agents": "⊞",
    "/permissions": "▣",
    "/default": "◇",
    "/plan": "◈",
    "/goal": "◉",
    "/work": "⌂",
    "/workflow": "⇄",
    "/redo": "↻",
    "/edit": "✎",
    "/fork": "⑂",
    "/todos": "☑",
    "/export": "⇱",
    "/plugin": "⌗",
    "/mcp": "⌗",
    "/skills": "✦",
    "/panel": "▩",
    "/compact": "⇩",
    "/usage": "Σ",
    "/insight": "◎",
    "/trust": "⚿",
    "/memory": "❖",
    "/knowledge": "◫",
    "/session": "▤",
    "/new": "+",
    "/restart": "↺",
    "/exit": "x",
}

# 主题语义 token：主题只定义这些颜色（THEME_TOKENS），类名到样式的模板共用
# （CLASS_TEMPLATES）。改配色只改 token 一处；新增界面元素只加一行模板。
# 模板里用 `{token}` 占位；`band_bg` 是用户领域通栏底色（输入带与转录中的用户消息行共用，
# 深色主题用亮一档的中性灰、浅色主题用暗一档的冷灰，靠亮度差与终端底区分），`cursor` 是光标色
#（`default` 表示恢复终端默认光标，不硬编码颜色）。
TOKENS = (
    "fg", "bright", "muted", "meta", "dim", "border", "surface",
    "accent", "prompt", "activity", "success", "warning", "error",
    "thinking", "guide",
    "c1", "c2", "c3", "c4", "c5", "c6",
    "usage_chart_1", "usage_chart_2", "usage_chart_3", "usage_chart_4",
    "usage_chart_5", "usage_chart_6", "usage_chart_7", "usage_chart_8",
    "band_bg", "cursor",
)

THEME_TOKENS = {
    "default": {
        "fg": "#e0e5ed", "bright": "#ffffff", "muted": "#8d9bac", "meta": "#8d9bac", "dim": "#73808f",
        "border": "#576270", "surface": "default",
        "accent": "#42c5f5", "prompt": "ansicyan", "activity": "#e0a45b",
        "success": "#7bd88f", "warning": "#e0a45b", "error": "#ff6b6b",
        "thinking": "#8593a6", "guide": "#576270",
        # c1 上下文条、c2 费用、c3 补全正文、c4 待办标题、c5 进行中、c6 待处理
        "c1": "#42aec9", "c2": "#dec181", "c3": "#cfd6df", "c4": "#8ab4f8", "c5": "#ffd166", "c6": "#9aa0a6",
        # 用量图表色板（按页内总量降序循环分配；类名避免点号，PT class 解析不含点）
        "usage_chart_1": "#42aec9", "usage_chart_2": "#8ab4f8", "usage_chart_3": "#dec181", "usage_chart_4": "#7bd88f",
        "usage_chart_5": "#ffd166", "usage_chart_6": "#b281d6", "usage_chart_7": "#f78fb3", "usage_chart_8": "#9aa0a6",
        "band_bg": "#242a34", "cursor": "#7fd1ff",
    },
    # 高对比：亮色文字、更明显的选中态，适配低对比终端或投影。
    "contrast": {
        "fg": "ansiwhite", "bright": "#ffffff", "muted": "ansiwhite", "meta": "#bbbbbb", "dim": "ansiwhite",
        "border": "ansiwhite", "surface": "default",
        "accent": "ansiyellow", "prompt": "ansiwhite", "activity": "ansiyellow",
        "success": "#7bd88f", "warning": "ansiyellow", "error": "ansired",
        "thinking": "#cccccc", "guide": "ansiwhite",
        "c1": "ansicyan", "c2": "ansiyellow", "c3": "#ffffff", "c4": "#ffffff", "c5": "#ffff00", "c6": "#aaaaaa",
        "usage_chart_1": "ansicyan", "usage_chart_2": "ansiyellow", "usage_chart_3": "ansiwhite", "usage_chart_4": "ansigreen",
        "usage_chart_5": "ansiyellow", "usage_chart_6": "ansimagenta", "usage_chart_7": "ansired", "usage_chart_8": "ansibrightblack",
        "band_bg": "default", "cursor": "#ffffff",
    },
    # 霓虹：品红/青色点缀，与默认同为深底。
    "neon": {
        "fg": "#e1defa", "bright": "#ffffff", "muted": "#a8a6c4", "meta": "#8a8ab0", "dim": "#a8a6c4",
        "border": "#807caa", "surface": "default",
        "accent": "#7ef9ff", "prompt": "#ff6ec7", "activity": "#ff6ec7",
        "success": "#7bd88f", "warning": "#ffd166", "error": "#ff6b6b",
        "thinking": "#9b96c4", "guide": "#706b9e",
        "c1": "#7ef9ff", "c2": "#f8dc8c", "c3": "#d8d8f0", "c4": "#7ef9ff", "c5": "#ff6ec7", "c6": "#8a8ab0",
        "usage_chart_1": "#7ef9ff", "usage_chart_2": "#f8dc8c", "usage_chart_3": "#b281d6", "usage_chart_4": "#7bd88f",
        "usage_chart_5": "#ff6ec7", "usage_chart_6": "#8ab4f8", "usage_chart_7": "#ffd166", "usage_chart_8": "#8a8ab0",
        "band_bg": "#242a34", "cursor": "#ff6ec7",  # 与 default 同灰，中性底不与霓虹点缀抢色。
    },
    # 浅色终端专用：深色文字、高对比柔和配色。
    "light": {
        "fg": "#2a3440", "bright": "#10151b", "muted": "#5f6b78", "meta": "#5f6b78", "dim": "#8792a0",
        "border": "#b8c2cc", "surface": "default",
        "accent": "#0b7ec2", "prompt": "#0b7ec2", "activity": "#b7791f",
        "success": "#2f855a", "warning": "#b7791f", "error": "#c53030",
        "thinking": "#64748b", "guide": "#94a3b8",
        "c1": "#0b7ec2", "c2": "#975a16", "c3": "#3d4753", "c4": "#2b6cb0", "c5": "#b7791f", "c6": "#718096",
        "usage_chart_1": "#0b7ec2", "usage_chart_2": "#2b6cb0", "usage_chart_3": "#975a16", "usage_chart_4": "#2f855a",
        "usage_chart_5": "#b7791f", "usage_chart_6": "#6b46c1", "usage_chart_7": "#b83280", "usage_chart_8": "#718096",
        "band_bg": "#dcdfe5", "cursor": "#2b6cb0",  # 冷灰，比白终端底暗一档。
    },
    # 终端原生 16 色：全部用 ANSI 名与终端默认色，撤除背景填充与硬编码光标。
    "ansi": {
        "fg": "default", "bright": "ansiwhite", "muted": "ansibrightblack", "meta": "ansibrightblack",
        "dim": "ansibrightblack", "border": "ansibrightblack", "surface": "default",
        "accent": "ansicyan", "prompt": "ansicyan", "activity": "ansiyellow",
        "success": "ansigreen", "warning": "ansiyellow", "error": "ansired",
        "thinking": "ansibrightblack", "guide": "ansibrightblack",
        "c1": "ansicyan", "c2": "ansiyellow", "c3": "ansiwhite", "c4": "ansiblue", "c5": "ansiyellow", "c6": "ansiwhite",
        "usage_chart_1": "ansicyan", "usage_chart_2": "ansiblue", "usage_chart_3": "ansiyellow", "usage_chart_4": "ansigreen",
        "usage_chart_5": "ansiyellow", "usage_chart_6": "ansimagenta", "usage_chart_7": "ansired", "usage_chart_8": "ansiwhite",
        "band_bg": "default", "cursor": "default",
    },
}

# 类名 → 样式模板（三主题共用）。
CLASS_TEMPLATES = {
    "prompt": "{prompt} bold",
    "status.logo": "{dim}",
    "status.model": "{accent}",
    "status.path": "{fg}",
    "status.git": "{warning}",
    "status.cost": "{c2}",
    "status.usage": "{c3}",
    "status.context": "{c1}",
    "status.sep": "{border}",
    "status.hint": "{muted} italic",
    "status.activity": "{activity}",
    "completion-menu": "bg:{surface}",
    "completion-menu.completion": "bg:{surface} {c3}",
    "completion-menu.completion.current": "bg:{surface} bold {accent} noreverse",
    "completion-menu.meta.completion": "bg:{surface} {meta}",
    "completion-menu.meta.completion.current": "bg:{surface} bold {accent}",
    "completion-menu.multi-column-meta": "bg:{surface} {meta}",
    "completion-icon": "{accent}",
    "completion-command": "{bright}",
    "table.header": "bold {meta}",
    "table.total": "bold {fg}",
    "picker.title": "bold {accent}",
    "picker.subtitle": "{muted} italic",
    "picker.pointer": "bold {accent}",
    "picker.selected": "bold {accent}",
    "picker.description": "{muted}",
    "picker.hint": "{muted} italic",
    "picker.query": "{fg}",
    "picker.header": "bold {c4}",
    "picker.match": "bold {accent}",
    "completion.match": "bold {accent}",
    "todo.title": "bold {c4}",
    "todo.phase": "bold {c4}",
    "todo.completed": "fg:{success} strike",
    "todo.in_progress": "bold fg:{c5}",
    "todo.pending": "fg:{c6}",
    # 操作台结构：顶细线（告警态）、通栏输入带底色。
    "composer.rule": "{border}",
    "composer.rule.alert": "{warning}",
    "composer.band": "bg:{band_bg}",
    "input.skill": "{c2} bold",
    "input.file": "{c2} bold",
    "input.shell": "{warning} bold",
    # 状态条权限风险分级：只读中性、工作区可写强调、全权限与无沙箱降级暖警。
    "status.mode": "{muted}",
    "status.mode.read": "{muted}",
    "status.mode.write": "{accent}",
    "status.mode.danger": "{warning} bold",
    "status.work_mode": "{muted}",
    "status.work_mode.active": "{accent}",
    "status.thinking.idle": "{fg}",
    "status.thinking.off": "{muted}",
    "status.thinking.on": "{accent}",
    "status.thinking.low": "{c2}",
    "status.thinking.medium": "{thinking}",
    "status.thinking.high": "{warning}",
    "status.thinking.xhigh": "{warning} bold",
    "status.thinking.max": "{c6} bold",
    # 转录流语义状态与用户消息锚点。
    "transcript.user_bar": "{accent}",
    "transcript.success": "{success}",
    "transcript.warning": "{warning}",
    "transcript.error": "{error}",
    "transcript.thinking": "{thinking} italic",
    "transcript.guide": "{guide}",
    "transcript.activity": "{muted}",
    # 详情区 diff 行：增删行复用成功/错误语义色。
    "diff.add": "{success}",
    "diff.del": "{error}",
    # /usage 面板两级页签与辅助提示分层。
    "usage.tab": "{c3}",
    "usage.period.selected": "{fg} bold",
    "usage.keyhint": "{border} italic",
    "usage.footnote": "{dim}",
}

# 个别主题对少数类的取舍与共用模板不同，在这里显式覆盖。
THEME_CLASS_OVERRIDES = {
    # 高对比：强调色加粗给模型名与图标，提示不斜体，表头用亮白、合计行用强调色、选择器标题用白。
    "contrast": {
        "status.model": "{accent} bold",
        "status.hint": "{muted}",
        "status.activity": "{activity} bold",
        "completion-icon": "{accent} bold",
        "completion-command": "{bright} bold",
        "table.header": "bold {muted}",
        "table.total": "bold {accent}",
        "picker.title": "bold {fg}",
        "transcript.thinking": "{thinking}",
        "usage.keyhint": "{meta}",
    },
    # 霓虹：选择器指针用品红，与提示符同色。
    "neon": {
        "picker.pointer": "bold {prompt}",
    },
    # 浅色：浅底上用 dim 斜体保持按键提示柔和可读。
    "light": {
        "usage.keyhint": "{dim} italic",
    },
}


# 16 色/更低色深终端的降级模板：剥离通栏输入带与补全菜单的背景填充，
# 只用前景色与粗体表达层级，避免量化后的底色块贴在不匹配的终端背景上。
_NO_BAND_OVERRIDES = {
    "composer.band": "",
    "completion-menu": "",
    "completion-menu.completion": "{c3}",
    "completion-menu.completion.current": "bold {accent} noreverse",
    "completion-menu.meta.completion": "{meta}",
    "completion-menu.meta.completion.current": "bold {accent}",
    "completion-menu.multi-column-meta": "{meta}",
}


def _styles_for(name: str, band: bool = True) -> Dict[str, str]:
    tokens = THEME_TOKENS[name]
    templates = {**CLASS_TEMPLATES, **THEME_CLASS_OVERRIDES.get(name, {})}
    if not band:
        templates = {**templates, **_NO_BAND_OVERRIDES}
    styles = {cls: template.format(**tokens) for cls, template in templates.items()}
    styles.update({f"usage_chart_{i}": tokens.get(f"usage_chart_{i}", "") for i in range(1, 9)})
    return styles


PT_STYLES = {name: _styles_for(name) for name in THEME_TOKENS}
PT_STYLES_PLAIN_BAND = {name: _styles_for(name, band=False) for name in THEME_TOKENS}
# 与 config.settings.UI_THEMES 保持一致（config 不 import cli）。
assert set(PT_STYLES) >= {"default", "contrast", "neon", "light", "ansi"}
PT_STYLE = PromptStyle.from_dict(PT_STYLES["default"])


def style_for(theme: str, low_color: bool = False):
    """按主题名取样式；未知主题回落默认。低色终端撤除背景填充。"""
    table = PT_STYLES_PLAIN_BAND if low_color else PT_STYLES
    return PromptStyle.from_dict(table.get(theme, table["default"]))


def display_width(text: str) -> int:
    """显示列数与 prompt_toolkit 的光标、折行计算保持一致。"""
    return get_cwidth(text)


def pad(text: str, width: int, right: bool = False) -> str:
    """按显示宽度补齐；`right` 为真时右对齐。"""
    gap = max(0, width - display_width(text))
    return " " * gap + text if right else text + " " * gap


def clear_terminal() -> None:
    """清空当前终端可视区并把光标归位到左上角（保留终端滚动历史）；非 TTY 静默跳过。"""
    if not sys.stdout.isatty():
        return
    stream = getattr(sys.stdout, "original_stdout", sys.stdout)
    try:
        stream.write("\x1b[2J\x1b[H")
        stream.flush()
    except OSError:
        pass


def emit(state, text: str = "", style: str = "") -> None:
    """报告面板挂接时收集行（纯文本或 (样式, 文本) 片段列表）；未挂接（非交互/测试）时直接打印。"""
    sink = getattr(state, "report_lines", None)
    if isinstance(text, list):
        if sink is None:
            print("".join(t for _, t in text))
        else:
            sink.append(text)
        return
    if sink is None:
        print(text)
    else:
        sink.append((text, style))


def print_help(state=None, *, expanded=False) -> None:
    emit(state, "常用操作", "bold")
    descriptions = {name: desc for name, desc, *_ in COMMANDS}
    for name in COMMON_COMMANDS:
        emit(state, f"  {name:<15}{descriptions[name]}")
    if not expanded:
        emit(state, HELP_HINT)
        return
    emit(state, "更多专业命令", "bold")
    extra = getattr(getattr(state, "completer", None), "extra_commands", ())
    entries = [c for c in [*COMMANDS, *extra] if c[0] not in COMMON_COMMANDS]
    rank = {name: i for i, name in enumerate(usage_stats.ordered([c for c, *_ in entries]))}
    width = max(display_width(c) for c, *_ in entries) + 2
    for command, description, *rest in sorted(entries, key=lambda e: rank[e[0]]):
        icon = ICONS.get(command, "")
        prefix = f"{icon} " if icon else "  "
        head = f"  {prefix}{command:<{width}}{description}"
        detail = rest[0] if rest else ""
        if detail:
            # 细节同行追加，暗色注释样式（跟随主题 muted token）。
            emit(state, [("", head), ("class:picker.description", f"  {detail}")])
        else:
            emit(state, head)
    label = "> 命令"
    emit(state, [("", f"    {label}{' ' * (width - display_width(label))}透传到用户 shell 执行"),
                 ("class:picker.description", "  不经模型与权限面；`> cd` 成功后切换会话目录")])


def fmt_window(value: int) -> str:
    """把上下文窗口压成 128k / 1M。"""
    if value >= 1_000_000:
        return f"{value / 1_000_000:.0f}M"
    if value >= 1_000:
        return f"{value / 1_000:.0f}k"
    return str(value)


def fmt_tokens(value: int) -> str:
    """把 token 计数压成一位小数（880 / 98.0k / 35.9M）。"""
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}M"
    if value >= 1_000:
        return f"{value / 1_000:.1f}k"
    return str(value)


def context_bar(used: int, total: int, width: int, compact_at: int = 0) -> str:
    """在给定列宽内画格子进度条：■ 已用 / □ 未用 / ▧ 压缩区间，右端百分比与容量；格子数随宽度缩放。"""
    capacity = fmt_window(total)
    ratio = max(0.0, min(used / total, 1.0)) if total else 0.0
    label = f"{ratio:.0%}"
    room = width - len(capacity) - 2 - len(label)
    if room <= 0:
        return f"{label} {capacity}"
    boundary = room
    if compact_at and total and compact_at < total:
        boundary = min(room - 1, max(1, round(compact_at / total * room)))
    filled = min(round(ratio * room), boundary)
    bar = "■" * filled + "□" * (boundary - filled) + "▧" * (room - boundary)
    return f"{bar} {label} {capacity}"


# 思考强度圆形扇面水位与实心五角星图标（全平台单宽 width=1，不含 emoji）。
THINKING_GLYPHS = {
    "default": "",
    "off": "○",
    "on": "◉",
    "minimal": "◔",
    "low": "◔",
    "medium": "◑",
    "high": "◕",
    "xhigh": "●",
    "ultra": "★",
    "max": "★",
}

_THINKING_CLASS_VARIANT = {
    "off": "off",
    "on": "on",
    "minimal": "low",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "xhigh",
    "ultra": "max",
    "max": "max",
}

# 真彩运行态呼吸/流光色板：(颜色环元组, 周期秒数, 是否加粗)。
_THINKING_PULSE_DARK = {
    "on": (("#2b8fb3", "#7ef9ff"), 2.6, False),
    "minimal": (("#4b98b8", "#8ce4ff"), 2.8, False),
    "low": (("#4b98b8", "#8ce4ff"), 2.8, False),
    "medium": (("#8b6fd9", "#d8b4fe"), 2.4, False),
    "high": (("#c48536", "#ffe082"), 2.0, False),
    "xhigh": (("#f5b041", "#ff6b4a"), 1.8, True),
    "ultra": (("#c084fc", "#ff6ec7", "#ffb86c"), 3.0, True),
    "max": (("#c084fc", "#ff6ec7", "#ffb86c"), 3.0, True),
}
_THINKING_PULSE_LIGHT = {
    "on": (("#0b7285", "#0284c7"), 2.6, False),
    "minimal": (("#0e7490", "#2563eb"), 2.8, False),
    "low": (("#0e7490", "#2563eb"), 2.8, False),
    "medium": (("#6d28d9", "#9333ea"), 2.4, False),
    "high": (("#b45309", "#d97706"), 2.0, False),
    "xhigh": (("#c2410c", "#dc2626"), 1.8, True),
    "ultra": (("#7c3aed", "#db2777", "#ea580c"), 3.0, True),
    "max": (("#7c3aed", "#db2777", "#ea580c"), 3.0, True),
}


def _hex_to_rgb(color: str) -> tuple[int, int, int]:
    raw = color.lstrip("#")
    return int(raw[0:2], 16), int(raw[2:4], 16), int(raw[4:6], 16)


def _lerp_hex(c1: str, c2: str, t: float) -> str:
    r1, g1, b1 = _hex_to_rgb(c1)
    r2, g2, b2 = _hex_to_rgb(c2)
    r = round(r1 + (r2 - r1) * t)
    g = round(g1 + (g2 - g1) * t)
    b = round(b1 + (b2 - b1) * t)
    return f"#{r:02x}{g:02x}{b:02x}"


def _sample_pulse_color(stops: tuple[str, ...], phase: float, period: float) -> str:
    """按周期在色标间平滑插值：2 色走余弦呼吸往返，3+ 色走循环流光。"""
    if len(stops) <= 1 or period <= 0:
        return stops[0]
    if len(stops) == 2:
        t = 0.5 - 0.5 * math.cos(2.0 * math.pi * (phase % period) / period)
        return _lerp_hex(stops[0], stops[1], t)
    pos = ((phase % period) / period) * len(stops)
    idx = int(pos) % len(stops)
    nxt = (idx + 1) % len(stops)
    frac = 0.5 - 0.5 * math.cos(math.pi * (pos - int(pos)))
    return _lerp_hex(stops[idx], stops[nxt], frac)


def thinking_badge(
    level: str,
    *,
    pulse_phase: Optional[float] = None,
    theme: str = "default",
    truecolor: bool = True,
) -> tuple[str, str]:
    """返回思考强度的单宽水位图标与样式串；`default` 返回空。

    - 空闲（`pulse_phase is None`）：`off` 用暗色 `status.thinking.off`，其余开启档统一用常规前景色
      `status.thinking.idle`，避免待机时彩色与安全告警抢戏。
    - 运行中（`pulse_phase is not None`）：真彩终端按正弦缓动输出呼吸/流光前景色；
      低色深或 `ansi`/`contrast` 主题退回对应档位的静态主题着色类。
    """
    key = (level or "").strip().lower()
    glyph = THINKING_GLYPHS.get(key, "")
    if not glyph:
        return "", ""
    if key == "off":
        return glyph, "class:status.thinking.off"
    if pulse_phase is None:
        return glyph, "class:status.thinking.idle"
    variant = _THINKING_CLASS_VARIANT.get(key, "on")
    if not truecolor or theme in ("ansi", "contrast"):
        return glyph, f"class:status.thinking.{variant}"
    palette = _THINKING_PULSE_LIGHT if theme == "light" else _THINKING_PULSE_DARK
    spec = palette.get(key)
    if spec is None:
        return glyph, f"class:status.thinking.{variant}"
    stops, period, bold = spec
    color = _sample_pulse_color(stops, float(pulse_phase), period)
    return glyph, f"fg:{color} bold" if bold else f"fg:{color}"


# 沙箱权限的全平台单宽图标（不含 emoji，不依赖 Nerd Font）；审批偏好不做图标。
SANDBOX_MODE_GLYPHS = {
    "read-only": "▢",
    "workspace-write": "▣",
    "danger-full-access": "▲",
}
SANDBOX_DEGRADED_GLYPH = "!"
_APPROVAL_NAMES = frozenset({"hitl", "on-request", "never"})


def format_permission_glyph(
    mode: str,
    *,
    approval: str = "on-request",
    sandbox_available: bool = True,
) -> tuple[str, str]:
    """把沙箱写边界与降级态编码为单宽图标，非默认审批偏好保持文本附带。

    同时兼容历史拼接串（如 `workspace-write · 无沙箱降级 · hitl`），便于测试与外部调用平滑过渡。
    返回 `(label_text, variant)`，`variant` 取 `read` / `write` / `danger`。
    """
    raw = (mode or "").strip()
    if not raw:
        return "", "read"

    degraded = not sandbox_available
    resolved_approval = (approval or "on-request").strip()
    parts = [segment.strip() for segment in raw.split("·") if segment.strip()]
    base_mode = parts[0] if parts else raw
    for extra in parts[1:]:
        if extra == "无沙箱降级":
            degraded = True
        elif extra in _APPROVAL_NAMES:
            resolved_approval = extra

    glyph = SANDBOX_MODE_GLYPHS.get(base_mode, GLYPH["mode"])
    if degraded:
        glyph += SANDBOX_DEGRADED_GLYPH
    if resolved_approval and resolved_approval != "on-request":
        glyph = f"{glyph} · {resolved_approval}"

    if degraded or base_mode == "danger-full-access":
        variant = "danger"
    elif base_mode == "workspace-write":
        variant = "write"
    else:
        variant = "read"
    return glyph, variant


def _mode_variant(label: str) -> str:
    """权限段的风险分级：全权限或无沙箱降级为 danger，工作区可写为 write，只读为 read。"""
    if "无沙箱降级" in label or "!" in label or "▲" in label or label.startswith("danger-full-access"):
        return "danger"
    if "▣" in label or label.startswith("workspace-write"):
        return "write"
    return "read"


# 状态条的会话累计用量段，顺序即显示顺序；窄屏时四段同进同退。
COUNTERS = ("tok_in", "tok_read", "tok_out", "tok_total")


def counter_parts(usage):
    """会话累计用量的四个计数段；`usage` 为 `(输入, 输出, 缓存读, 缓存写)`，与计费同一顺序。

    Agno 的输入 token 在 OpenAI 兼容协议下已含缓存命中，所以 ↓ 只报新输入（输入 − 缓存读），
    合计取 输入 + 输出，恰好等于 ↓ + ≡ + ↑；会话还没有用量时四段都不出。
    """
    if not usage or not any(usage):
        return {}
    inp, out, cache_read, _cache_write = usage
    return {
        "tok_in": f"{GLYPH['tok_in']} {fmt_tokens(max(inp - cache_read, 0))}",
        "tok_read": f"{GLYPH['tok_read']} {fmt_tokens(cache_read)}",
        "tok_out": f"{GLYPH['tok_out']} {fmt_tokens(out)}",
        "tok_total": f"{GLYPH['tok_total']} {fmt_tokens(inp + out)}",
    }


def editor_status(
    width,
    *,
    logo,
    model,
    cwd,
    git,
    tokens,
    window,
    compact_at,
    bar_min,
    bar_max,
    mode="",
    usage=None,
    work_mode="",
    approval="on-request",
    sandbox_available=True,
    unsandboxed_trusted=False,
    detail=False,
    warning_ratio=1,
    thinking="",
    thinking_phase: Optional[float] = None,
    theme: str = "default",
    truecolor: bool = True,
):
    """按可见列排版一行状态；权限图标最后让位：缩目录 → git 降级 → 用量四段 → 撤上下文条 → 隐 git/路径/logo/工作模式 → 权限图标。"""
    if width < 1:
        return []
    sep = " · "
    mode_glyph, mode_variant = format_permission_glyph(
        mode, approval=approval, sandbox_available=sandbox_available,
    )
    work_label = (work_mode or "").strip()
    if not detail:
        logo = thinking = ""
        usage = None
        model = model.removeprefix("default:")
        if work_label == "default":
            work_label = ""
        if mode == "workspace-write" and approval == "on-request":
            mode_glyph = ""
    if not sandbox_available:
        mode_glyph = "无系统隔离 · 已放行" if unsandboxed_trusted else "无系统隔离"
        mode_variant = "danger"
    warning = "上下文即将压缩" if compact_at and tokens is not None and tokens >= compact_at * warning_ratio else ""
    think_glyph, think_style = thinking_badge(
        thinking, pulse_phase=thinking_phase, theme=theme, truecolor=truecolor,
    )
    parts = {
        "logo": logo,
        "work_mode": work_label,
        "mode": mode_glyph,
        "warning": warning,
        "model": model,
        "path": cwd,
        "git": (git.display() if detail else git.branch) if git else "",
        **counter_parts(usage),
    }
    for key in parts:
        parts[key] = sanitize(parts[key]).replace("\n", " ").replace("\t", " ")
    context = fmt_window(window) if detail and window else ""
    if context and tokens is not None:
        context = f"{max(0.0, min((tokens or 0) / window, 1.0)):.0%} {context}"

    think_extra = (1 + display_width(think_glyph)) if think_glyph else 0

    def required():
        lengths = []
        for key, value in parts.items():
            if not value:
                continue
            w = display_width(value)
            if key == "model" and think_extra:
                w += think_extra
            lengths.append(w)
        return sum(lengths) + len(sep) * max(0, len(lengths) - 1) + (2 + len(context) if context else 0)

    overflow = required() - width
    if overflow > 0 and parts["path"]:
        path_width = display_width(parts["path"])
        parts["path"] = ellipsize(parts["path"], max(min(8, path_width), path_width - overflow))
    if required() > width and git:
        parts["git"] = git.branch
    if required() > width:
        for key in COUNTERS:
            parts.pop(key, None)
    if required() > width:
        context = ""
    for key in ("git", "path", "logo", "work_mode"):
        if required() > width:
            parts[key] = ""
    if required() > width:
        if not sandbox_available:
            return [("class:status.mode.danger", ellipsize(mode_glyph, width) if width >= 10 else ellipsize("无隔离", width))]
        parts["warning"] = ""
        if required() > width:
            parts["mode"] = ""
    if think_extra and width > think_extra + 2:
        parts["model"] = ellipsize(parts["model"], width - think_extra)
    else:
        think_glyph = ""
        think_style = ""
        parts["model"] = ellipsize(parts["model"], width)

    fragments = []
    for key, text in parts.items():
        if text:
            if fragments:
                fragments.append(("class:status.sep", sep))
            if key == "warning":
                fragments.append(("class:status.mode.danger", text))
            elif key == "mode":
                cls = f"class:status.mode.{mode_variant}"
                fragments.append((cls, text))
            elif key == "work_mode":
                cls = "class:status.work_mode" if text == "default" else "class:status.work_mode.active"
                fragments.append((cls, text))
            elif key == "model":
                fragments.append(("class:status.model", text))
                if think_glyph:
                    fragments.append(("", " "))
                    fragments.append((think_style, think_glyph))
            elif key in COUNTERS:
                fragments.append(("class:status.usage", text))
            else:
                fragments.append((f"class:status.{key}", text))
    if context:
        room = width - sum(display_width(text) for _, text in fragments)
        bar_width = min(room - 2, bar_max)
        if tokens is not None and bar_width >= max(bar_min, len(context)):
            context = context_bar(tokens or 0, window, bar_width, compact_at)
        fragments.append(("", " " * (room - len(context))))
        fragments.append(("class:status.context", context))
    return fragments


def completion_rows(completions, index, columns, max_rows=10):
    """补全菜单：指针、对齐的命令列与右侧滚动条；每行是 (style, text) 片段。"""
    total = len(completions)
    if not total or columns < 16:
        return []
    visible = max(1, min(total, max_rows))
    start = 0
    if index is not None and index >= visible:
        start = min(index - visible + 1, total - visible)
    window = completions[start:start + visible]
    names = [completion.display_text or completion.text for completion in window]
    # 列宽按全部匹配项的最长命令名固定，避免滚动窗口滑过长命令时描述列左右跳动。
    name_width = min(
        max(display_width(c.display_text or c.text) for c in completions),
        max(8, columns // 2),
    )
    thumb = max(1, round(visible * visible / total))
    thumb_start = 0 if total <= visible else round(start * (visible - thumb) / (total - visible))
    meta_width = max(1, columns - 5 - name_width)
    rows = []
    for offset, completion in enumerate(window):
        current = index is not None and start + offset == index
        name = names[offset]
        base = "class:completion-menu.completion.current" if current else ""
        row = [(base, f"{GLYPH['pointer']} " if current else "  ")]
        limit = name_width - (1 if display_width(name) > name_width else 0)
        used = 0
        for style, text in completion.display or [("", completion.text)]:
            for char in text:
                width = display_width(char)
                if used + width > limit:
                    break
                row.append((f"{base} {style}".strip(), char))
                used += width
            else:
                continue
            break
        if display_width(name) > name_width:
            row.append((base, "…"))
            used += 1
        row.append(("", " " * max(1, name_width - used + 2)))
        meta = ellipsize(completion.display_meta_text or "", meta_width)
        row.append((
            "class:completion-menu.meta.completion.current" if current
            else "class:completion-menu.meta.completion",
            meta,
        ))
        remainder = columns - 5 - name_width - display_width(meta)
        row.append(("", " " * max(0, remainder)))
        in_thumb = thumb_start <= offset < thumb_start + thumb
        row.append((
            "class:completion-icon" if in_thumb else "class:completion-menu.meta.completion",
            "█" if in_thumb else "│",
        ))
        rows.append(row)
    return rows


class StatusLine:
    """单行状态：用 \\r 原地刷新；输出正文前必须先 clear，避免交错。"""

    def __init__(self) -> None:
        self._text = ""

    def _write(self, text: str) -> None:
        if not sys.stdout.isatty() or os.environ.get("NO_COLOR"):
            return
        sys.stdout.write("\r\x1b[K" + text)
        sys.stdout.flush()

    def update(self, text: str) -> None:
        if text == self._text:
            return
        self._text = text
        self._write(text)

    def clear(self) -> None:
        if self._text:
            self._text = ""
            self._write("")


def _raw_tty_stdout():
    """绕过 prompt_toolkit `patch_stdout(raw=False)` 的 ESC 转义，取底层 TTY 输出流。"""
    if os.environ.get("NO_COLOR"):
        return None
    stream = getattr(sys.stdout, "original_stdout", None) or sys.stdout
    try:
        return stream if stream.isatty() else None
    except Exception:
        return None


def set_cursor_color(color: str) -> None:
    """用 OSC 12 设置光标颜色；不支持的终端或 NO_COLOR 时跳过。"""
    stream = _raw_tty_stdout()
    if stream is not None:
        stream.write(f"\x1b]12;{color}\x07")
        stream.flush()


def reset_cursor_color() -> None:
    """恢复终端默认光标颜色（OSC 112）。"""
    stream = _raw_tty_stdout()
    if stream is not None:
        stream.write("\x1b]112\x07")
        stream.flush()


def ellipsize(text: str, width: int) -> str:
    """按显示宽度截断，保留省略号。"""
    if width <= 0 or display_width(text) <= width:
        return text
    out = ""
    for ch in text:
        if display_width(out + ch) > width - 1:
            break
        out += ch
    return out + "…"


TODO_STYLES = {
    "completed": "class:todo.completed",
    "in_progress": "class:todo.in_progress",
    "pending": "class:todo.pending",
}
TODO_MARKS = {"completed": "✔", "in_progress": "▶", "pending": "·"}


def todo_lines(todos, width: int) -> list:
    """TODO 树：阶段分组、完成计数、当前阶段展开、当前任务强调。"""
    if not todos:
        return []
    order: list = []
    grouped: dict = {}
    for index, item in enumerate(todos, 1):
        phase = item.get("phase") or "任务"
        if phase not in grouped:
            grouped[phase] = []
            order.append(phase)
        grouped[phase].append((index, item))

    done = sum(1 for item in todos if item.get("status") == "completed")
    lines = [("class:todo.title", f"TODO {done}/{len(todos)}")]
    active_phase = next(
        (item.get("phase") or "任务" for item in todos if item.get("status") == "in_progress"), None
    )
    if active_phase is None:
        active_phase = next(
            (item.get("phase") or "任务" for item in todos if item.get("status") == "pending"), None
        )
    if active_phase is None:
        active_phase = order[-1]

    for position, phase in enumerate(order):
        items = grouped[phase]
        branch = "└─" if position == len(order) - 1 else "├─"
        count_done = sum(1 for _, item in items if item.get("status") == "completed")
        header = f"{branch} {phase} {count_done}/{len(items)}"
        lines.append(("class:todo.phase", ellipsize(header, width)))
        if phase != active_phase:
            continue
        stem = "   " if position == len(order) - 1 else "│  "
        for order_index, (index, item) in enumerate(items):
            glyph = "└─" if order_index == len(items) - 1 else "├─"
            status = item.get("status", "pending")
            mark = TODO_MARKS.get(status, TODO_MARKS["pending"])
            prefix = ellipsize(f"{stem}{glyph} {mark} {index}. ", max(1, width - 1))
            body_width = max(1, width - display_width(prefix))
            for offset, chunk in enumerate(_wrap(item.get("text", ""), body_width)):
                lead = prefix if offset == 0 else " " * display_width(prefix)
                lines.append((TODO_STYLES.get(status, TODO_STYLES["pending"]), ellipsize(lead + chunk, width)))
    limit = 12
    if len(lines) > limit:
        active = TODO_STYLES["in_progress"]
        current = next((line for line in lines[limit:] if line[0] == active), None)
        kept = lines[:limit] if current is None else lines[:limit - 1] + [current]
        hidden = len(lines) - len(kept)
        lines = kept + [("class:todo.pending", ellipsize(f"… 还有 {hidden} 行；/todos 查看全部", width))]
    return lines


def _wrap(text: str, width: int) -> list:
    """按显示宽度折行；超长词硬切，保证每行不超过 width。"""
    width = max(1, width)
    out: list = []
    current = ""

    def hard_cut(word: str) -> None:
        nonlocal current
        for char in word:
            if display_width(current + char) > width:
                if current:
                    out.append(current)
                current = ""
            current += char

    for word in str(text).split():
        candidate = f"{current} {word}".strip() if current else word
        if display_width(candidate) <= width:
            current = candidate
            continue
        if current:
            out.append(current)
            current = ""
        hard_cut(word)
    if current:
        out.append(current)
    return out or [""]


def wrap(text: str, width: int) -> list:
    """按显示宽度折行（`_wrap` 的公开入口，审批理由与面板共用）。"""
    return _wrap(text, width)


# ANSI 命名色 → SGR 前景码；`token_ansi` 服务滚动历史与用户消息补显行的语义着色。
_ANSI_NAMED = {
    "ansiblack": 30, "ansired": 31, "ansigreen": 32, "ansiyellow": 33,
    "ansiblue": 34, "ansimagenta": 35, "ansicyan": 36, "ansiwhite": 37,
    "ansibrightblack": 90, "ansibrightred": 91, "ansibrightgreen": 92,
    "ansibrightyellow": 93, "ansibrightblue": 94, "ansibrightmagenta": 95,
    "ansibrightcyan": 96, "ansibrightwhite": 97,
}


def token_ansi(token: str, theme: str = "default", *, italic: bool = False, bg: bool = False) -> str:
    """主题 token → SGR 前景/背景色前缀，供 ANSI 输出路径使用；default/未知返回空串。"""
    value = str(THEME_TOKENS.get(theme, THEME_TOKENS["default"]).get(token, ""))
    prefix = "\x1b[3m" if italic and theme != "contrast" else ""
    if not value or value == "default":
        return prefix
    if value.startswith("#"):
        digits = value[1:]
        if len(digits) == 3:
            digits = "".join(ch * 2 for ch in digits)
        try:
            red, green, blue = int(digits[0:2], 16), int(digits[2:4], 16), int(digits[4:6], 16)
        except ValueError:
            return prefix
        return f"{prefix}\x1b[{48 if bg else 38};2;{red};{green};{blue}m"
    if bg:
        return prefix
    code = _ANSI_NAMED.get(value)
    return f"{prefix}\x1b[{code}m" if code else prefix


# Markdown 主题：标题/引用/行内码/列表映射到主题语义 token；代码块按主题选
# 无背景或浅底友好的语法主题（不铺厚重不透明底块）。
_DARK_CODE_THEME = "monokai"
_LIGHT_CODE_THEME = "default"
_ANSI_CODE_THEME = "ansi_dark"


def markdown_theme(theme: str = "default"):
    """把主题语义 token 映射成 Rich 的 markdown.* 样式表；未知主题回落默认。"""
    from rich.theme import Theme

    source = THEME_TOKENS.get(theme, THEME_TOKENS["default"])
    # prompt_toolkit 与 Rich 对终端原生颜色使用不同的名称。
    tokens = {
        key: (value.removeprefix("ansi").replace("bright", "bright_", 1)
              if value.startswith("ansi") else value)
        for key, value in source.items()
    }
    return Theme({
        "markdown.h1": f"bold {tokens['bright']}",
        "markdown.h2": f"bold {tokens['accent']}",
        "markdown.h3": f"bold {tokens['activity']}",
        "markdown.h4": f"bold {tokens['fg']}",
        "markdown.h5": f"bold {tokens['fg']}",
        "markdown.h6": f"bold {tokens['muted']}",
        "markdown.block_quote": tokens["muted"],
        "markdown.code": tokens["c3"],
        "markdown.item.bullet": f"bold {tokens['accent']}",
        "markdown.item.number": f"bold {tokens['accent']}",
        "markdown.link": f"underline {tokens['accent']}",
        "markdown.link_url": tokens["muted"],
    })


def code_theme_for(theme: str = "default") -> str:
    """按主题选语法高亮主题：浅色终端用浅底友好的 default，ansi 用终端原生色。"""
    if theme == "light":
        return _LIGHT_CODE_THEME
    if theme == "ansi":
        return _ANSI_CODE_THEME
    return _DARK_CODE_THEME




def report_lines(title, lines, scroll, columns, rows, *, footer_hint=True, footer_text=None):
    """只读报告面板：边框、标题、滚动正文与页脚；每行是 (style, text) 片段。"""
    width = max(24, columns)
    inner = width - 4
    body_rows = max(1, rows - (4 if footer_hint else 2))
    total = len(lines)
    scroll = max(0, min(scroll, max(0, total - body_rows)))
    head = f" {title} "
    top = [
        ("class:status.sep", "╭─"),
        ("class:picker.title", head),
        ("class:status.sep", "─" * max(0, width - 3 - display_width(head)) + "╮"),
    ]
    footer = footer_text or "↑↓ 滚动 · Esc 关闭"
    if total > body_rows:
        footer += f" · {scroll + 1}–{min(total, scroll + body_rows)}/{total}"
    out = [top]
    for index in range(body_rows):
        item = lines[scroll + index] if scroll + index < total else ""
        if isinstance(item, list):
            frags = []
            used = 0
            for style, text in item:
                if used >= inner:
                    break
                take = ellipsize(text, inner - used)
                frags.append((style, take))
                used += display_width(take)
            if used < inner:
                frags.append(("", " " * (inner - used)))
            out.append([("class:status.sep", "│ "), *frags, ("class:status.sep", " │")])
            continue
        text, style = item if isinstance(item, tuple) else (item, "")
        out.append([
            ("class:status.sep", "│ "),
            (style, pad(ellipsize(text, inner), inner)),
            ("class:status.sep", " │"),
        ])
    if not footer_hint:
        out.append([("class:status.sep", "╰" + "─" * (width - 2) + "╯")])
        return out
    out.append([("class:status.sep", "├" + "─" * (width - 2) + "┤")])
    out.append([
        ("class:status.sep", "│ "),
        ("class:usage.keyhint", pad(ellipsize(footer, inner), inner)),
        ("class:status.sep", " │"),
    ])
    out.append([("class:status.sep", "╰" + "─" * (width - 2) + "╯")])
    return out
