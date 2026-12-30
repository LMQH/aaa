"""config.toml：可调设置的键表、读写与校验。

程序是唯一写入方：用户通过 `/config` 修改，界面上不暴露文件本身。
文件缺失、缺键或含未知键时回落本节声明的默认值；非法值不静默采用，记入
`Settings.warnings` 由 `cli` 提示。
"""

import json
import os
import re
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..boundary.policy import (
    APPROVAL_ON_REQUEST,
    APPROVAL_POLICIES,
    DEFAULT_MODE,
    MODES,
)
from ..model.governance import (
    ModelGovernance,
    default_governance,
    parse_governance,
    serialize_governance,
)
from .instances import atomic_write, short_lock
from .paths import (
    CONFIG_FILE,
    KNOWLEDGE_DATA_ROOT,
    MEMORY_DATA_ROOT,
    USER_SKILLS_DEFAULT,
)

# 生效方式：
#   runtime   —— 改完立即重建 Agent（模型、上下文、工具、记忆）
#   immediate —— 下一次使用时生效，不必重建
#   restart   —— 进程级设置，下次启动生效
APPLY_RUNTIME = "runtime"
APPLY_IMMEDIATE = "immediate"
APPLY_RESTART = "restart"


def _modes() -> Tuple[str, ...]:
    """权限模式名单的唯一来源在 boundary。"""
    return tuple(MODES)


def _approvals() -> Tuple[str, ...]:
    """交互偏好名单的唯一来源在 boundary。"""
    return tuple(APPROVAL_POLICIES)


# 主题名单：cli.ui 的 PT_STYLES 必须与此一致（config 不 import cli）。
UI_THEMES = ("default", "contrast", "neon", "light", "ansi")


def _web_search_providers() -> Tuple[str, ...]:
    """可选的网页搜索服务；只列名字，不加载搜索客户端。"""
    from ..tools.builtin.web_search import PROVIDERS

    return ("off", *PROVIDERS)


def _themes() -> Tuple[str, ...]:
    return UI_THEMES


def _thinking_detail_modes() -> Tuple[str, ...]:
    return ("off", "summary", "full")


def _tool_detail_modes() -> Tuple[str, ...]:
    return ("minimal", "compact", "verbose")


def _activity_detail_modes() -> Tuple[str, ...]:
    return ("off", "compact", "verbose")


def _motion_modes() -> Tuple[str, ...]:
    return ("full", "reduced", "none")


def _paste_modes() -> Tuple[str, ...]:
    return ("ask", "silent")


def _paste_actions() -> Tuple[str, ...]:
    return ("fold", "raw", "file")


def _small_model_modes() -> Tuple[str, ...]:
    return ("auto", "on", "off")


def _log_levels() -> Tuple[str, ...]:
    return ("DEBUG", "INFO", "WARNING", "ERROR")


def _knowledge_vector_dbs() -> Tuple[str, ...]:
    """可用存储后端：内置 lancedb 与发现的插件；只列名字，不加载插件。"""
    from ..knowledge.builtin import vector_db_ids

    return vector_db_ids()


@dataclass(frozen=True)
class Key:
    """一个可配置项：路径、默认值、类型、界面说明、校验范围与展示元信息。"""

    path: str
    default: Any
    kind: str
    label: str
    minimum: Optional[float] = None
    maximum: Optional[float] = None
    choices: Optional[Callable[[], Tuple[str, ...]]] = None
    apply: str = APPLY_RUNTIME
    title: str = ""
    common: bool = False
    readonly_hint: str = ""
    hidden: bool = False
    option_descriptions: Tuple[Tuple[str, str], ...] = ()
    normalize: Optional[Callable[[str], str]] = None

    @property
    def group(self) -> str:
        return self.path.split(".", 1)[0]

    @property
    def short(self) -> str:
        return self.path.split(".", 1)[1]


# 键表顺序即 `/config` 菜单顺序；权限默认值由 `/permissions` 管理，默认 `workspace-write`。
KEYS: Tuple[Key, ...] = (
    Key("memory.source", "off", "str", "记忆引擎（通过 /memory 管理）",
        apply=APPLY_RESTART, title="记忆引擎", common=True,
        readonly_hint="请通过 /memory 命令切换记忆引擎"),
    Key("memory.data_root", str(MEMORY_DATA_ROOT), "str", "外置记忆数据根目录",
        apply=APPLY_RESTART, title="记忆数据目录"),
    Key("memory.user_id", "default", "str", "记忆归属的用户 id",
        title="记忆用户标识", common=True),
    Key("memory.delete_memories", True, "bool", "原生引擎允许模型删除单条记忆",
        title="允许删单条记忆", common=True),
    Key("memory.clear_memories", True, "bool", "原生引擎允许模型清空全部记忆",
        title="允许清空记忆", common=True),
    Key("memory.recall_limit", 5, "int", "外部引擎每轮召回条数",
        minimum=1, maximum=50, apply=APPLY_IMMEDIATE, title="每轮召回条数"),
    Key("memory.recall_chars", 4_000, "int", "召回块字符预算",
        minimum=200, maximum=20_000, apply=APPLY_IMMEDIATE, title="召回字符预算"),
    Key("memory.recall_timeout", 3.0, "float", "召回超时（秒）",
        minimum=0.1, maximum=30, apply=APPLY_IMMEDIATE, title="召回超时"),
    Key("memory.observe_timeout", 5.0, "float", "观察提交超时（秒）",
        minimum=0.1, maximum=60, apply=APPLY_IMMEDIATE, title="观察提交超时"),
    Key("memory.tool_timeout", 15.0, "float", "外置记忆工具调用超时（秒）",
        minimum=0.1, maximum=120, apply=APPLY_IMMEDIATE, title="记忆工具超时"),
    Key("memory.close_timeout", 5.0, "float", "外置记忆退出等待上限（秒）",
        minimum=0.1, maximum=60, apply=APPLY_IMMEDIATE, title="记忆退出超时"),
    Key("memory.list_limit", 10, "int", "`/memory` 列表每页条数",
        minimum=1, maximum=100, apply=APPLY_IMMEDIATE, title="记忆每页条数"),
    Key("knowledge.source", "off", "str", "知识库引擎（通过 /knowledge 管理）",
        apply=APPLY_RESTART, title="知识库引擎", common=True,
        readonly_hint="请通过 /knowledge 命令切换知识库引擎"),
    Key("knowledge.data_root", str(KNOWLEDGE_DATA_ROOT), "str", "知识库数据根目录",
        apply=APPLY_RESTART, title="知识库目录"),
    Key("knowledge.vector_db", "lancedb", "str", "内置知识库的向量存储",
        choices=_knowledge_vector_dbs, apply=APPLY_RESTART,
        title="向量存储后端", common=True,
        option_descriptions=(
            ("lancedb", "内置本地 LanceDB 向量存储"),
        )),
    Key("knowledge.embed_timeout", 30.0, "float", "嵌入请求超时（秒）",
        minimum=0.1, maximum=300, apply=APPLY_RESTART, title="嵌入请求超时"),
    Key("knowledge.search_limit", 5, "int", "每次检索返回条数",
        minimum=1, maximum=50, apply=APPLY_IMMEDIATE, title="检索返回条数"),
    Key("knowledge.search_chars", 6_000, "int", "检索结果字符预算",
        minimum=200, maximum=50_000, apply=APPLY_IMMEDIATE, title="检索字符预算"),
    Key("knowledge.search_timeout", 10.0, "float", "检索超时（秒）",
        minimum=0.1, maximum=120, apply=APPLY_IMMEDIATE, title="检索超时"),
    Key("context.history_runs", 15, "int", "保留的尾轮数",
        minimum=1, maximum=200, title="保留尾轮数", common=True),
    Key("context.compaction_budget", 10_000, "int", "压缩后保留的 token 预算",
        minimum=0, title="压缩保留预算", common=True),
    Key("context.threshold_ratio", 0.85, "float", "压缩阈值占窗口的比例",
        minimum=0.1, maximum=0.99, title="压缩触发比例", common=True),
    Key("context.threshold_reserve", 16_384, "int", "压缩阈值预留的 token",
        minimum=0, title="压缩预留余量"),
    Key("context.auto_compact", True, "bool",
        "启用模型切换与轮前自动压缩上下文（关闭后仍保留 Agno 原生阈值压缩与手动 /compact）",
        apply=APPLY_IMMEDIATE, title="自动压缩上下文", common=True),
    Key("project.enabled", True, "bool", "启用项目级扩展发现（仓库 .aaa/ 与 AGENTS.md）",
        apply=APPLY_RESTART, title="项目级扩展发现", common=True),
    Key("project.instructions_max_chars", 8000, "int", "项目 AGENTS.md 注入字符上限（0 不注入）",
        minimum=0, maximum=32_000, title="AGENTS.md 上限", common=True),
    Key("skills.user_enabled", True, "bool", "启用用户级技能发现（关闭后不读取用户级技能目录）",
        apply=APPLY_RESTART, title="用户级技能发现", common=True),
    Key("skills.user_dirs", USER_SKILLS_DEFAULT, "str",
        "用户级技能目录（默认 self=当前 Agent 自己的 skills/；多个路径用逗号或分号分隔，支持 ~；先写者同名优先，也是 create_skill 落盘目录）",
        apply=APPLY_RESTART, title="用户级技能目录", common=True),
    Key("model.timeout", 600, "int", "模型请求读超时（秒；连接超时独立上限 15s）",
        minimum=1, title="模型请求超时", common=True),
    Key("model.retries", 2, "int", "模型请求重试次数",
        minimum=0, maximum=10, title="模型重试次数", common=True),
    Key("model.retry_delay", 1.0, "float", "重试间隔（秒）",
        minimum=0, title="重试等待间隔"),
    Key("model.default_context_window", 1_000_000, "int", "渠道未声明窗口时的默认值",
        minimum=1_000, title="默认上下文窗口"),
    Key("model.small_model_mode", "auto", "str",
        "小模型适配模式（auto=窗口≤阈值自动精简，on=全局强制精简，off=始终完整模式）",
        choices=_small_model_modes, apply=APPLY_RUNTIME, title="小模型适配模式", common=True),
    Key("model.small_model_window_threshold", 32_768, "int",
        "auto 模式下自动启用小模型适配模式的上下文窗口上限（tokens）",
        minimum=4_096, apply=APPLY_RUNTIME, title="小模型窗口阈值"),
    Key("model.small_model_tool_call_limit", 20, "int",
        "小模型适配模式激活时的单轮工具调用上限（0 不限）",
        minimum=0, maximum=500, apply=APPLY_RUNTIME, title="小模型工具步数上限"),
    Key("tools.shell_timeout", 120, "int", "shell 超时（秒）",
        minimum=1, title="命令执行超时", common=True),
    Key("tools.shell_output_bytes", 1_000_000, "int", "shell 输出字节上限",
        minimum=100, title="命令输出上限"),
    Key("tools.shell_tail", 100, "int", "shell 返回的末尾行数",
        minimum=1, title="命令末尾行数"),
    Key("tools.file_max_lines", 2_000, "int", "文件工具行数上限",
        minimum=1, title="文件读取行数", common=True),
    Key("tools.file_max_length", 200_000, "int", "文件工具字符上限",
        minimum=1, title="文件字符上限"),
    Key("tools.file_max_image_bytes", 5_000_000, "int", "read_file 读图片的字节上限",
        minimum=1, title="读图字节上限"),
    Key("tools.web_search", "off", "str", "公开网页搜索服务",
        choices=_web_search_providers, apply=APPLY_RUNTIME,
        title="网页搜索服务", common=True,
        option_descriptions=(
            ("off", "关闭公开网页搜索工具"),
        )),
    Key("tools.web_fetch", True, "bool", "公开网页原文抓取工具（支持核实一手来源，禁止访问内网地址）",
        apply=APPLY_RUNTIME, title="网页原文抓取", common=True),
    Key("tools.web_fetch_timeout", 20.0, "float", "网页原文抓取超时（秒）",
        minimum=1.0, maximum=120.0, apply=APPLY_RUNTIME, title="网页抓取超时"),
    Key("tools.web_fetch_max_chars", 20_000, "int", "网页原文抓取返回字符上限",
        minimum=500, maximum=100_000, apply=APPLY_RUNTIME, title="网页抓取字符上限"),
    Key("images.max_per_request", 5, "int",
        "单次请求携带的图片张数预算，超出从最早的开始以占位文本替换；渠道/模型可覆盖",
        minimum=1, apply=APPLY_IMMEDIATE, title="单轮图片预算", common=True),
    Key("delegation.background_max_parallel", 32, "int", "后台委派并发上限",
        minimum=1, apply=APPLY_RESTART, title="后台委派并发", common=True),
    Key("delegation.timeout", 300.0, "float", "单项委派请求取消前的等待秒数",
        minimum=0.1, title="委派取消等待", common=True),
    Key("delegation.cancel_poll", 0.05, "float", "委派等待时检查取消的间隔秒数",
        minimum=0.01, title="取消轮询间隔"),
    Key("delegation.wait_min_ms", 1_000, "int", "委派等待时长下限（毫秒）",
        minimum=1, title="等待下限"),
    Key("delegation.wait_default_ms", 10_000, "int", "委派等待默认时长（毫秒）",
        minimum=1, title="默认等待时长"),
    Key("delegation.wait_max_ms", 120_000, "int", "委派等待时长上限（毫秒）",
        minimum=1, title="等待上限"),
    Key("delegation.summary_max_chars", 4000, "int", "单任务结果进入主会话的字符预算，超出则截断并落盘全文",
        minimum=500, title="委派摘要上限"),
    Key("workflow.timeout", 300.0, "float", "Workflow 后台运行请求取消前的等待秒数",
        minimum=0.1, title="Workflow 取消等待"),
    Key("workflow.cancel_poll", 0.05, "float", "Workflow 等待时检查取消的间隔秒数",
        minimum=0.01, title="Workflow 轮询间隔"),
    Key("workflow.summary_max_chars", 4000, "int", "Workflow 结果进入主会话的字符预算，超出则截断并落盘全文",
        minimum=500, title="Workflow 摘要上限"),
    Key("workflow.run_list_limit", 20, "int", "Workflow 运行记录列表条数",
        minimum=1, title="运行记录条数"),
    Key("boundary.default_mode", DEFAULT_MODE, "str", "默认权限模式（通过 /permissions 管理）",
        choices=_modes, apply=APPLY_RESTART,
        readonly_hint="权限与审批请通过 /permissions 管理。", hidden=True),
    Key("boundary.default_approval", APPROVAL_ON_REQUEST, "str",
        "默认审批偏好（通过 /permissions 管理）",
        choices=_approvals, apply=APPLY_RESTART,
        readonly_hint="权限与审批请通过 /permissions 管理。", hidden=True),
    Key("goal.token_budget", 200_000, "int", "目标默认 token 预算（输入、输出与缓存读写合计）",
        minimum=1_000, maximum=100_000_000, apply=APPLY_IMMEDIATE, common=True),
    Key("goal.max_turns", 250, "int", "目标默认最大轮次",
        minimum=1, maximum=1_000, apply=APPLY_IMMEDIATE, common=True),
    Key("goal.max_consecutive_failures", 2, "int", "目标连续运行失败上限（达到后停止）",
        minimum=1, maximum=10, apply=APPLY_IMMEDIATE),
    Key("goal.no_progress_turns", 8, "int", "连续无工具调用且未达成的暂停阈值（轮）",
        minimum=1, maximum=50, apply=APPLY_IMMEDIATE),
    Key("goal.failure_retries", 3, "int", "运行瞬时可重试故障的最大自动重试次数",
        minimum=0, maximum=10, apply=APPLY_IMMEDIATE),
    Key("goal.retry_backoff_seconds", 2.0, "float", "瞬时失败自动重试的基础退避秒数",
        minimum=0.0, maximum=60.0, apply=APPLY_IMMEDIATE),
    Key("goal.judge_retries", 1, "int", "判定器失败/不可解析后的重试次数",
        minimum=0, maximum=5, apply=APPLY_IMMEDIATE),
    Key("goal.judge_evidence_chars", 32_000, "int", "判定器滚动过程证据字数上限",
        minimum=1_000, maximum=200_000, apply=APPLY_IMMEDIATE),
    Key("goal.condition_max_chars", 500, "int", "目标完成条件最大字符数",
        minimum=50, maximum=4_000, apply=APPLY_IMMEDIATE),
    Key("goal.judge_timeout", 60.0, "float", "目标判定器单次请求超时（秒）",
        minimum=1, maximum=300, apply=APPLY_IMMEDIATE),
    Key("cli.confirm_detail", False, "bool",
        "委派批次确认弹窗展示详情档（默认概览：入口名、任务数、工具名与输入摘录）",
        apply=APPLY_IMMEDIATE, title="委派详情确认", common=True),
    Key("cli.passthrough_output_max_chars", 20_000, "int",
        "`>` 透传的输出进入下一条消息的字符上限，超出只保留末尾",
        minimum=500, apply=APPLY_IMMEDIATE, title="透传输出上限"),
    Key("aux.context_messages", 20, "int", "辅助请求携带的最近消息条数",
        minimum=1, maximum=100, apply=APPLY_IMMEDIATE),
    Key("aux.context_chars", 6_000, "int", "辅助请求携带的上下文字符上限",
        minimum=200, maximum=100_000, apply=APPLY_IMMEDIATE),
    Key("recap.enabled", True, "bool", "空闲时生成一句话进度回顾",
        apply=APPLY_IMMEDIATE),
    Key("recap.idle_seconds", 240, "int", "空闲多少秒后生成进度回顾",
        minimum=1, maximum=3_600, apply=APPLY_IMMEDIATE),
    Key("recap.timeout_seconds", 30.0, "float", "进度回顾请求超时（秒）",
        minimum=1, maximum=300, apply=APPLY_IMMEDIATE),
    Key("prediction.enabled", True, "bool", "回合结束后预测用户下一句话并显示为输入建议",
        apply=APPLY_IMMEDIATE),
    Key("prediction.timeout_seconds", 15.0, "float", "输入预测请求超时（秒）",
        minimum=1, maximum=300, apply=APPLY_IMMEDIATE),
    Key("log.max_bytes", 5_000_000, "int", "日志轮转字节数",
        minimum=1_000, apply=APPLY_RESTART, title="日志轮转大小"),
    Key("log.db_warn_bytes", 200_000_000, "int", "会话库告警字节数",
        minimum=1_000_000, apply=APPLY_RESTART, title="会话库告警大小"),
    Key("log.level", "INFO", "str", "日志级别",
        choices=_log_levels, apply=APPLY_RESTART,
        title="日志级别", common=True,
        option_descriptions=(
            ("DEBUG", "详细调试日志"),
            ("INFO", "常规运行日志"),
            ("WARNING", "仅告警与错误"),
            ("ERROR", "仅错误日志"),
        ),
        normalize=str.upper),
    Key("ui.theme", "default", "str",
        "配色主题（default=默认深色，contrast=高对比，neon=霓虹，light=浅色终端，ansi=终端原生 16 色），切换即时生效",
        choices=_themes, apply=APPLY_IMMEDIATE,
        title="配色主题", common=True,
        option_descriptions=(
            ("default", "默认深色配色"),
            ("contrast", "高对比配色（适配投影或低对比终端）"),
            ("neon", "霓虹深色配色（品红 / 青色点缀）"),
            ("light", "浅色终端专用配色"),
            ("ansi", "终端原生 16 色，无背景色块"),
        )),
    Key("ui.thinking_detail", "summary", "str",
        "思考过程显露（off=隐藏，summary=结束后摘要，full=流式完整思考）",
        choices=_thinking_detail_modes, apply=APPLY_IMMEDIATE,
        title="思考过程显露", common=True,
        option_descriptions=(
            ("off", "隐藏思考过程，仅在状态行显示思考中"),
            ("summary", "思考中状态行显示字数，结束后落一行摘要（Ctrl-O 看全文）"),
            ("full", "在对话主流流式输出完整思考过程（弱化斜体）"),
        )),
    Key("ui.tool_detail", "compact", "str",
        "工具过程显露（minimal=单行结果，compact=树状摘要，verbose=参数、diff 与返回预览）",
        choices=_tool_detail_modes, apply=APPLY_IMMEDIATE,
        title="工具过程显露", common=True,
        option_descriptions=(
            ("minimal", "仅保留合并后的单行执行结果"),
            ("compact", "树状两行展示调用意图与结果摘要"),
            ("verbose", "展开结构化参数、着色 diff 与返回正文前 N 行预览"),
        )),
    Key("ui.activity_detail", "compact", "str",
        "系统运行活动显露（off=仅降级提示，compact=压缩/记忆/引用，verbose=含钩子与每步指标）",
        choices=_activity_detail_modes, apply=APPLY_IMMEDIATE,
        title="系统活动显露", common=True,
        option_descriptions=(
            ("off", "仅保留模型降级切换告警，其余活动静默"),
            ("compact", "显示自动压缩、内置记忆更新与文末引用来源"),
            ("verbose", "额外显示钩子起止耗时与每步模型请求指标"),
        )),
    Key("ui.tool_preview_lines", 8, "int", "verbose 档工具返回正文的行内预览上限",
        minimum=1, maximum=40, apply=APPLY_IMMEDIATE, title="工具预览行数"),
    Key("ui.motion", "full", "str",
        "运行态动效（full=低帧率旋转与计时，reduced=静态图标与计时，none=纯静态）",
        choices=_motion_modes, apply=APPLY_IMMEDIATE,
        title="运行态动效", common=True,
        option_descriptions=(
            ("full", "低帧率动态旋转与按秒计时"),
            ("reduced", "静态图标与按秒计时"),
            ("none", "纯静态提示，无定时器刷新"),
        )),
    Key("ui.logo", "α", "str", "状态条标识字符", title="状态条标识", common=True),
    Key("ui.git_interval", 2.0, "float", "Git 状态刷新间隔（秒）",
        minimum=0.5, maximum=60, apply=APPLY_IMMEDIATE, title="Git 刷新间隔"),
    Key("ui.git_timeout", 1.0, "float", "单次 Git 查询超时（秒）",
        minimum=0.2, maximum=10, apply=APPLY_IMMEDIATE, title="Git 查询超时"),
    Key("ui.exit_confirm_window", 0.5, "float", "Ctrl-C 二次退出窗口（秒）",
        minimum=0.2, maximum=3, apply=APPLY_IMMEDIATE, title="双击退出窗口"),
    Key("ui.tool_detail_lines", 10, "int", "工具详情面板最大行数",
        minimum=3, maximum=40, apply=APPLY_IMMEDIATE, title="工具详情行数"),
    Key("ui.images", True, "bool",
        "在终端内显示本地图片（iTerm2/kitty 等支持图形协议时；不支持则显示一行占位）",
        apply=APPLY_IMMEDIATE, title="终端内联图片", common=True),
    Key("ui.image_max_kb", 4096, "int", "终端内显示图片的体积上限（KB），超过只显示占位行",
        minimum=64, maximum=65536, apply=APPLY_IMMEDIATE, title="图片体积上限"),
    Key("ui.external_renderers", True, "bool",
        "用已安装的外部命令（如 mermaid-cli 的 mmdc）把代码块渲染成图片；未安装则照常显示源码",
        apply=APPLY_IMMEDIATE, title="外部渲染器", common=True),
    Key("ui.render_timeout", 30, "int", "外部渲染器的超时秒数",
        minimum=5, maximum=300, apply=APPLY_IMMEDIATE, title="外部渲染超时"),
    Key("ui.completion_rows", 10, "int", "补全菜单最大可见行数",
        minimum=3, maximum=20, apply=APPLY_IMMEDIATE, title="补全菜单行数"),
    Key("ui.paste_mode", "ask", "str",
        "长文本粘贴处理（ask=每次询问，silent=静默采用默认动作）",
        choices=_paste_modes, apply=APPLY_IMMEDIATE,
        title="长文本粘贴处理", common=True,
        option_descriptions=(
            ("ask", "长文本粘贴时弹菜单选择处理方式"),
            ("silent", "长文本粘贴时不询问，直接使用默认动作"),
        )),
    Key("ui.paste_default", "fold", "str",
        "粘贴默认动作（fold=折叠粘贴，raw=原样粘贴，file=存为文件）",
        choices=_paste_actions, apply=APPLY_IMMEDIATE,
        title="粘贴默认动作", common=True,
        option_descriptions=(
            ("fold", "输入框只留标签，发送时在原位置展开全文"),
            ("raw", "把原文直接插入输入框，可以继续编辑"),
            ("file", "保存为本地临时文件，消息里只给路径，模型按需读取"),
        )),
    Key("ui.paste_trigger_lines", 10, "int", "粘贴触发行数阈值（达到即处理）",
        minimum=2, maximum=200, apply=APPLY_IMMEDIATE, title="粘贴触发行数"),
    Key("ui.paste_trigger_chars", 1000, "int", "粘贴触发字符数阈值（达到即处理）",
        minimum=100, maximum=100000, apply=APPLY_IMMEDIATE, title="粘贴触发字符数"),
    Key("ui.banner_enabled", True, "bool", "启动横幅",
        apply=APPLY_RESTART, title="启动横幅", common=True),
    Key("ui.banner_animate", False, "bool", "播放启动横幅动画",
        apply=APPLY_RESTART, title="横幅动画", common=True),
    Key("ui.banner_duration", 2.0, "float", "启动动画总时长（秒）",
        minimum=0.3, maximum=20, apply=APPLY_RESTART, title="动画时长"),
    Key("ui.banner_animation", "default", "str",
        "启动动画（/config start 选择，或填 cli/animations 与 ~/.aaa/animations 中的文件名）",
        apply=APPLY_RESTART, title="启动动画风格", common=True,
        option_descriptions=(
            ("sharingan", "写轮眼，启动！"),
            ("skyblock", "空岛"),
        )),
    Key("ui.startup_info", False, "bool", "启动时打印 MCP、记忆、技能、工具与插件数量", apply=APPLY_RESTART),
    Key("extensions.mcp_timeout", 120, "int", "MCP 连接与调用的超时秒数",
        minimum=5, maximum=3_600, apply=APPLY_IMMEDIATE, title="MCP 调用超时"),
    Key("extensions.hook_timeout", 5.0, "float", "扩展工具拦截器的超时秒数（超时即拒绝该次调用）",
        minimum=1, maximum=60, apply=APPLY_IMMEDIATE, title="扩展拦截超时"),
    Key("ui.toolbar_width", 48, "int", "状态条目录显示宽度",
        minimum=8, maximum=200, apply=APPLY_IMMEDIATE, title="状态条目录宽"),
    Key("ui.bar_min_width", 24, "int", "上下文条最小宽度",
        minimum=8, maximum=200, apply=APPLY_IMMEDIATE, title="上下文条最小宽"),
    Key("ui.bar_max_width", 80, "int", "上下文条最大宽度",
        minimum=8, maximum=400, apply=APPLY_IMMEDIATE, title="上下文条最大宽"),
    Key("ui.status_detail", False, "bool", "展开模型、用量与上下文状态",
        apply=APPLY_IMMEDIATE, title="详细状态条", common=True),
    Key("ui.context_warning_ratio", 0.9, "float", "上下文提醒占压缩阈值的比例",
        minimum=0.1, maximum=1, apply=APPLY_IMMEDIATE),
    Key("ui.token_counters", True, "bool", "状态条显示本会话累计的输入、缓存读、输出与合计",
        apply=APPLY_IMMEDIATE, title="状态条用量计数", common=True),
    Key("sessions.id_length", 8, "int", "会话 id 字符数",
        minimum=4, maximum=32, apply=APPLY_IMMEDIATE, title="会话 ID 长度"),
    Key("sessions.title_length", 60, "int", "会话标题最大字符数",
        minimum=8, maximum=200, apply=APPLY_IMMEDIATE, title="会话标题上限"),
    Key("sessions.list_limit", 20, "int", "`/session` 列表条数",
        minimum=1, maximum=500, apply=APPLY_IMMEDIATE, title="会话列表条数", common=True),
    Key("sessions.search_limit", 200, "int", "会话查找扫描条数",
        minimum=1, maximum=5_000, apply=APPLY_IMMEDIATE, title="会话扫描上限"),
    Key("modes.order", "", "str",
        "Shift+Tab 模式顺序（逗号/分号分隔 id；未列出按 order 兜底）", apply=APPLY_IMMEDIATE),
)

BY_PATH: Dict[str, Key] = {key.path: key for key in KEYS}

_TRUE = {"true", "1", "yes", "on", "y"}
_FALSE = {"false", "0", "no", "off", "n"}
_SKILL_DIR_SEP = re.compile(r"[,;\n]" if os.name == "nt" else r"[,;:\n]")


def parse_skill_dirs(raw: str) -> Tuple[Path, ...]:
    """解析逗号/分号（POSIX 另支持冒号）分隔的技能目录列表，展开 `~` 并按序去重。"""
    seen: set = set()
    result: List[Path] = []
    for part in _SKILL_DIR_SEP.split(str(raw or "")):
        cleaned = part.strip()
        if not cleaned:
            continue
        expanded = Path(cleaned).expanduser()
        key = os.path.normcase(os.path.normpath(str(expanded)))
        if key in seen:
            continue
        seen.add(key)
        result.append(expanded)
    return tuple(result)


def coerce(key: Key, raw: Any) -> Any:
    """把输入转成配置项的类型；不合法时抛 ValueError。"""
    if key.kind == "bool":
        if isinstance(raw, bool):
            return raw
        text = str(raw).strip().lower()
        if text in _TRUE:
            return True
        if text in _FALSE:
            return False
        raise ValueError(f"{key.path} 需要布尔值（true/false）")
    if key.kind in ("int", "float"):
        try:
            value = int(str(raw).strip()) if key.kind == "int" else float(str(raw).strip())
        except ValueError:
            raise ValueError(f"{key.path} 需要{'整数' if key.kind == 'int' else '数字'}")
        if key.minimum is not None and value < key.minimum:
            raise ValueError(f"{key.path} 不能小于 {_fmt(key.minimum)}")
        if key.maximum is not None and value > key.maximum:
            raise ValueError(f"{key.path} 不能大于 {_fmt(key.maximum)}")
        return value
    value = raw if isinstance(raw, str) else str(raw)
    value = value.strip()
    if key.normalize is not None:
        value = key.normalize(value)
    if key.path == "skills.user_dirs" and not parse_skill_dirs(value):
        raise ValueError("skills.user_dirs 至少包含一个目录；如需停用用户级技能请关闭 skills.user_enabled")
    if key.choices is not None:
        allowed = key.choices()
        if value not in allowed:
            raise ValueError(f"{key.path} 只能是：{'、'.join(allowed)}")
    return value


def _fmt(value: Any) -> str:
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


class ConfigConflictError(RuntimeError):
    """磁盘配置已更新，旧快照不可覆盖。"""


def configuration_lock(path: Path):
    return short_lock(path.parent / ".config-edit.lock")


class Settings:
    """一份生效中的设置；不可变语义由调用方维护，写入都经 `set` + `save`。"""

    def __init__(
        self,
        values: Optional[Dict[str, Any]] = None,
        *,
        governance: Optional[ModelGovernance] = None,
    ) -> None:
        self._values: Dict[str, Any] = {key.path: key.default for key in KEYS}
        self._governance: ModelGovernance = governance if governance is not None else default_governance()
        self.warnings: List[str] = []
        self._file_versions: Dict[Path, Optional[bytes]] = {}
        for path, value in (values or {}).items():
            key = BY_PATH.get(path)
            if key is None:
                self.warnings.append(f"未知配置项已忽略：{path}")
                continue
            try:
                self._values[path] = coerce(key, value)
            except ValueError as exc:
                self.warnings.append(f"{exc}，已用默认值 {_fmt(key.default)}")

    def governance(self) -> ModelGovernance:
        """第 2 + 3 层模型治理配置（不进入 /config 键表）。"""
        return self._governance

    def set_governance(self, gov: ModelGovernance) -> None:
        self._governance = gov

    def with_governance(self, gov: ModelGovernance) -> "Settings":
        """返回携带新治理配置的副本，供保存前预检试构使用，不改原对象。"""
        clone = Settings(dict(self._values), governance=gov)
        clone.warnings = list(self.warnings)
        clone._file_versions = self._file_versions
        return clone

    def remember_file(self, path: Path, contents: Optional[bytes]) -> None:
        self._file_versions[path] = contents

    def check_files(self) -> None:
        for path, expected in self._file_versions.items():
            try:
                actual = path.read_bytes()
            except FileNotFoundError:
                actual = None
            if actual != expected:
                raise ConfigConflictError(f"{path.name} 已在其他终端更新。请重启 aaa 重新载入后再修改。")

    def get(self, path: str) -> Any:
        return self._values[path]

    def set(self, path: str, raw: Any) -> Key:
        """校验并写入；不落盘（由 `save` 负责）。"""
        key = BY_PATH.get(path)
        if key is None:
            raise ValueError(f"未知配置键：{path}")
        self._values[path] = coerce(key, raw)
        return key

    def groups(self) -> List[str]:
        seen: List[str] = []
        for key in KEYS:
            if key.group not in seen:
                seen.append(key.group)
        return seen

    def keys_of(self, group: str) -> List[Key]:
        return [
            key for key in KEYS
            if key.group == group and not key.hidden and not key.readonly_hint
        ]

    def describe(self, path: str) -> str:
        key = BY_PATH[path]
        text = key.label
        if key.kind in ("int", "float") and (key.minimum is not None or key.maximum is not None):
            low = _fmt(key.minimum) if key.minimum is not None else "-"
            high = _fmt(key.maximum) if key.maximum is not None else "-"
            text += f"（{low} ~ {high}）"
        if key.choices is not None:
            text += f"（{'、'.join(key.choices())}）"
        return text

    def to_dict(self) -> Dict[str, Dict[str, Any]]:
        nested: Dict[str, Dict[str, Any]] = {}
        for key in KEYS:
            nested.setdefault(key.group, {})[key.short] = self._values[key.path]
        return nested

    def to_toml(self) -> str:
        lines = ["# aaa 配置：由程序维护，修改请用 /config。"]
        for group, table in self.to_dict().items():
            lines.append("")
            lines.append(f"[{group}]")
            for name, value in table.items():
                lines.append(f"{name} = {_toml_value(value)}")
        if not self._governance.is_default():
            tables_out, roles_out = serialize_governance(self._governance)
            for name, rows in tables_out.items():
                for row in rows:
                    lines.append("")
                    lines.append(f"[[model_tables.{name}]]")
                    for field, field_val in row.items():
                        lines.append(f"{field} = {_toml_value(field_val)}")
            lines.append("")
            lines.append("[model_types]")
            for role_id, value in roles_out.items():
                lines.append(f"{role_id} = {_toml_value(value)}")
        return "\n".join(lines) + "\n"


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, dict):
        inner = ", ".join(f"{k} = {_toml_value(v)}" for k, v in value.items())
        return "{ " + inner + " }"
    return json.dumps(value, ensure_ascii=False)


def _legacy_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() not in ("false", "0", "no", "off", "")
    return bool(value)


def _migrate_memory(flat: Dict[str, Any]) -> Dict[str, Any]:
    """旧键 memory.enabled / memory.engine 迁移为 memory.source，不告警。"""
    if "memory.enabled" not in flat and "memory.engine" not in flat:
        return flat
    enabled = flat.pop("memory.enabled", None)
    engine = flat.pop("memory.engine", None)
    if "memory.source" in flat:
        return flat
    if enabled is not None and not _legacy_bool(enabled):
        flat["memory.source"] = "off"
        return flat
    if isinstance(engine, str) and engine.strip():
        value = engine.strip()
        if value.startswith("external:"):
            flat["memory.source"] = value
        elif value in ("agno-native", "native", "builtin", "agno"):
            flat["memory.source"] = "builtin"
        else:
            flat["memory.source"] = f"external:{value}"
        return flat
    flat["memory.source"] = "builtin"
    return flat


def load_settings() -> Settings:
    """读取当前 Agent 的 config.toml；文件缺失、不可解析或含非法值时回落默认并记警告。"""
    return load_settings_from(CONFIG_FILE)


def load_settings_from(file: Path) -> Settings:
    """读取指定 config.toml（用于旧 miniviking 配置迁移等跨 Agent 场景）。"""
    settings = Settings()
    try:
        contents = file.read_bytes()
    except FileNotFoundError:
        settings.remember_file(file, None)
        return settings
    except OSError as exc:
        settings.warnings.append(f"config.toml 无法读取（{exc}），已全部使用默认值")
        return settings
    settings.remember_file(file, contents)
    try:
        data = tomllib.loads(contents.decode("utf-8"))
    except Exception as exc:
        settings.warnings.append(f"config.toml 无法解析（{exc}），已全部使用默认值")
        return settings
    raw_tables = data.pop("model_tables", None)
    raw_types = data.pop("model_types", None)
    raw_roles = data.pop("model_roles", None)
    if raw_types is None:
        raw_types = raw_roles
    governance, gov_warnings = parse_governance(raw_tables, raw_types)

    flat: Dict[str, Any] = {}
    for group, table in data.items():
        if not isinstance(table, dict):
            settings.warnings.append(f"未知配置项已忽略：{group}")
            continue
        for name, value in table.items():
            flat[f"{group}.{name}"] = value
    flat = _migrate_memory(flat)
    merged = Settings(flat, governance=governance)
    merged.warnings = settings.warnings + gov_warnings + merged.warnings
    merged.remember_file(file, contents)
    return merged


def save(settings: Settings) -> None:
    """全量写回 config.toml（原子替换）。"""
    text = settings.to_toml()
    with configuration_lock(CONFIG_FILE):
        settings.check_files()
        atomic_write(CONFIG_FILE, text)
        settings.remember_file(CONFIG_FILE, CONFIG_FILE.read_bytes())
