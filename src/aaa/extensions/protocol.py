"""扩展可见的协议接口：上下文句柄、事件目录与版本。

扩展只看到这一层；aaa 负责把它翻译到装配点（Agno 公开接口 + aaa 自有层）。
工具注册必须声明能力名与确认规则，经 `boundary` 进入权限模型；名字加
`ext_` 前缀进入外部信任面（带确认标记的调用一律询问，没有策略会让它自动放行）。
"""

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Literal, Optional, Tuple, Union

CURRENT_PROTOCOL_VERSION = 1
COMMAND_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]*")

# v1 冻结的事件目录；自定义事件走 `ext/<扩展名>/<事件>` 命名空间。
EVENTS = (
    "run.started",
    "run.completed",
    "run.failed",
    "tool.called",
    "tool.returned",
    "tool.confirmed",
    "message.user",
    "message.assistant",
    "compaction.done",
)

# "always" 任何模式下每次询问；"mode" 只在 workspace-write 询问。两者都可选「本会话总是允许」。
ConfirmRule = Literal["always", "mode"]


@dataclass(frozen=True)
class Event:
    """发给 handler 的事件；`name` 为目录内事件名或 `ext/<名>/<事件>`。"""

    name: str
    payload: Dict = field(default_factory=dict)


@dataclass(frozen=True)
class ToolSpec:
    """一次工具注册的声明；按统一工具面装配，由双轴策略在调用期判定。"""

    owner: str
    fn: Callable
    name: str                      # ext_<owner>_<name>
    confirm: ConfirmRule
    read_only: bool


@dataclass(frozen=True)
class RenderInfo:
    """提示词块渲染时的上下文快照。"""

    mode: str
    extension: str
    work_mode: str = "default"


WORK_MODE_ACTIONS = (
    "continue", "pause", "complete", "needs_user", "blocked",
    "request_approval", "request_stage",
)


@dataclass(frozen=True)
class WorkModeContext:
    """宿主交给工作模式运行协议的只读上下文快照；不含 Agent/工具装配入口。"""

    mode_id: str
    session_id: str = ""
    user_text: str = ""
    transcript: str = ""
    state: Dict = field(default_factory=dict)
    tool_log: Tuple[Dict, ...] = ()
    assistant_text: str = ""
    blockers: Tuple[str, ...] = ()
    max_turns: Optional[int] = None


@dataclass(frozen=True)
class WorkModeDecision:
    """仅 on_user_message 返回 continue 可更新待决阻塞，blockers 列出仍未解除项。

    宿主保留契约、配置指纹、轮次和阻塞控制字段；state_patch 不能改写。
    """

    action: str
    reason: str = ""
    prompt: str = ""
    blockers: Tuple[str, ...] = ()
    state_patch: Dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.action not in WORK_MODE_ACTIONS:
            raise ValueError(f"未知工作模式动作：{self.action}")


@dataclass(frozen=True)
class WorkModeRuntime:
    """编程式工作模式可选生命周期回调；宿主在固定阶段调用，模式不能自行起循环。"""

    on_entry: Optional[Callable[[WorkModeContext], Optional[WorkModeDecision]]] = None
    before_turn: Optional[Callable[[WorkModeContext], Optional[WorkModeDecision]]] = None
    after_turn: Optional[Callable[[WorkModeContext], Optional[WorkModeDecision]]] = None
    on_user_message: Optional[Callable[[WorkModeContext], Optional[WorkModeDecision]]] = None
    on_pause: Optional[Callable[[WorkModeContext], Optional[WorkModeDecision]]] = None
    on_resume: Optional[Callable[[WorkModeContext], Optional[WorkModeDecision]]] = None
    on_switch: Optional[Callable[[WorkModeContext], Optional[WorkModeDecision]]] = None
    on_finish: Optional[Callable[[WorkModeContext], Optional[WorkModeDecision]]] = None
    render_status: Optional[Callable[[WorkModeContext], List[str]]] = None
    judge_prompt: str = ""
    continuation_prompt: str = ""
    max_turns: Optional[int] = None
    require_contract: bool = False
    contract_fields: str = ""
    completion_marker: str = ""
    no_progress_turns: int = 0

    def __post_init__(self) -> None:
        if self.max_turns is not None and (type(self.max_turns) is not int or self.max_turns <= 0):
            raise ValueError("max_turns 必须为正整数")


@dataclass(frozen=True)
class WorkModeSpec:
    """工作模式声明：内置、声明式文件与编程式扩展汇聚成同一份注册表条目。

    `instructions` 为提示词正文；callable 形式在渲染时收到 `RenderInfo`。
    `runtime` 为可选的生命周期协议；声明式运行配置由宿主转换为同一协议。
    `source` 取 builtin / user / project / extension；`path` 仅文件来源有值。
    """

    id: str
    name: str
    description: str
    badge: str
    order: int
    instructions: Union[str, Callable[[RenderInfo], str]]
    source: str
    path: Optional[Path] = None
    enabled: bool = True
    runtime: Optional[WorkModeRuntime] = None


@dataclass(frozen=True)
class PromptBlockSpec:
    """一次提示词块注册的声明；渲染发生在每次装配系统消息时。"""

    owner: str
    name: str
    placement: str                  # v1 仅 "system_tail"
    render: Callable[[RenderInfo], str]


@dataclass(frozen=True)
class PanelSpec:
    """状态栏面板：`render` 收到状态快照 dict，返回行文本列表。"""

    owner: str
    name: str
    title: str
    render: Callable[[Dict], List[str]]


@dataclass(frozen=True)
class ToolCall:
    """一次即将执行的工具调用：工具名与参数。"""

    name: str
    args: Dict = field(default_factory=dict)
    work_mode: str = "default"


@dataclass(frozen=True)
class ToolDecision:
    """拦截器的裁决：`allow()` 放行，`deny(reason)` 拒绝（理由对模型与用户可见）。"""

    allow: bool
    reason: str = ""

    @classmethod
    def allow(cls) -> "ToolDecision":
        return cls(True)

    @classmethod
    def deny(cls, reason: str) -> "ToolDecision":
        return cls(False, reason)


@dataclass(frozen=True)
class CommandSpec:
    """编程式扩展注册的斜杠命令：与 `commands/*.md` 模板同名字空间。"""

    owner: str
    name: str
    template: str


class SettingsView:
    """只读设置视图：只能读键表内的配置项，未知键返回默认值，没有写入口。"""

    def __init__(self, settings) -> None:
        self._settings = settings

    def get(self, path: str, default=None):
        try:
            return self._settings.get(path)
        except (AttributeError, KeyError, TypeError):
            return default


class ExtensionContext:
    """扩展激活时拿到的唯一句柄；能力收窄，不暴露 Agent 实例。"""

    def __init__(self, registry, bus, name: str, protocol_version: int = CURRENT_PROTOCOL_VERSION,
                 settings=None, home: Optional[str] = None):
        self._registry = registry
        self._bus = bus
        self.name = name
        self.protocol_version = protocol_version
        # 扩展自己的目录；settings 只读；日志带扩展名前缀并入 aaa 日志。
        self.home = home
        self.settings = SettingsView(settings)
        self.log = logging.getLogger(f"aaa.ext.{name}")

    def register_tool(
        self, fn: Callable, *, name: str,
        confirm: ConfirmRule = "always", read_only: bool = False,
    ) -> None:
        """注册一个工具。

        - `read_only`：为真表示工具显式声明只读，受限模式下可按只读放行；
          未声明只读的工具在受限模式下按交互偏好轴走审批（彻底静默直接拒绝）。
        - `confirm`：`always` 在任何模式下必问；`mode` 按权限轴与交互偏好轴判定。
        """
        spec = ToolSpec(
            owner=self.name, fn=fn, name=f"ext_{self.name}_{name}",
            confirm=confirm, read_only=bool(read_only),
        )
        self._registry.register_tool(spec)

    def subscribe(self, event: str, handler: Callable[[Event], None]) -> None:
        """订阅事件；目录内事件或 `ext/<扩展名>/<事件>` 自定义事件。"""
        self._bus.subscribe(event, handler, owner=self.name)

    def register_prompt_block(self, *, name: str, placement: Literal["system_tail"] = "system_tail",
                              render: Callable[[RenderInfo], str]) -> None:
        """注册提示词块：每次装配系统消息时渲染，追加在系统消息尾部。

        超过宿主字符上限的块会被截断；`placement` v1 仅 `system_tail`。
        """
        self._registry.register_block(PromptBlockSpec(
            owner=self.name, name=name, placement=placement, render=render,
        ))

    def register_panel(self, *, name: str, title: str,
                       render: Callable[[Dict], List[str]]) -> None:
        """注册状态栏面板；完整名为 `<扩展名>/<名>`，同一扩展内不可重名。"""
        self._registry.register_panel(PanelSpec(
            owner=self.name, name=name, title=title, render=render,
        ))

    def intercept_tool(self, handler: Callable[[ToolCall], object]) -> None:
        """注册工具调用前的拦截器：在每次工具执行前收到 `ToolCall`。

        返回 `None`/`True`/`ToolDecision.allow()` 放行，`False`/`ToolDecision.deny(理由)`
        拒绝——拒绝以说明作为工具结果返回给模型。只能收紧：拦截器不能放行需要
        确认的调用，也不能改参。异常或超时视为拒绝并可见；同一扩展累计 3 次失败后
        本会话内挂起。
        """
        self._registry.register_interceptor(self.name, handler)

    def register_command(self, name: str, template: str) -> None:
        """注册斜杠命令：与 `commands/*.md` 模板同名字空间、同 `$ARGUMENTS` 语义。

        与文件模板同名时文件模板优先；名称须为 `[a-z0-9][a-z0-9_-]*`，模板不能为空。
        """
        if not COMMAND_NAME_RE.fullmatch(name or ""):
            raise ValueError(f"命令名不合法：{name!r}（须为 [a-z0-9][a-z0-9_-]*）")
        if not template or not template.strip():
            raise ValueError(f"命令 {name} 的模板不能为空")
        self._registry.register_command(CommandSpec(owner=self.name, name=name, template=template))

    def register_work_mode(
        self,
        id: str,
        *,
        instructions: Union[str, Callable[[RenderInfo], str]],
        name: str = "",
        description: str = "",
        badge: str = "",
        order: int = 100,
        runtime: Optional[WorkModeRuntime] = None,
    ) -> None:
        """注册工作模式：与声明式文件汇聚到同一份注册表；同 id 时文件声明优先。

        名称须为 `[a-z0-9][a-z0-9_-]*` 且不是内置保留名（default、plan、goal）；
        `instructions` 为非空字符串或接收 `RenderInfo` 的渲染函数；`badge`
        缺省取 `id.upper()`。工作模式只影响系统提示词，不改权限与工具面。
        """
        if not COMMAND_NAME_RE.fullmatch(id or ""):
            raise ValueError(f"工作模式名不合法：{id!r}（须为 [a-z0-9][a-z0-9_-]*）")
        if id in ("default", "plan", "goal"):
            raise ValueError(f"工作模式名是内置保留名：{id}")
        if isinstance(instructions, str):
            if not instructions.strip():
                raise ValueError(f"工作模式 {id} 的 instructions 不能为空")
        elif not callable(instructions):
            raise ValueError(f"工作模式 {id} 的 instructions 须为字符串或渲染函数")
        if runtime is not None and not isinstance(runtime, WorkModeRuntime):
            raise ValueError(f"工作模式 {id} 的 runtime 须为 WorkModeRuntime")
        self._registry.register_mode(self.name, WorkModeSpec(
            id=id, name=name.strip() or id, description=description.strip(),
            badge=badge.strip() or id.upper(), order=int(order),
            instructions=instructions, source="extension", runtime=runtime,
        ))
