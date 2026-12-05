# 协作模式与显式技能调用实施规格

状态：**已实施并通过验收（2026-12-06，独立 QA 复验 Pass）；留存用于审核与校对。**

设计总纲：`docs/collaboration-mode-design.md`。

## Problem Statement

权限约束轴（`SandboxPolicy`）与交互偏好轴（`ApprovalPolicy`）已落地，但用户在「先规划后动手」「按任务切换工作姿态」「显式触发工程方法论技能」三个高频场景仍存在缺口：

1. **缺少独立于安全边界的协作维度**：当前会话只有单一默认对话态，想进入「先调研、讨论方案、确认后再动手」的规划工作流时，只能靠每轮手写约束提示或临时切换只读权限，容易把协作姿态与物理权限混为一谈。
2. **自定义工作姿态无标准承载**：一次性命令模板（`commands/*.md`）只作用于单条消息，无法表达持续多轮的协作角色（例如只答疑不改代码的 `/ask`、专注审阅的 `/review`）；第三方扩展也缺少向会话注入持续协作模式与感知当前协作态的标准接口。
3. **缺少通用工程方法论技能与确定性调用入口**：内置技能目前仅有 4 个创建向导，缺少需求澄清、代码审查、故障诊断三类通用工程技能；同时技能仅靠系统提示词索引被动披露，当用户希望在某一轮确定启用某个技能时，缺少与 `@文件` 对称、不抢占 `/` 命令空间的显式调用语法。

## Solution

在现有双轴与统一工具面之上补齐第三正交维度——**协作模式（`CollaborationMode`）**，并同步补齐通用内置工程技能与 **`$<name>` 显式技能调用**：

- **严格正交的协作模式层**：内置 `default` 与 `plan`，通过声明式 Markdown（`~/.aaa/modes/<id>.md`、`.aaa/modes/<id>.md`）与编程式接口（`ExtensionContext.register_collaboration_mode`）开放第三方扩展；进入/切换协作模式不改动 `SandboxPolicy`、`ApprovalPolicy` 与工具面，只通过系统提示词块 `<collaboration_mode>` 引导行为。
- **极简直达交互与 `Shift+Tab` 循环**：不增设统一管理命令，各非 `default` 模式直接注册为顶层 `/<id>`（支持无参 toggle、带正文切入直发与跨模式直切），`/default` 回默认；`Shift+Tab` 改绑为按 `order` 字段循环全部已注册协作模式（沙箱权限档保持走 `/mode`）；纯内存运行态，交互启动恒为 `default`。
- **对话式 `plan` 闭环**：无回合结算守卫、不新增问卷工具、不自动往用户仓库写计划文件；回合末一次性解析 `<proposed_plan>` 块，渲染独立计划卡片并弹出四选一审查面板（默认高亮「执行当前会话」），支持保留上下文执行、新会话自包含执行、继续规划与退出不执行。
- **内置工程技能与 `$<name>` 展开**：新增 `grill-me`、`code-review`、`diagnosing-bugs` 三个内置技能（`plan` 提示词软引导 `grill-me`），同步更新 `create-extension` 与 `create_plugin(kind="mode")`；通过与 `@文件` 共用的发送前展开管线实现 `$<name>` 显式正文注入（交互与非交互通用，保留 `/skills` 仅作技能清单管理）。

## User Stories

### 协作模式与三轴正交

1. 作为终端开发者，我希望在交互会话中输入 `/plan` 或按 `Shift+Tab` 即可进入规划态，且不改动我当前的沙箱权限档（`/mode`）与审批偏好档（`/approval`），以便需要跑带缓存的测试或只读诊断时不受隐式权限联动干扰。
2. 作为终端开发者，我希望进入或退出任何协作模式时工具列表完全不变，以便模型工具目录保持稳定、不破坏前缀缓存，且安全底线始终由双轴清晰负责。
3. 作为终端开发者，我希望在任何非 `default` 协作模式下，状态栏清晰展示当前模式角标（如 `PLAN` 或自定义 `badge`），回到 `default` 时角标自动隐藏不占空间，以便一眼分辨当前所处工作姿态。
4. 作为终端开发者，我希望运行、审批或停止期间按 `Shift+Tab` 或输入协作模式切换命令被明确拒绝并提示空闲后重试，以便运行中的回合上下文不被中途撕裂。
5. 作为非交互脚本用户或后台委派调用方，我希望非交互模式与委派子代理始终固定在 `default` 模式且不增设额外启动参数或持久默认配置，以便自动化路径零心智负担。
6. 作为会话使用者，我希望 `/new`、`/session <id>` 切换会话、重启与 `-c`/`-r` 续聊都干净地回到 `default` 模式，而 `/fork` 保留当前运行中的协作模式，以便新任务不被旧模式污染、同任务分叉可连续探索。

### 双层自定义协作模式生态

7. 作为普通用户，我希望在 `~/.aaa/modes/ask.md` 放一个带可选 frontmatter 的纯文本 Markdown 文件，重启后就能直接用 `/ask` 切入持续答疑模式或输入 `/ask 这段为什么死锁` 切入并直发，无需写 Python 代码或经过信任弹窗。
8. 作为仓库维护者，我希望项目级 `.aaa/modes/` 复用既有启动 `/trust` 一次合并仓库信任（信任仓库后即开箱生效，不逐个模式弹窗；未信任仓库则不加载项目模式，既不覆盖用户同名模式也不进入 `Shift+Tab` 循环）；已信任仓库中同 `id` 覆盖用户级并标注 `[项目]` 来源，且始终禁止覆盖内置系统命令或内置 `default`/`plan` 模式。
9. 作为希望定制快捷键顺序的用户，我希望在模式 frontmatter 或扩展注册中通过 `order` 字段调整 `Shift+Tab` 的循环次序（默认 `default` 第 1、`plan` 第 2，其余排在其后），以便把高频自定义模式排到顺手位置。
10. 作为使用助手生成配置的用户，我希望直接让助手调用 `create_plugin(kind="mode", ...)` 起草自定义协作模式文件，并在每次落盘前由我人工确认。
11. 作为 Python 扩展作者，我希望通过 `ExtensionContext.register_collaboration_mode(...)` 注册动态协作模式，并在 `Event`、`ToolCall` 与 `RenderInfo` 中读取当前 `collaboration_mode`，以便既有事件监听、工具拦截器与状态栏面板能按模式联动。

### 内置 `plan` 模式闭环

12. 作为处于 `plan` 模式的开发者，我希望和模型自由进行多轮普通文本问答、调研代码与讨论取舍，模型可以自然用文本结束回合而不会被强行打回重试。
13. 作为处于 `plan` 模式的开发者，我希望在需求模糊时模型能自主按 `grill-me` 的决策树逐轮追问澄清，收敛后再以 `<proposed_plan>…</proposed_plan>` 输出完整计划，且绝不擅自往我的代码仓库里建计划文件。
14. 作为收到完整 `<proposed_plan>` 的开发者，我希望终端将计划渲染为清晰的独立卡片，并弹出默认高亮第 1 项的四选一审查面板（优先于待发的 `Alt+Enter` 排队消息，避免排队消息冲掉确认）：回车即可退出 `plan` 在当前会话直接执行（不重复贴计划浪费 token），或选第 2 项开新会话仅带计划正文干净执行，或选第 3 项（/按 `Esc`/直接键入新消息）继续修改计划，或选第 4 项退出 `plan` 但不执行；面板关闭后该次待确认计划立即失效。
15. 作为处于 `plan` 模式的开发者，如果模型输出了未闭合标签（含前面已出现完整块、后面又开始未闭合草稿的情况）、空块、或在工具参数里提到了同名标签，我希望程序平稳忽略（未闭合给一行轻微提示）而不误弹审查面板；同一回复含多个完整块且尾部无未闭合草稿时只采用最后一个。

### 内置工程技能与 `$<name>` 显式调用

16. 作为开发者，我希望开箱即用 `grill-me`（需求与方案决策树澄清）、`code-review`（结构化代码审查）、`diagnosing-bugs`（复现→根因→验证排障闭环）三个内置工程技能，并可在用户级 `~/.agents/skills/` 用同名技能按需覆盖。
17. 作为终端用户，我希望在交互消息或非交互 `-p` 消息中写 `$grill-me` 或同时写 `$grill-me $code-review`，发送前自动把命中技能的 `SKILL.md` 正文附在当轮消息尾部（仅扫描我的原始输入，绝不误触发 `@文件` 附件正文里的 `$xxx`），确保模型本轮即按技能执行且省去一次读取往返，不修改系统提示词也不在后续轮次重复注入。
18. 作为终端用户，我希望在消息里写 `$HOME`、`$PATH` 或 `$100` 等非技能名称时完全按原文保留、不报错不告警，输入 `$` 时弹出已发现技能补全菜单，且既有 `/skills` 命令保持查看技能清单语义不变。

## Implementation Decisions

### 1. 路径、数据模型与发现（`config/paths.py`、`plugins.py`、`extensions/`）

- **`config/paths.py`**：新增 `MODES_DIR = HOME_DIR / "modes"`；`plugins.project_dirs()` 新增 `"modes": root / ".aaa" / "modes"`。
- **`CollaborationModeSpec`（不可变数据类）**：
  ```python
  @dataclass(frozen=True)
  class CollaborationModeSpec:
      id: str                                # [a-z0-9][a-z0-9_-]*
      name: str                              # 展示名，缺省为 id
      description: str                       # 单行说明
      badge: str                             # 状态栏角标，default 为 ""
      order: int                             # default=0, plan=10, 自定义默认=100
      instructions: str | Callable[[RenderInfo], str]
      source: str                            # builtin / user / project / extension
      path: Optional[Path] = None            # 文件来源路径（用于 /plugin 展示与停用）
      enabled: bool = True
  ```
- **内置注册项**：
  - `default`：`order=0`，`badge=""`，`instructions=""`，`source="builtin"`。
  - `plan`：`order=10`，`badge="PLAN"`，`instructions` 读自 `src/aaa/runtime/prompts/plan-mode.md`，`source="builtin"`。
- **声明式文件发现与仓库信任（`plugins.py`、`trust.py`）**：
  - `trust.KINDS` 新增 `"modes"`（`KIND_LABELS["modes"] = "协作模式"`），计算 `.aaa/modes/*.md` 文件内容指纹；启动时与现有项目级类别合并为一次仓库信任询问（`--trust-repo` 或已「始终信任」自动放行）。未获信任时整个项目 `.aaa/modes/` 不加载（既不覆盖用户同名模式，也不进入 `Shift+Tab` 循环）。
  - 扫描 `MODES_DIR` 与（已信任仓库的）`project_dirs()["modes"]` 下 `*.md`（忽略隐藏文件与带 `.disabled` 伴生标记的条目）。
  - 解析可选 YAML frontmatter（仅认 `name`、`description`、`badge`、`order`；非法 `order` 回落 `100` 并记告警；正文去除首尾空白后为空则拒绝加载并记告警）。
  - 冲突检查：若 `id` 命中内置系统命令集合或内置保留名（`default`、`plan`），拒绝加载并记入发现告警；已信任仓库同 `id` 按 `project > user > extension` 优先（补全与 `/plugin` 标注 `[项目]`），被覆盖项不报错（同层重名记告警先到先得）。
  - 排序函数：按 `(spec.order, spec.id)` 升序生成稳定列表，供 `Shift+Tab`、补全与 `/plugin` 共用。
- **编程式扩展协议（`extensions/protocol.py`、`extensions/loader.py`）**：
  - `ExtensionContext` 新增：
    ```python
    def register_collaboration_mode(
        self,
        id: str,
        *,
        instructions: str | Callable[[RenderInfo], str],
        name: str = "",
        description: str = "",
        badge: str = "",
        order: int = 100,
    ) -> None: ...
    ```
  - 名称校验复用 `COMMAND_NAME_RE`，`id` 为 `default`/`plan` 或 `instructions` 为空串抛 `ValueError`（被加载器隔离为该扩展加载失败）。
  - `RenderInfo` 增加 `collaboration_mode: str = "default"`；`ToolCall` 增加 `collaboration_mode: str = "default"`；`Event.payload` 在运行事件中透传 `"collaboration_mode": current_mode`。保持既有字段默认值向后兼容。
- **`create_plugin`（`plugins.py`）**：
  - `kind` 支持 `"command" | "extension" | "mode"`；`kind="mode"` 校验 `name` 合法且非保留内置名/命令名后，原子写入 `~/.aaa/modes/<name>.md`，继续留在 `ALWAYS_ASK_TOOLS` 每次必问。

### 2. 运行时提示词与内置技能（`runtime/`、`builtin_skills/`）

- **提示词装配（`runtime/prompt.py`、`runtime/agent.py`）**：
  - `instructions_for(...)`、`system_instructions(...)`、`build_agent(...)` 新增可选参数 `collaboration_mode: str = "default"` 与 `collaboration_prompt: str = ""`。
  - 当 `collaboration_mode != "default"` 且 `collaboration_prompt.strip()` 非空时，紧接 `<permission_mode>` / `<approval_policy>` / `<sandbox_status>` 块之后插入：
    ```xml
    <collaboration_mode name="{collaboration_mode}">
    {collaboration_prompt}
    </collaboration_mode>
    ```
  - `default` 模式下零额外文本；`insight/collect.py` 自动将其归入基础提示词段。
- **内置 `plan` 提示词（`runtime/prompts/plan-mode.md`）**：
  - 明确规划期只做非变更探索与方案设计（读文件、检索、只读命令分析，不改代码、不提交变更）；
  - 说明普通文本可直接结束回合用于讨论、分析与提问；
  - 软引导：面对需求模糊、边界不清或关键架构分叉时，可按内置 `grill-me` 技能的设计树方式逐轮追问澄清，收敛后再给方案；
  - 规定最终方案用 `<proposed_plan>` 与 `</proposed_plan>` 包裹完整、自包含的 Markdown 计划（含目标、关键变更与验证依据），不在工具参数中输出该标签，也不要求模型自己写计划文件到仓库。
- **三个新内置技能（`src/aaa/builtin_skills/`）**：
  - `grill-me/SKILL.md`：设计树式多轮追问澄清，按前沿分轮发问、每题附推荐答案，查事实自行调 `read_file`/`grep`/`find`/`run_shell_command`，纯对话运作不依赖专用问卷工具；
  - `code-review/SKILL.md`：规范与需求双轴代码审阅流程，结合只读检查与可选 `delegate_task` 并行复核，输出带文件路径与行号证据的分级问题清单，不擅自改代码；
  - `diagnosing-bugs/SKILL.md`：先复现与采集证据 → 提出可证伪假设 → 最小化定位根因 → 修复并跑最小充分回归验证，禁止未经验证的盲改；
  - 更新 `create-extension/SKILL.md` 及 `references/`，补充自定义协作模式（`collaboration-modes.md`）指引。

### 3. CLI 状态、命令分派、`Shift+Tab` 与状态栏（`cli/`）

- **状态管理（`cli/state.py`）**：
  - `AppState` 维护 `collaboration_modes: tuple[CollaborationModeSpec, ...]`（已按 `(order, id)` 排序）与 `collaboration_mode: str = "default"`（非交互恒为 `"default"`），以及 `active_plan_proposal: Optional[PlanProposal] = None`。
  - 新增 `set_collaboration_mode(mode_id: str) -> None`：校验 `mode_id` 存在且启用于注册表 → 幂等跳过同值 → 重建主 Agent（传入新 `collaboration_mode` 与渲染后的 `collaboration_prompt`，**不改变 `session_id`、`mode`、`approval`**）→ 失败时回滚状态并抛错给调用方可见。
  - 新增 `cycle_collaboration_mode() -> str`：沿已启用的 `collaboration_modes` 列表循环至下一项并调用 `set_collaboration_mode`。
  - `select_session(...)`（涵盖 `/new` 与 `/session <id>` 切换会话）均重置 `collaboration_mode = "default"` 并重建；`-c`/`-r` 启动默认 `"default"`；`/fork` 不重置 `collaboration_mode`。
- **命令分派（`cli/commands/dispatch.py`、`cli/app.py`）**：
  - 新增内置命令 `/default`（切回 `default`）；
  - 顶层分派顺序严格为：内置系统命令（含 `/mode`、`/approval`、`/default`、`/skills` 等） > 协作模式 `/<id>` > 自定义命令模板（`commands/*.md` / `register_command`）；
  - 命中 `/<id>` 且无后续正文：若当前已在 `<id>` 则调用 `set_collaboration_mode("default")`，否则切入 `<id>`；
  - 命中 `/<id> <正文>`：先切入 `<id>`（若已在 `<id>` 则不重建），随后将 `<正文>` 交由普通用户消息通道发送（保留 `@` 与 `$` 展开）；
  - 运行/审批/停止期间，`/default`、`/<id>` 与 `Shift+Tab` 均被拒绝并输出「运行中不能切换协作模式，请空闲后重试」。
- **`Shift+Tab` 与状态栏（`cli/app.py`、`cli/ui.py`、`cli/completer.py`）**：
  - `s-tab` 绑定改为调用 `state.cycle_collaboration_mode()`，空闲切换后刷新界面；
  - 状态行上行在 `collaboration_mode != "default"` 时展示对应角标（`PLAN` 或自定义 `badge`），`default` 隐藏不占位；底栏快捷键提示由权限切换更新为 `⇧Tab 切换协作模式`；
  - 补全菜单：`COMMANDS` 动态合入已启用协作模式（描述前缀标「协作模式」）；`/plugin` 列表同步展示文件来源自定义模式并支持启停（重启生效）。

### 4. `plan` 计划解析与四选一审查面板（`cli/plan.py`、`cli/run.py`、`cli/controller.py`、`cli/app.py`）

- **`cli/plan.py`**：
  ```python
  PLAN_OPEN = "<proposed_plan>"
  PLAN_CLOSE = "</proposed_plan>"

  @dataclass(frozen=True)
  class PlanProposal:
      title: str        # 首个 `# ` 一级标题，缺省为 "计划"
      content: str      # 去掉首尾空行后的完整 Markdown 正文

  @dataclass(frozen=True)
  class PlanParseResult:
      proposal: Optional[PlanProposal]
      unclosed: bool = False
  ```
  - `parse_plan(text: str) -> PlanParseResult`：严格匹配 ASCII 大小写敏感标签；扫描全部成对非空块的同时检查最后一个闭合标签之后是否存在未闭合的 `<proposed_plan>` 开标签——若存在未闭合开标签，则直接返回 `PlanParseResult(proposal=None, unclosed=True)`（防止前面旧完整块误弹执行面板）；否则取最后一个非空完整块返回。只解析助手最终文本，绝不扫描工具参数或工具返回。
- **回合结束触发、排队优先级与渲染（`cli/run.py`、`cli/controller.py`、`cli/app.py`）**：
  - 仅当 `state.collaboration_mode == "plan"` 且本轮正常完成（非取消、非错误）时调用 `parse_plan(assistant_text)`；
  - 若 `unclosed`：输出一行提示（如 `检测到未闭合的 <proposed_plan>，已停留在 plan 模式`），不弹面板，正常继续队列消费；
  - 若存在 `proposal`：**审查面板优先于 FIFO 排队消息**——暂存 `state.active_plan_proposal = proposal`，暂停自动派发排队消息，在终端渲染独立计划卡片并挂载四选一审查面板（复用现有纵向列表交互风格，**默认高亮第 1 项**，挂 500ms 防误触保护避免回车残留误触发）：
    1. `执行当前会话` → 清空 `active_plan_proposal` + `set_collaboration_mode("default")` + 自动发送 `请按上述计划开始实施。`（未发排队消息保留在队列供 `Alt+Up` 取回）；
    2. `清空上下文并执行` → 清空 `active_plan_proposal` + `select_session(None)`（含切回 `default`）+ 自动发送 `proposal.content`（未发排队消息保留在队列）；
    3. `留在 Plan 模式继续规划`（`Esc`） → 清空 `active_plan_proposal` + 关闭面板留在 `plan` + 若队列非空则恢复 FIFO 自动派发；
    4. `退出 Plan 模式但不执行` → 清空 `active_plan_proposal` + `set_collaboration_mode("default")` + 关闭面板（未发排队消息保留在队列）。
  - 确认语义与失效规则：只有显式选择第 1 或第 2 项算确认执行；面板挂起期间若用户在草稿区键入并提交普通消息或斜杠命令，立即清空 `active_plan_proposal`、关闭面板，再按正常提交路径处理该输入。面板只在产出计划的当轮末尾弹出，且关闭即清空，不存在陈旧计划残留。

### 5. `$<name>` 显式技能展开与补全（`cli/app.py`、`cli/completer.py`）

- **发送前展开管线（`cli/app.py`）**：
  - 新增 `expand_skill_mentions(raw_text: str, skills_bundle) -> tuple[List[str], List[str]]`（或统一由 `expand_user_message(raw_text, skills_bundle)` 协调），在交互与非交互发送前**均只扫描用户原始输入 `raw_text`**——分别从 `raw_text` 提取 `@文件` 块与 `$技能` 块，最后再统一拼到消息尾部，绝不把 `@文件` 展开后的文件内容喂给 `$` 扫描器；
  - 正则 `(?<!\S)\$([a-z0-9][a-z0-9_-]*)` 扫描 token，仅当命中 `skills_bundle` 中已发现技能名时取其 `SKILL.md` 正文，按出现顺序去重，将 `<skill name="{name}">\n{body}\n</skill>` 拼到消息尾部；原消息文本保持可读不删除 `$name`；该展开只在当轮执行一次（随该条用户消息正常进入会话历史），不修改系统提示词、不重建 Agent、不在后续轮次重复注入；
  - 未命中的 `$xxx`（如 `$HOME`、`$PATH`、`$100`）静默原样保留，不产生告警；不自动展开 `references/`。
- **自动补全（`cli/completer.py`）**：
  - 参照 `@` 文件补全，当光标前存在空白/行首触发的 `$<prefix>` 时，弹出已发现技能补全列表（展示技能名与首行描述，Tab/Enter 插入 `$<name>` 不直接提交）。

## Testing Decisions

测试原则：沿用仓库离线回归与最小充分行为原则，只保护外部可观测契约、边界与状态不变量，不锁定私有辅助函数或内部渲染细节。全部覆盖收敛在 **2 条接缝**：

1. **单元与集成接缝（离线假模型 + `AppState` + `plugins` + `extensions`）**
   - **协作模式注册与双层发现**：内置 `default`/`plan` 默认排序；用户级 `~/.aaa/modes/*.md` 免信任加载，项目级 `.aaa/modes/*.md` 经 `trust.KINDS` 门控（未信任时不加载、不覆盖用户模式、不进 `Shift+Tab`；已信任仓库按 `project > user > extension` 加载并带 `[项目]` 标记）；frontmatter 解析、`order` 自定义排序、非法/空正文/与内置命令或内置模式重名拒载并告警、`.disabled` 停用；`ExtensionContext.register_collaboration_mode` 与文件优先规则、`Event`/`ToolCall`/`RenderInfo` 透传 `collaboration_mode`；`create_plugin(kind="mode")` 落盘与保留名拒绝。
   - **正交性与生命周期**：切换 `default` ↔ `plan` ↔ 自定义模式前后 `SandboxPolicy`、`ApprovalPolicy` 与工具名列表完全不变；`set_collaboration_mode` 重建主 Agent 但保持 `session_id`；系统提示词 `<collaboration_mode>` 注入与 `default` 零注入；`/new`、`/session <id>`、重启、`-c`/`-r` 回 `default`，`/fork` 保留；运行中切换被拒；非交互与委派子代理固定 `default`。
   - **命令与快捷键**：`/<id>` toggle、`/<id> <正文>` 切入直发、跨模式直切、`/default` 显式返回、顶层冲突优先级（内置命令 > 内置模式 > 自定义模式 > `commands/*.md`）；`Shift+Tab` 按 `order` 循环全部已启用模式且不再改权限档。
   - **`plan` 解析、排队优先级与四选一交接**：完整块、多块取最后、未闭合提示（含「先完整块 + 后未闭合草稿」时不弹面板）、空块忽略、工具参数同名标签忽略；正常轮末存在 `Alt+Enter` 排队消息时面板优先暂停派发，选「继续规划」恢复派发、选执行/退出保留队列不乱发；四选一动作各自验证（当前会话保留历史发短指令、新会话新建 ID 仅带正文、继续规划不重建、退出不发消息、提交新输入自动关面板并清除 `active_plan_proposal`）；打断/失败不触发审查面板且零仓库文件写入。
   - **内置技能与 `$<name>` 展开**：三个新内置技能可被 `plugins.build_skills` 发现且允许用户级覆盖；`$<name>` 仅扫描用户原始输入（`@文件` 附件正文中含 `$code-review` 绝不误触发）、单/多技能展开与去重、未命中 `$HOME`/`$100` 静默保留、交互与非交互（`-p`/`--mode json`）一致生效、`$` 补全候选正确、`/skills` 行为不变。

2. **真实终端 PTY 接缝（复用 `tests/pty_cases.py`）**
   - 新增一条聚焦主路径的 PTY 用例：`/plan` 与 `Shift+Tab` 切换（核验状态栏角标与权限档不变）→ 假模型普通文本收尾（无结算守卫）→ 假模型输出 `<proposed_plan>` 触发四选一面板 → 覆盖「继续规划」「执行当前会话」「清空上下文并执行」「退出不执行」关键路径 → `$grill-me` 补全与展开。

## Out of Scope

- **结构化多选问卷工具（如 `request_user_input`）**：首版通过普通对话与 `grill-me` 技能澄清，不在本规格新增交互问卷工具。
- **自动向用户仓库写入/清理计划文件**：不做 `docs/plans/<slug>-plan.md` 自动落盘与 `/plan done` 删除流程。
- **统一管理命令 `/collab`、启动参数 `--plan`/`--collab` 与 `config.toml` 默认协作模式键**：交互启动恒为 `default`，不做冗余入口。
- **新增 `/skill` 显式调用命令**：显式调用统一只用 `$<name>`，`/skills` 保持清单管理不变。
- **将 `/mode` 更名为 `/sandbox`**：本轮保留 `/mode` 不变。
- **编程式扩展的通用轮末模态弹窗/审查回调框架**：第三方模式先复用现有 `Event`、`ToolCall`、`RenderInfo` 与 `register_panel`。
- **协作模式持久化进 `sessions.db` 与非交互/子代理协作态**：协作模式仅作为交互主会话的内存运行态。

## 实施切片与验收顺序

完整交付拆为 5 个可独立验证的垂直切片，按序推进：

### P1 协作模式内核、双层发现与提示词注入

- `config/paths.py`（`MODES_DIR`）、`trust.py`（`KINDS` 新增 `"modes"` 仓库信任指纹）、`plugins.py`（`CollaborationModeSpec`、`modes/*.md` 发现与信任门控、冲突校验、排序、`create_plugin(kind="mode")`）。
- `extensions/protocol.py`、`extensions/loader.py`（`register_collaboration_mode` 与 `collaboration_mode` 透传）。
- `runtime/prompts/plan-mode.md`、`runtime/prompt.py`、`runtime/agent.py`（`<collaboration_mode>` 注入）。
- **验收**：双层发现、仓库信任拦截/放行、排序、冲突隔离与提示词注入单测通过；`boundary` / `sandbox` / `tools` 零变更且工具面完全不变。

### P2 CLI 切换入口、`Shift+Tab`、状态栏与生命周期

- `cli/state.py`（`set_collaboration_mode`、`cycle_collaboration_mode`、`/new`/`/fork` 语义）。
- `cli/commands/dispatch.py`、`cli/app.py`、`cli/completer.py`、`cli/ui.py`、`cli/commands/extensions.py`（`/<id>`、`/default`、冲突优先级、`Shift+Tab` 改绑、运行中保护、状态栏角标与 `/plugin` 展示）。
- **验收**：切换只改协作态与提示词，沙箱与审批不变；`Shift+Tab` 按 `order` 循环；运行中切换被拒；状态栏与补全验证通过。

### P3 内置 `plan` 闭环（解析、卡片与四选一审查面板）

- `cli/plan.py`（`<proposed_plan>` 解析与容错）。
- `cli/run.py`、`cli/controller.py`、`cli/app.py`、`cli/render.py`（回合末解析、计划卡片渲染、四选一审查面板与默认高亮第 1 项、500ms 防误触、输入打断关面板）。
- **验收**：完整计划、多块、未闭合、空块、工具参数同名标签、打断与四项执行/退出分支集成测试与 PTY 主路径全部通过，且零仓库文件写入。

### P4 内置工程技能与 `$<name>` 显式调用

- 新增 `src/aaa/builtin_skills/{grill-me,code-review,diagnosing-bugs}/SKILL.md`，更新 `create-extension`。
- `cli/app.py`、`cli/completer.py`（`expand_skill_mentions` 接入交互与非交互发送前管线、`$` 补全菜单）。
- **验收**：三技能发现与用户级覆盖通过；`$<name>` 展开、多技能去重、`$HOME`/`$100` 防误伤、交互与非交互一致生效；`/skills` 契约无回归。

### P5 扩展文档、全量回归与收口

- 新增 `docs/extending/collaboration-modes.md`，更新 `docs/extending/README.md`、`docs/commands.md`、`docs/architecture.md` 与受影响模块 `DESIGN.md`（将计划行转为现行机制）。
- 运行 `uvx --offline ruff check src tests`、`./tests/run.sh` 与新增 PTY 用例；在 `HANDOFF.md` 登记六要素验证记录。

## 收尾状态

- P1–P5 已全部实现并通过验收（含独立 QA 复验）；机制与不变量沉淀于 `docs/collaboration-mode-design.md` 及各模块 `DESIGN.md`。本规格按宪法（2026-12-06 修订）默认留存，用于审核与校对。
