# 协作模式与显式技能调用设计

状态：**已实现（2026-12-06）**。本文件维护协作模式、内置 `plan` 闭环、内置工程技能与 `$<name>` 显式技能调用的跨模块设计；单模块机制与不变量落位至各自 `DESIGN.md`，实施规格见 `docs/plans/collaboration-mode-spec.md`（留存用于审核与校对）。

关联：`docs/architecture.md`、`docs/sandbox-design.md`、`src/aaa/cli/DESIGN.md`、`src/aaa/runtime/DESIGN.md`、`src/aaa/extensions/DESIGN.md`、`src/aaa/boundary/DESIGN.md`。

## 一、核心架构：三维度正交与三符号分工

### 1.1 三维度正交

系统将执行控制拆成三条彼此独立的正交轴：

1. **权限约束轴（`SandboxPolicy`）**：`read-only` / `workspace-write`（默认）/ `danger-full-access`，由 `/permissions` 与 `--permission` 控制，是物理文件写底线。
2. **交互偏好轴（`ApprovalPolicy`）**：`hitl` / `on-request` / `never`，由 `/permissions` 与 `--approval` 控制，决定何时打断用户确认。
3. **协作模式（`CollaborationMode`）**：内置 `default` 与 `plan`，并向用户和扩展开放自定义协作模式（如 `/ask`、`/review`），决定当前对话的工作姿态与协作引导。

硬边界：

- 进入、切换或退出任何协作模式**不改变**当前 `SandboxPolicy` 与 `ApprovalPolicy`。
- 协作模式**不增删、不隐藏、不禁用**任何内置或外部工具；工具装配与权限判定对协作模式零感知。
- 规划期「不修改仓库」属于提示词层行为引导，物理防写由用户自行通过 `/permissions` 决定。
- 协作模式**仅限交互式主会话（REPL）**；非交互模式（`-p` / `--mode json`）与后台委派子代理固定运行在 `default` 模式。

### 1.2 输入三符号分工

终端输入的三类前缀符号职责彻底分立，互不抢占命名空间：

| 符号 | 职责 | 作用域 |
|---|---|---|
| `/` | 内置命令、协作模式切换（`/<id>`、`/default`）与一次性命令模板 | 交互 REPL |
| `@` | 文件与图片附件展开（`@路径`） | 交互与非交互 |
| `$` | 显式技能调用展开（`$<技能名>`） | 交互与非交互 |

`/skills` 保持为框架技能清单查看命令，不承担显式调用职责，也不新增 `/skill` 命令。

## 二、协作模式注册表与双层扩展

### 2.1 数据模型与排序

每个协作模式由不可变声明 `CollaborationModeSpec` 描述：

- `id`：唯一标识，匹配 `[a-z0-9][a-z0-9_-]*`；内置保留 `default`、`plan`。
- `name`：可读展示名（缺省取 `id`）。
- `description`：补全菜单与 `/plugin` 列表中的单行说明。
- `badge`：状态栏角标短标（`plan` 默认为 `PLAN`，自定义模式缺省取 `id.upper()`）。
- `order`：整数排序权重，决定 `Shift+Tab` 循环顺序；默认 `default = 0`、`plan = 10`、未指定 `order` 的自定义模式取 `100`，同权重按 `id` 字母序排列。
- `instructions`：协作模式提示词文本或按上下文求值的渲染函数（`default` 为空）。
- `source`：来源标记（`builtin` / `user` / `project` / `extension`）。

### 2.2 双层接入机制

自定义协作模式支持纯文本声明式与编程式扩展两条通道，汇聚到同一份运行期注册表：

1. **声明式 Markdown 文件（主入口）**
   - 发现目录：用户级 `~/.aaa/modes/<id>.md`（`config/paths.py` 声明 `MODES_DIR`）与项目级 `.aaa/modes/<id>.md`。
   - 仓库信任门控：用户级 `~/.aaa/modes/` 免信任直接加载；项目级 `.aaa/modes/` 纳入既有仓库信任体系（`trust.KINDS` 新增 `modes`，启动时与其他项目级类别合并为一次确认，选「始终信任此仓库」或传 `--trust-repo` 后即自动放行，不逐个模式弹窗）。未获仓库信任时整个项目 `.aaa/modes/` 不加载（不覆盖用户模式、不进入 `Shift+Tab` 循环）。
   - 覆盖规则：已信任仓库中同 `id` 时项目级覆盖用户级（补全与 `/plugin` 标注 `[项目]` 来源）；与内置系统命令或内置协作模式（`default`、`plan`）重名时拒绝加载并在启动时记录告警，不静默覆盖。
   - 文件格式：可选 YAML frontmatter（支持 `name`、`description`、`badge`、`order`）+ Markdown 正文（协作提示词；正文为空视为无效定义并告警跳过）。
   - 生效与停用：启动时发现一次，重启生效；移除文件或放置 `<id>.md.disabled`（或同目录停用标记）即停用。
   - 创建工具：内置 `create_plugin` 扩展支持 `kind="mode"`，按 `ALWAYS_ASK_TOOLS` 规则每次写入经人工确认落盘至 `~/.aaa/modes/<id>.md`。
2. **编程式扩展 API（极简接口，复用 `ExtensionContext`）**
   - `ExtensionContext` 新增 `register_collaboration_mode(id, *, name="", description="", badge="", order=100, instructions)`，受同一命名校验、内置保护与失败隔离约束（与文件声明同 `id` 时文件声明优先，与 `register_command` 一致）。
   - 向既有扩展回调对象透传当前 `collaboration_mode: str`：`Event.payload`、`ToolCall` 与 `RenderInfo` 均可读取当前所处协作模式，供第三方扩展在既有事件、工具拦截器与状态栏面板中按模式联动。
   - 不在 `ExtensionContext` 另建通用轮末模态弹窗或审查动作回调框架；扩展层依然不能接触 Agent 实例或改写执行路径。

### 2.3 发现与扩展文档

- 所有已加载的自定义协作模式自动出现在 `/` 补全菜单（标「协作模式」）与 `/plugin` 列表中。
- 落地时同步新增 `docs/extending/collaboration-modes.md`，更新 `docs/extending/README.md` 总览表与 `src/aaa/builtin_skills/create-extension/` 技能指引。

## 三、交互入口、快捷键与运行期生命周期

### 3.1 斜杠命令与冲突优先级

不设统一管理命令（无 `/collab`），所有非 `default` 协作模式直接注册为顶层斜杠命令 `/<id>`：

- `/<id>`（无参数）：当前不处于该模式时切入；已处于该模式时切回 `default`（toggle）。
- `/<id> <正文>`（带参数）：立即切入该模式并将 `<正文>` 作为本轮用户消息发出，回合结束后停留在新模式。
- 跨模式切换：在任意协作模式（如 `plan`）下直接输入另一模式命令（如 `/ask` 或 `/ask 问题`），直接切过去，无需先回 `default`。
- `/default`：在任意协作模式下显式切回 `default`（不设 `/<id> off` 子命令，避免与带正文直发冲突）。

顶层 `/` 分派优先级固定为：

```text
内置系统命令（/permissions、/help、/default 等）
  > 内置协作模式（/plan，不可覆盖）
  > 自定义协作模式（/<id>）
  > 一次性提示词命令模板（commands/*.md 与 register_command）
```

### 3.2 快捷键 `Shift+Tab`

- 空闲时按 `Shift+Tab` 按注册表 `order`（同权按 `id` 字母序）循环切换**全部已注册协作模式**（仅内置时即 `default ↔ plan`；装有自定义模式时按序轮换）。
- 沙箱权限与审批偏好统一由 `/permissions` 切换并写盘，`Shift+Tab` 不再变更权限档。
- 运行、审批或停止期间按 `Shift+Tab` 或执行协作模式切换命令均拒绝，并提示空闲后重试。

### 3.3 状态栏、提示词注入与 Agent 重建

- **状态栏**：`default` 态隐藏不占位；非 `default` 态在状态行上行展示当前模式角标（如 `PLAN` 或自定义 `badge`）；底栏快捷键提示更新为 `⇧Tab 切换协作模式`。
- **提示词注入**：切换协作模式属于运行期变更——当场重建主 Agent，**不改变当前会话 ID**。系统提示词在权限与交互策略块（`<permission_mode>` / `<approval_policy>` / `<sandbox_status>`）之后注入：
  ```xml
  <collaboration_mode name="<id>">
  ...协作模式正文...
  </collaboration_mode>
  ```
  `default` 模式不注入该块。注入文本计入 `/insight` 的基础提示词段。

### 3.4 启动默认态与会话生命周期

- 交互启动恒以 `default` 进入：不新增 `--plan`/`--collab` 启动参数，不在 `config.toml` 增加默认协作模式配置键。
- 协作模式是**进程内临时运行态**，不写入 `sessions.db` 元数据：
  - `/new` 与 `/session <id>` 切换会话：重置回 `default`。
  - 重启或 `-c` / `-r` 续接历史会话：以 `default` 启动。
  - `/fork`：保留当前运行中的协作模式，便于沿同一思路继续分叉探索。

## 四、内置 `plan` 模式闭环

### 4.1 对话式协作与非变更引导

- **无结算守卫**：普通文本、调研分析、澄清追问与完整计划均可自然结束回合，不在 Agno 执行循环外拦截或打回重试。
- **不新增结构化问卷工具**：需求澄清通过普通对话完成；`plan` 提示词在需求模糊或存在关键架构分叉时，软引导模型运用内置 `grill-me` 技能逐轮追问收敛，但不强制绑定。
- **不自动落盘用户仓库**：计划提出后仅在会话中呈现并暂存于当前内存态，不自动向用户项目写入文件；用户需要保存会话或计划时使用既有 `/export`。

### 4.2 `<proposed_plan>` 协议与容错

- 模型形成完整实施计划时，在助手回复中用 `<proposed_plan>` 与 `</proposed_plan>` 包裹完整 Markdown 计划正文。
- CLI 仅在回合正常结束后对助手最终文本执行一次性解析（流式输出阶段不弹窗、不打断工具调用或审批）；工具调用参数中的同名标签忽略。
- 容错规则：
  - 同一回合出现多个完整块且尾部无未闭合开标签：取最后一个生效。
  - 存在未闭合 `<proposed_plan>`（无论前面是否已出现过完整块）：输出一行轻微提示，不弹审查面板，停留在 `plan`（防止误确认已被后续草稿覆盖的旧计划）。
  - 空块或仅空白：忽略，不弹审查面板，停留在 `plan`。
  - 回合被用户打断或运行失败：不触发审查面板，停留在 `plan`。

### 4.3 计划卡片、排队优先级与四选一审查面板

解析到完整计划后，终端渲染独立计划卡片并挂载四选一审查面板（默认高亮第 1 项；`Esc` 等同第 3 项）：

- **与排队消息（`Alt+Enter`）的先后顺序**：正常轮末检测到完整计划时，**审查面板优先**，暂停自动派发 FIFO 排队消息。选择「留在 Plan 模式继续规划」后若队列仍有待发消息则恢复 FIFO 派发；选择「执行当前会话」「清空上下文并执行」或「退出 Plan 模式但不执行」时，未发出的排队消息原样留在队列中（供 `Alt+Up` 取回），不自动穿插发送。
- **确认边界与旧计划失效**：只有显式选中面板第 1 项或第 2 项才算用户确认执行；面板挂起期间若用户直接提交普通消息或斜杠命令，自动关闭面板并按当前输入处理，不触发执行。面板一经关闭，本次内存中的待确认计划立即清除失效，不留跨轮陈旧计划（正因面板只在产出 `<proposed_plan>` 的当轮末尾弹出，计划正文恒在上一轮紧邻上下文中）。

| 选项 | 行为 |
|---|---|
| 1. **执行当前会话**（默认高亮） | 切回 `default`（重建主 Agent），保留当前会话上下文，自动发送简短执行指令（不重复粘贴计划正文）；沙箱与审批档不变 |
| 2. **清空上下文并执行** | 新建会话并切回 `default`，将完整计划正文作为新会话首条用户消息发送（保证新会话自包含）；沙箱与审批档不变 |
| 3. **留在 Plan 模式继续规划**（`Esc`） | 关闭面板，停留在 `plan` 模式继续对话与修订；不重建 Agent；若队列有消息则恢复派发 |
| 4. **退出 Plan 模式但不执行** | 切回 `default` 并关闭面板，不发送执行消息；沙箱与审批档不变 |

执行跳转若因重建 Agent 失败则保留报错可见，不伪造执行成功。

## 五、内置工程技能与 `$<name>` 显式调用

### 5.1 新增内置技能

在 `src/aaa/builtin_skills/` 下新增三个通用工程方法论技能（与既有 4 个创建向导技能并列；遵循 `project > user > builtin` 既有优先级，用户同名技能可覆盖）：

| 技能名 | 职责与边界 |
|---|---|
| `grill-me` | 面向模糊需求、方案与架构决策的设计树式多轮追问澄清：按前沿分轮提问、每题附推荐答案，查事实自行用只读工具完成，直到边界收敛再进入产出；纯对话运作，不假设专用问卷工具 |
| `code-review` | 面向变更集的结构化代码审查：基于只读检查与可选后台委派并行核对规范与需求一致度，按严重度与证据位置输出结论，不自动改代码 |
| `diagnosing-bugs` | 面向故障与性能退化的根因诊断闭环：先复现并收集证据、提出可证伪假设、最小化定位根因、验证修复与回归，不凭猜测盲改 |

三份 `SKILL.md` 均以中文编写、只引用 `aaa` 实际装配的工具面，正文自足描述机制。同时更新 `create-extension` 技能，补充自定义协作模式的创建指引。

### 5.2 `$<name>` 显式技能调用协议

- **复用发送前消息展开管线**：与现有 `@文件` 展开同层，**同时在交互 REPL 与非交互模式（`-p` / `--mode json`）生效**。
- **白名单精确匹配与原始输入隔离**：与 `@文件` 一样**只扫描用户原始输入文本**（绝不扫描 `@文件` 展开后的附件正文，防止文件内容里的 `$code-review` 等文本误触发）。匹配位于行首或空白之后的 `$<token>`（`(?<!\S)\$([a-z0-9][a-z0-9_-]*)`），仅当 `<token>` 精确命中当前已发现技能表时触发展开；单条消息允许引用多个技能（重复引用去重保序）；未命中任何已发现技能的 `$HOME`、`$100`、`$PATH` 等静默原样保留，不报错、不提示。
- **消息尾部一次性正文注入**：将每个命中的技能 `SKILL.md` 正文以 `<skill name="<name>">…</skill>` 块与 `@文件` 块一起追加到本轮用户消息尾部。技能正文只在当轮展开一次（随该条用户消息正常进入会话历史），不修改系统提示词、不重建 Agent、不在后续轮次重复注入；技能附带的 `references/` 资料不自动递归展开，仍由模型按需通过 `get_skill_reference` 读取。
- **补全体验**：交互输入区键入 `$` 时像 `@` 一样触发已发现技能名的自动补全菜单（展示技能名与首行描述）。

## 六、模块职责与依赖

维持既有单向依赖，不引入反向引用：

| 模块 | 本次职责 |
|---|---|
| `config/paths` | 新增 `MODES_DIR = HOME_DIR / "modes"` |
| `plugins` / `trust` | 新增协作模式发现（用户级 + 项目级 `.aaa/modes/*.md`）、`trust.KINDS` 新增 `modes` 仓库信任门控、frontmatter 解析、冲突告警与 `create_plugin(kind="mode")` |
| `extensions` | `ExtensionContext.register_collaboration_mode`、注册表合并与 `Event`/`ToolCall`/`RenderInfo` 透传 `collaboration_mode` |
| `runtime` | `instructions_for` / `system_instructions` / `build_agent` 接入 `<collaboration_mode>` 注入；新增 `runtime/prompts/plan-mode.md`；新增三份内置技能与 `create-extension` 引用 |
| `cli` | `CollaborationMode` 运行态管理与 `set_collaboration_mode`、顶层 `/<id>` 与 `/default` 分派、`Shift+Tab` 改绑、状态栏角标、`cli/plan.py` `<proposed_plan>` 解析与四选一审查面板、`$` 显式技能展开与补全 |
| `boundary` / `sandbox` / `tools` | **零改动**（对协作模式完全无感知） |
