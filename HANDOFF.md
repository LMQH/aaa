# HANDOFF

- 更新日期：2026-12-15
- 版本控制：git（`origin` → `https://github.com/LMQH/aaa.git`）；`main` 已推送；依赖由 `pyproject.toml` + `uv.lock` 复现。
- 当前状态：主会话由 Agno 原生 `Agent.run()` 驱动。委派统一用原生后台执行；`wait_agent` 可在本轮领取结果，未领取的结果在回合边界交还。记忆默认关闭；通过 `/memory engine` 选择内置或外置，重启生效。开发自测入口为 `scripts/aaa-dev.sh` / `scripts/aaa-dev.cmd`，测试入口为 `./tests/run.sh` / `scripts/aaa-test.cmd`，项目级开发技能为 `.aaa/skills/dev/SKILL.md`；已发 v0.1.0、v0.1.1、v0.1.2 与 v0.1.3，PyPI 渠道可用（`amaterasu-agno-agent`）。
- 文档分工：`AGENTS.md` 维护项目要求与流程，`docs/architecture.md` 维护系统结构与跨模块约定，模块 `DESIGN.md` 维护本模块机制与不变量，`README.md` 只讲用法。

## 更新器修复与真实 uv 升级验收（待下次发版）

- **问题**：按 README 的 `uv tool install amaterasu-agno-agent` 安装时，uv 记录精确版本锁定（如 `==0.1.3`）；旧 `aaa update` 的按包名路径调用 `uv tool upgrade`，只能同步依赖，无法越过锁定升级 AAA 本身，并因版本号未变误报「已是最新版本」。`aaa update` 自 v0.1.2 引入时即存在该缺陷；此前升级未经过此路径（0.1.0/0.1.1 没有该命令，靠重跑安装脚本）。安装脚本用本地 wheel 安装时 receipt 记录 `path`，旧 `receipt_source` 还把它误判为包名来源，导致 `aaa update` 同样走错分支。
- **修复**：按包名来源改为 `uv tool install PACKAGE@latest`；Release wheel 来源识别同时接受 `url` 与安装脚本使用的本地 `path`；`src/aaa/cli/update.py`、`src/aaa/cli/DESIGN.md`、`docs/release.md` 已同步。
- **验收测试**：`tests/test_cli_update.py` 的 `RealUvUpgradeTest` 在隔离 `UV_TOOL_DIR`/`UV_TOOL_BIN_DIR` 中分别验证：本地最小 wheel 的 `0.1.3` 精确锁定安装经真实 `upgrade_via_uv()` 升级到 `0.2.0`；安装脚本式本地 wheel 安装的 receipt 被识别为 Release wheel 来源；不走网络，随 `./tests/run.sh` 离线回归执行。
- **验证（2026-12-16，macOS arm64，Python 3.13）**：命令 `PYTHONPATH=src .venv/bin/python -m unittest tests.test_cli_update -v`；预期依据：旧 `uv tool upgrade` 在精确锁定下应失败于升级断言，旧来源识别应误判 `path`；结果：24 项全部通过，其中 `test_upgrades_exact_version_pinned_install`、`test_detects_installer_local_wheel_source`、`test_local_wheel_path_is_release_source` 通过；另在隔离 uv 临时环境实测 `uv tool install amaterasu-agno-agent@latest` 将 `0.1.3` 升级到 `0.2.0` 并解除精确锁定；证据位置：`tests/test_cli_update.py` 与本次终端验证记录。
- **未覆盖风险**：已安装 `0.1.3` 或 `0.2.0` 旧更新器的用户无法靠旧代码取得本次修复，仍需手动执行一次 `uv tool install amaterasu-agno-agent@latest`；修复随下一版本发布生效。

## 待下次发版携带：Windows 安装脚本（2026-12-15）

- `scripts/install.ps1`（PowerShell 5.1+ / 7）与 `scripts/install.cmd`（CMD 入口）自举 `uv`，从 GitHub Release 下载 wheel 与 `SHA256SUMS` 并校验，支持 `-Version` / `-Wheel` / `-Mirror` / `-IndexUrl`，安装后由新版确认数据迁移；Windows 原生无 OS 沙箱，受限模式命令逐条确认。
- `src/aaa/cli/update.py`：`aaa update` 在 Release wheel 来源下按平台重跑 `install.sh` / `install.ps1`；`tests/test_cli_update.py` 覆盖 Windows 下载与运行 PowerShell 安装脚本。
- `.github/workflows/release.yml`：`smoke` 矩阵加入 `windows-latest`，通过 `install.cmd -Wheel` 走 `install.ps1` 安装并断言 `aaa --version`；`draft-release` 上传 `install.ps1` / `install.cmd`。`scripts/release.py verify` 按 tag 是否包含这两个脚本要求对应 Release 资产。
- `README.md`、`docs/release.md` 已同步 Windows 安装说明。`v0.1.3` 已发布资产不包含本改动；本轮未推送、未触发 GitHub。

## 模型智能指数（随包快照）

- 机制：能力字典 schema 2 新增 `i`（IQ）、`t`（tokens/s）、`l`（首答延迟）与 `intel` 元数据；`scripts/build_model_catalog.py` 发版时从 Artificial Analysis 免费目录抓一次，按「别名 → `canonical_model_id` → 归一 id → 同厂商最新」匹配；运行时 `/models refresh` 只更新 models.dev 四字段，`carry_index` 保留指数与速度。`/model` 选择器在右侧说明列显示 `IQ 32 · 220t/s`，`/model info` 加「智能指数」「输出速度」「首答延迟」三行，来源署名 `Artificial Analysis`。key 只从 `AA_API_KEY` 或 `~/.secrets/aaa/aa.key`（或 `aa.txt`）读取，不进仓库、不随包。
- 验证（2026-12-10，macOS arm64，Python 3.13）：
  - `./tests/run.sh`：866 项离线回归，OK（skipped=1）。
  - 构建（真实 AA key）：`scripts/build_model_catalog.py`，329 家、10043 模型、128 KB，智能指数命中 3294/10043；本机 5 个配置模型都有分数与速度（deepseek-flash 32 / 220t/s / 28s，deepseek-v4-pro 23 / 103t/s / 54s，glm-5.3-flash 28 / 59t/s / 77s，glm-5.4 42 / 94t/s / 42s）。
  - PTY 实机：`/model info` 输出 `智能指数 32（Artificial Analysis v5）`、`输出速度 220 tok/s`、`首答延迟 28 s（含思考）`；`/model` 选择器两列输出 `tokenhub/deepseek-flash    IQ 32 · 220t/s`。
  - 跨渠道兜底：裸模型 id 在全目录 576 个中无冲突，tokenhub 等目录外聚合渠道取到唯一值。

## 当前主线：协作模式与 `$<name>` 显式技能调用（已实现，独立 QA 复验通过）

按 `docs/plans/collaboration-mode-spec.md` 五切片（P1–P5）全部落地主树；设计总纲见 `docs/collaboration-mode-design.md`，机制已沉淀进 `docs/architecture.md`、`src/aaa/cli/DESIGN.md`、`src/aaa/runtime/DESIGN.md`、`src/aaa/extensions/DESIGN.md` 与 `docs/extending/collaboration-modes.md`：

- **第三正交维度**：协作模式（`CollaborationMode`）与权限约束轴、交互偏好轴完全正交——切换只重建执行体同步 `<collaboration_mode>` 提示词，不改 `SandboxPolicy`、`ApprovalPolicy`、工具面与会话 id；仅交互主会话可用，非交互与委派子代理固定 `default`。
- **双层注册表**：内置 `default`/`plan`；声明式 `~/.aaa/modes/<id>.md`（免信任）与项目级 `.aaa/modes/`（`trust.KINDS` 新增 `modes`，与既有类别合并一次信任询问）；`ExtensionContext.register_collaboration_mode` 编程式注册，`Event.payload`/`ToolCall`/`RenderInfo` 透传 `collaboration_mode`；`create_plugin(kind="mode")` 每次确认后落盘。
- **交互入口**：`/<id>` 无参 toggle、带正文切入直发、跨模式直切、`/default` 回默认；顶层优先级 内置命令 > 内置模式 > 自定义模式 > 命令模板；`Shift+Tab` 改绑为按 `(order, id)` 循环协作模式（`/mode` 仍切权限档）；运行/审批/停止期间拒绝切换；状态栏角标 `default` 隐藏、非 `default` 显示 `badge`。
- **plan 闭环**：轮末一次性解析 `<proposed_plan>`（多块取最后、未闭合提示不弹面板、空块忽略、工具参数不解析），渲染计划卡片并挂四选一审查面板（默认高亮「执行当前会话」，500ms 防误触，优先于 FIFO 排队消息）；四项动作、输入打断关面板、面板关闭即清除 `active_plan_proposal`，不自动写用户仓库。
- **内置技能与 `$` 调用**：新增 `grilling`、`code-review`、`diagnosing-bugs` 三个内置技能并更新 `create-extension`；`$<技能名>` 经 `expand_user_message` 与 `@文件` 同层展开（只扫原始输入、去重保序、未命中静默保留），交互与非交互一致，`$` 触发技能补全；`/skills` 契约不变。
- **收尾**：实施规格 `docs/plans/collaboration-mode-spec.md` 与设计总纲留存用于审核与校对（宪法 2026-12-06 修订：spec/plan 不再强制删除）。

## 已收口主线：OS 沙箱与统一工具面（已实现，已提交 dc73c3d）

核心改造已落地主树并通过离线回归、macOS Seatbelt 真机走查、PTY 交互验证与双轴代码审查；完整机制见 `docs/sandbox-design.md` 与 `src/aaa/sandbox/DESIGN.md`：

- **三维度正交**：权限约束轴（`SandboxPolicy`：三模式文件写硬隔离，读与网络不在沙箱层拦截）× 交互偏好轴（`ApprovalPolicy`：`hitl` / `on-request` / `never`，静默绝不扩权，支持 `--approval`、`/approval` 与 `boundary.default_approval`）× 协作模式（Plan 不删工具、不动沙箱）。
- **执行与平台**：新增 `src/aaa/sandbox/`（`Sandbox` Protocol、`SeatbeltSandbox`、`BwrapSandbox`、`WindowsStubSandbox`、`_posix.py`）；命令/子进程受限模式经 OS 沙箱执行，内置文件工具留在进程内消费同一 `SandboxPolicy` 并取消敏感读排除。`sandbox` 层严格 fail closed，无沙箱时由 `boundary`/`cli` 显式展示降级提示并退回逐条审批（`never`/非交互/子代理硬拒）。
- **工具、委派与退役**：三模式统一工具面已切换，命令支持两步显式提权（`denied` → `escalate=true` + `justification` 走调用前 HITL 单次放行）；危险命令全模式统一按交互偏好轴生效；Agno 原生绕沙箱技能脚本工具（`get_skill_script`）三档禁用；MCP 透传 `readOnlyHint`、Python 扩展用 `read_only` 声明只读；委派支持 `sandbox_mode` 单向收窄（Team 向成员传播）与子代理锁定 `never`；旧能力裁剪层（`resolve_policy`/`ModePolicy`/`Isolation`/`capabilities`/`tools_for_mode`）及扩展旧别名已彻底删除。
- **待确认收尾**：临时规格与切片清单（`docs/plans/sandbox-spec.md` 与 `docs/plans/sandbox/01..08-*.md`）留存用于审核与校对（宪法 2026-12-06 修订后不再强制删除）；Windows OS 沙箱按排期列为独立后置专项。

## 并行线：目标模式 v2（已实现，独立 QA 复验通过）

按 owner 2026-12-15 认可的七条取舍重写目标模式；机制见 `docs/collaboration-mode-design.md` 第五节、`src/aaa/cli/DESIGN.md`、`src/aaa/runtime/DESIGN.md` 与 `src/aaa/sessions/DESIGN.md`：

- **会话级完成条件契约**：`/goal [--budget N] [--turns N] <可判定的完成条件>` 由用户设定（取代旧 goal 协作模式与三行批准协议；`goal` 保留为内置命令名、不进 `Shift+Tab`）；目标存 `sessions.db` 的 `aaa_session_goal`，切换会话/重启/`-c`/`-r` 恢复为暂停，`/fork` 复制暂停副本，`/new` 不带，删除会话一并删除；非交互与子代理不加载不注入。
- **独立判定与自动续跑**：每轮正常结束由 `tiny` 角色隔离调用判定器（无工具，只看条件、本轮回复与工具轨迹，只认真实工具输出证据）输出 `met` / `continue` / `needs_user`；`continue` 时控制器在空闲且无排队消息时发起下一轮；`met` 停止；`needs_user` 暂停、用户回复自动恢复；判定失败重试一次后暂停。
- **护栏**：token 预算（默认 200k）、轮次上限（默认 30）、连续失败上限、无进展阈值、plan 模式暂停并禁止设定/继续目标、Esc 暂停；预算与轮次在非 `met` 结果前检查、恢复前复核；判定期间 Esc 不覆盖用户暂停且只并入本轮 tokens；暂停原因文案区分 plan/restore/判定失败/运行失败等。
- **控制**：`/goal` 无参打开状态面板（继续 / 暂停 / 解除）；状态栏显示 `GOAL` 与剩余预算；模型没有设定、暂停或解除入口。
- **旧实现移除**：goal 协作模式、`<goal_proposal>` / `<goal_check>` / `<goal_close>` 标签、批准面板、验收卡片、`_goal_gate` 与 `gate_note` 链路全部删除；plan 行为不变。
- **独立 QA**：[GoalQa](agent://GoalQa) 首轮判 Block 并报 6 项缺陷与若干残余风险；修复后 [GoalQaRecheck](agent://GoalQaRecheck) 复验 D1/D2 后判 **pass**，无阻塞缺陷。

## 并行线：CLI 交互与视觉样式优化（已实现，待 owner 验收）

- 实施规格 `docs/plans/cli-visual-ux-spec.md` 六切片已全部落地（机制浓缩进 `src/aaa/cli/DESIGN.md` 现行章节，计划节已删）；规格文件与配套调研 `docs/research/cli-omp-tui-feasibility.md` 待 owner 确认后删除。
- 架构深挖评审（2026-12-04，分析线产出）：`src/aaa/cli`（37 文件 8,801 行）7 个深化候选——#1 收拢斜杠命令注册表与统一分派主干、#2 收拢执行上下文与取消/发射 seam、#3 拆出可构造交互会话与内联布局 module、#4 统一终端会话与浮层宿主、#5 收紧 `AppState` 不变量、#6 统一附件与富媒体管线、#7 收口 `ui.py` 杂物抽屉；推荐顺序 #1 → #2 → #3+#4。工件为临时 HTML（`/tmp/architecture-review-20261204-1649.html`），未入库，属后续深化方向，不进本规格范围。

## 并行线：状态条会话累计用量（已实现，独立 QA 通过）

- 状态、验证证据与已知边界只在 [`docs/handoff/status-token-counters.md`](docs/handoff/status-token-counters.md) 维护。

## 代码结构

- `config/paths` — `~/.aaa/` 下的全部路径常量。
- `config/settings` — `config.toml` 键表（`KEYS`）、读写、校验与序列化。
- `config/loader` — `secret.yaml` 的 v2 schema、v1→v2 归一、`ConfigError`、`probe_models`。
- `model/provider` — `Channel` / `ChannelModel` 值对象、`API_CLASSES`、模型构造。
- `model/catalog` — 绑定 settings 的渠道目录：`require` / `scope` / `resolve` / `window` / `build` / `fallbacks`，以及按「声明 > 能力字典 > 默认值」解析窗口、最大输出、单价与能否看图。
- `model/capabilities` — 模型能力字典：随包 models.dev 快照、`/models refresh` 写入的用户缓存、渠道到目录的三跳匹配与差异统计。
- `runtime/agent` — `build_agent`、`tools_for_policy`、记忆与主 Agent 装配。
- `runtime/prompt` 与 `runtime/prompts` — 内置中文指令：基础指令、权限与交互策略块（`<permission_mode>` / `<approval_policy>` / `<sandbox_status>`）与按工具裁剪的工具指引，`SYSTEM.md` / `APPEND_SYSTEM.md` 覆盖；技能索引由 Agno skills 原生注入（三档禁用 `get_skill_script`）。
- `runtime/logging_setup` — 日志落盘、轮转与库大小告警。
- `runtime/delegation*` — [委派](docs/delegation-design.md)的定义注册、发现、单向 `sandbox_mode` 收窄、原生执行和确认保存；不承担主会话。
- `context/params` — 历史轮数、摘要预算与压缩阈值。
- `insight` — 上下文洞察：只读采集十层构成与 token 估算；`/insight` 渲染，机制见 `src/aaa/insight/DESIGN.md`。
- `boundary/policy` — 正交的 `SandboxPolicy` 与 `ApprovalPolicy`、三态判定 `judge`、单次审批覆盖令牌（`approved_overrides`）与工具元数据表；`boundary/dangerous_command` 是危险命令清单；不装配工具。
- `sandbox` — OS 级子进程写隔离模块（macOS Seatbelt、Linux `bwrap`、Windows 显式不支持占位、`_posix.py`）；机制见 `src/aaa/sandbox/DESIGN.md`。
- `tools/assemble` — 统一工具面装配（`build_tools`）；`builtin/{files,processes,powershell,_sandbox_exec,todos,web_search}`。
- `memory` — 外置协议、发现与宿主；应用持有一个外置实例，内置不属于插件。
- `knowledge` — 知识库：内置 Agno `Knowledge`（LanceDB + OpenAI 兼容嵌入端点，索引按嵌入模型分目录）与外置检索协议（`search(SearchQuery)`）；只做主动检索，没有轮前注入。
- `../miniviking` — 随 aaa 分发的外置记忆引擎（独立包）：文件树事实源、SQLite 派生索引、LLM 蒸馏与持久任务队列；经 `aaa.memory_engines` 入口点接入，机制见 `src/miniviking/DESIGN.md`。
- `usage` — 读 Agno metrics，写独立 `usage.db` 账本。
- `sessions/query`、`sessions/index`、`sessions/fork` 与 `sessions/goals` — 会话查询、标题、目录→会话索引、会话分叉与目标契约持久化（`aaa_session_goal` 表）。
- `todo_contract` — TODO 条目契约，tools 与 CLI 共用。
- `plugins` — 命令模板、协作模式、技能、MCP 插件的发现与启停（`discover_modes`、`CollaborationModeSpec`、`create_plugin(kind="mode")`）；技能包由技能根的分组目录投射（`PACK.md` 描述、`.disabled` 停用）。
- `cli/{args,app,state,run,ui,completer,commands,controller,render,renderers,images,plan,goal,report,settings_view,usage_stats,git_status,banner,key_input,tool_details}` — 入口、调度、渲染（Markdown、终端图片、外部渲染器）、输入适配、设置视图、工具详情、事件与斜杠命令；`cli/plan.py` 承担按标签名参数化的标签扫描核心与 `<proposed_plan>` 解析，`cli/goal.py` 承担目标判定器调用、护栏、续跑指令与状态摘要，`cli/commands/goal.py` 承担 `/goal` 设定与状态面板。
- `cli/picker` — 自建选择器与单行输入：`❯` 强调色选中、无底色、输入筛选、Esc 逐级返回。
- `cli/animations` — 默认 `default`，可选写轮眼 `sharingan` 和空岛 `skyblock`。空岛图案为 38×9，字母与岛基、岛基与版本号之间各空一行，最小终端 39×12。

依赖单向：`cli → runtime/model/boundary/sandbox/config/context/sessions/usage/memory/knowledge`；`runtime → model/boundary/sandbox/config/context/tools/memory/knowledge`；`tools → sandbox/boundary`；`sandbox → boundary`；`sessions → model/config`；`usage → config/model`；`config → model/boundary`；`memory / knowledge → config.paths`；下层不 import CLI。`miniviking` 只 import `aaa.memory` 的公开协议，`aaa` 核心不 import `miniviking`。

## 关键约定

- **配置两分**：`secret.yaml` 只放渠道、密钥与默认模型；`config.toml` 放其余全部可调项。用户不手改，经 `/config` 修改，程序校验后全量写回。
- **生效方式**：`runtime` 当场重建 Agent；`immediate` 下次使用生效；`restart` 下次启动生效。非法值拒绝并保持原值；文件中的非法值回落默认并告警。
- **记忆**：内置、外置、关闭互斥。外置只接收独立数据目录，自管配置、模型与存储；启动失败以关闭运行。重建主 Agent 不切来源、不重建外置实例。随包引擎 `miniviking` 走同一外置契约：默认继承 aaa 默认模型做后台蒸馏，模型不可用退化为机械摘要；数据在 `~/.aaa/memory/miniviking/`。
- **记忆查看与切换**：`/memory` 空闲时显示当前记忆引擎并弹出切换菜单；`/memory engine [引擎]` 直达切换（未知引擎拒绝）。运行中只显示状态；关闭时不读旧数据。切换只保存，下次启动生效。
- **知识库**：`/knowledge` 查看来源并切换（`off` / `builtin` / `external:<id>`），重启生效，默认关闭。检索只由模型主动调用 `search_knowledge_base` 触发，说明块并入系统提示词、`add_knowledge_to_context` 关闭；内置缺嵌入端点时启动即关闭并提示。`/knowledge add <路径>` 入库：确认一次后交给当前引擎——内置走 Agno 原生 `insert`，外置转给插件的 `insert`。外置引擎必须实现 `search` 与 `insert`（可选 `close`），切块、嵌入与去重自管。存储后端可切换：用户目录 `~/.aaa/knowledge_stores/<id>.py` 或入口点 `aaa.knowledge_stores`，插件直接实现 Agno `VectorDb`，经 `knowledge.vector_db` 选择，重启生效。
- **用量账本**：`/usage` 读 `usage.db`；账本从终态 run 增量生成，按 `(渠道, 模型)` 计价，金额入账时冻结。会话分叉复制来的轮次不重复入账。
- **后台任务**：job 状态只在进程内，有界缓冲；进程退出时 `atexit` 杀掉未结束进程组。
- **工具与权限**：三模式暴露统一工具面，`boundary` 声明正交的 `SandboxPolicy` 与 `ApprovalPolicy` 并给出三态判定 `judge`，`tools.assemble` 按统一面装配，命令走 `sandbox` 写隔离、文件工具进程内校验；`update_user_memory` 由 Agno 内部注册，不受权限模式约束。
- **模型/执行体**：模型身份是 `(provider, model_id)`；换模型、权限模式、交互偏好或运行相关配置会重建主 Agent，不改变当前会话 id。
- **会话恢复**：`-c` 续接当前目录最近的 Agent 会话——先查库内目录索引，索引命中非 Agent 记录时跳过，按 `metadata.cwd` 回落到该目录最近的 Agent 会话；`-r` 按完整 id 或前缀匹配 Agent 会话；`/session` 列出并按更新时间切换 Agent 会话。旧库中已有的 Team 记录不再列出、不可续接，不迁移也不删除。
- **审批**：`boundary` 声明 `SandboxPolicy`、`ApprovalPolicy`、三态 `judge` 与单次覆盖令牌，`cli` 在暂停处判定并询问、发放一次性覆盖令牌与非交互拒绝。越界写、危险命令、提权、降级命令与 `ALWAYS_ASK_TOOLS` 每次都问，不进「本会话总是允许」缓存；切模式或切偏好会清空会话审批缓存。
- **取消与续跑**：取消事件不等于完成，不伪造 `cancelled` 终态；非交互 JSON 不新增字段、退出码 130；取消失败要可见且不算取消；`continue_run` 保留 run id、事件 id 与 channel；审批前或审批中被取消都不续跑。
- **历史**：Agno 原生历史是唯一回放来源；不提供清空上下文的命令，不伪造运行成功或自建回放层。
- **会话分叉**：`/fork` 回到某一轮之前——当前会话整份复制成新会话，副本只保留目标轮次之前的轮次，原会话不动；同一会话内不做树状导航。
- **插话与打断**：运行中 Enter = 温和插话——登记「停止后发送」后等工具边界（当前工具结束或新工具发起时）才请求原生取消，取消终态确认后带现场发出；Esc = 立即打断，温和插话挂起时 Esc 升级为立即；Alt+Enter = 排队（FIFO，轮间自动派发；`ESC`+CR 由 prompt_toolkit 原生解析为 `escape`+`enter`，扩展键终端的 `ESC[27;3;13~` 还原为同键序）。Agno 3.1.12 无轮内消息注入挂点，真 steer 待上游装配点。
- **非交互**：强制落 `ApprovalPolicy=never`——沙箱边界内的合法操作直接执行，需要审批的越界写、危险命令、提权、未声明只读外部工具与无沙箱降级命令拒绝该次调用并把理由回填模型，本轮继续（不中止、不产生 130）。
- **`@文件`**：消息里的 `@路径` 在发送时附加内容——图片走图片通道，文本以 `<file>` 块拼进消息（10 万字符截断）；目录与读不了的路径保留原文并提示，补全逻辑不变。
- **协作模式与 `$` 调用**：协作模式是交互主会话的内存运行态，与权限轴、交互偏好轴、工具面正交；切换重建执行体同步 `<collaboration_mode>` 提示词、不改会话 id。`/<id>` toggle、带正文直发，`/default` 回默认，`Shift+Tab` 按 `(order, id)` 循环，运行中拒绝。`/new`、`/session`、重启、`-c`/`-r` 回 `default`，`/fork` 保留；非交互与委派子代理固定 `default`。`plan` 轮末解析 `<proposed_plan>` 弹四选一面板（优先于排队消息，关闭即失效），不自动写用户仓库。`$<技能名>` 只扫用户原始输入，命中技能把 SKILL.md 正文注入当轮消息尾部，未命中静默保留；机制见 `docs/collaboration-mode-design.md` 与 `docs/extending/collaboration-modes.md`。
- **目标模式（`/goal`）**：会话级完成条件契约，不是协作模式；用户 `/goal [--budget N] [--turns N] <可判定的完成条件>` 设定，`/goal` 无参打开状态面板（继续/暂停/解除）；每轮正常结束由 `tiny` 角色独立判定器（无工具，只看条件、本轮回复与工具记录）给出 `met` / `continue` / `needs_user`，`continue` 时控制器空闲自动续跑，`met` 停止，`needs_user` 暂停且用户回复自动恢复；预算、轮次、连续失败、无进展、plan 模式与 Esc 均按护栏暂停/停止；目标存 `sessions.db` 的 `aaa_session_goal`，切换会话/重启/`-c`/`-r` 恢复为暂停，`/fork` 复制暂停副本，`/new` 不带，删除会话一并删除；仅交互主会话注入 `<condition>` 与规则。机制见 `docs/collaboration-mode-design.md` 第五节。
- **启动动画**：`cli/animations/*.py` 与 `~/.aaa/animations/*.py` 同名覆盖；模块导出 `ANIMATION`（函数即 `frames(ctx)`），宿主 `cli/banner.py` 负责调度与降级；`ui.banner_animation` 切换，下次启动生效。
- **`>` 透传**：交互输入去首尾空白后以半角 `>` 开头即进用户 shell（`$SHELL -c`，Windows 沿用 PowerShell），绕过模型、工具与权限面；输出剥掉终端控制序列与控制字符后流式打印，尾部受 `cli.passthrough_output_max_chars` 截断并以 `<shell_output>` 块随下一条普通消息进上下文（块内不参与 `@`/`$` 展开，闭合标签改写防提前闭合）。裸 `> cd` 成功后由同一个 shell 回报目录并迁会话（`cd -` 由会话记下的 `previous_cwd` 解析），重扫项目级声明式扩展（技能与协作模式走一次合并信任询问），重建执行体；失败回滚。运行、审批或停止中提交一律拒绝，不排队不打断；非交互不拦截。规格见 `docs/plans/passthrough-spec.md`。

## 待定 / 阻塞

- **ChatGPT Plan 技术验证（2026-12-16，暂停，等待账号订阅就绪）**：C1 已完成——本地 mock 确认 Agno `OpenAIResponses` 默认发送 `stream:true`、`store:false`、`developer` 消息、顶层函数工具及 `reasoning`/`include` 字段。真实 SIWC 登录停在 C2：动态注册与浏览器回调成功（回调含 scope `chatgpt.tokens.use.direct`），但 token exchange 返回 `400 invalid_grant`；未保存 token，未调用 `/v1/models` 或 `/v1/responses`。当前账号没有可用的 ChatGPT 订阅套餐；**等 owner 准备好合格订阅账号后再继续 C2-C7，当前不继续验证**；届时可先用已签发 `client_id` 重试授权确认账号资格。
- **订阅限额与 API 余额查看（2026-12-15，后续独立计划）**：单独设计查看所有 ChatGPT 订阅限额与各渠道 API 余额（仅当 API 返回相关参数）的命令；不纳入 `chatgpt-plan` 设计，不修改现有 `/usage`，当前不实施。
- **Windows OS 沙箱（后置专项）**：macOS Seatbelt 与 Linux `bwrap` 已落地；Windows OS 沙箱（Restricted Token + 目录 ACL + MIC）按排期列为独立后置专项，当前显式返回不可用并由外层降级为逐条审批（非交互/子代理硬拒）。
- **隔离强度**：命令与子进程在受限模式下为 OS 内核级文件写隔离（macOS Seatbelt 同时拦截新建尚不存在的 `.git`/`.agents`/`.aws`/`.aaa`；Linux `bwrap` 以 `--ro-bind` 保护已存在的顶层受保护子目录，不为不存在路径在宿主机工作区建占位文件）；内置文件工具在全平台为进程内 `SandboxPolicy` 强校验。读与网络不在 OS 沙箱层拦截。
- **Team 任务依赖（上游）**：Agno 3.1.12 的 `execute_task` 完成后不自动刷新已阻塞的依赖。委派支持 `tasks`；领队在确认前置任务成功后，用 Agno 原生 `update_task_status` 刷新依赖。
- **真实渠道覆盖**：P0 闭环与真实工具已通过 2026-11-24 的真实渠道验收；压缩与归档检索已在 2026-11-25 重跑（P1.7、P1.8 PASS）；内置记忆写入→新会话注入以 2026-11-23 为准，未重跑；miniviking BGE 语义检索真实端到端已通过；外部引擎经真实渠道的召回注入与 `cached_tokens` 上报仍未整体实测。
- **物理终端**：三处均已用 `scripts/terminal-probe.py` 实测。iTerm2：Shift+Enter `ESC[27;2;13~`、Alt+Enter `ESC[27;3;13~`、Ctrl+Enter `ESC[27;5;13~`、Shift+Tab `ESC[Z`，四者互不混淆，owner 另用物理按键确认换行生效。Terminal.app：不支持扩展键——Shift+Enter 与 Enter 同为 CR、Alt+Enter 为 `ESC`+CR、Ctrl+Enter 无任何字节（被终端吞掉），全程无 CSI u / modifyOtherKeys 序列；外部依据为 fsck.com 终端键盘协议综述（2026-02）与仓库两处笔记，反证源 terminfo.dev（2026-10）同页正文与表格自相矛盾，不采信。另在真实 Terminal.app 窗口里读过未改动的环境（2026-11-25）：`TERM_PROGRAM=Apple_Terminal`、`TERM=xterm-256color`、`COLORTERM=truecolor`，`supports_modified_keys()` 判为 False，白名单依据的环境变量名属实。本机 tmux 3.6a（2026-11-25，脚本模拟外层终端向 tmux 客户端写入 `ESC[27;2;13~`）：默认配置下窗格内只收到裸 `CR`；加上 `set -s extended-keys on` 与 `set -as terminal-features "xterm*:extkeys"` 后原样透传。Omarchy 主机（`thinkbook-omarchy`，tmux 3.8，owner 授权的只读检查）：`~/.config/tmux/tmux.conf` 已设 `extended-keys on` 与 `extended-keys-format csi-u`，外层特性只登记 `xterm-kitty:extkeys`；脚本模拟外层 iTerm2 向 tmux 写入 `ESC[27;2;13~` 或 `ESC[13;2u`，窗格内均收到 `ESC[13;2u`，`cli/key_input.py` 认该形式，兼容。外层为 `xterm-kitty` 时 tmux 起不来（远端没有该 terminfo），只影响从 Mac 以 `TERM=xterm-kitty` ssh 过去的场景。代码事实是 `supports_modified_keys` 用白名单（iTerm2/WezTerm/vscode/ghostty/Windows Terminal/tmux），不含 `Apple_Terminal`。aaa 现在在 tmux 内且未开启 `extended-keys` 时启动会提示怎么修（`key_input.tmux_extended_keys_hint`）。已知限制（只说明、不修）：经 ssh 直连远端时终端类型不随 ssh 传递，Shift+Enter 不可用，见 `docs/commands.md`。未覆盖：WezTerm、ghostty、VS Code、Warp、Windows Terminal 本机未安装（或需 Windows）；「iTerm2 + 本机 tmux」未在真机合测。
- **发布**：发版门已就绪并跑通（`scripts/release.py` 人建 tag、手动 dispatch、`environment: release` 审批、草稿 Release、本机 `uv publish` 先 testPyPI 彩排再发正式 PyPI）。已发 v0.1.0、v0.1.1、v0.1.2、v0.1.3；GitHub Release 与 PyPI 渠道可用，包名 `amaterasu-agno-agent`（命令名 `aaa`）。`release` environment 审批人为 owner 且允许自审，可经本机 `gh` 在 API 层代批；CI OIDC 自动发布（Trusted Publishing）留待后续批次。
- **平台**：Windows 已修复并在 GitHub 的 Windows 机器上实测通过（2026-11-25，见「Windows 实测」节）：启动、中文输出、文件与命令工具、后台任务、假模型对话、打包均正常；单测 486 项全过（跳过 15 项均为平台性限制：扩展键开关只在 POSIX 终端、`/bin/echo` 参数传递、shell 假渲染器、符号链接需权限）。界面符号与图标全平台统一，不再回退 ASCII。剩余项见「下一步」。

## 下一步（既有欠账）

沙箱与协作模式两条主线已收口或待验收，本节各项不再被其阻塞。扩展协议五阶段与终端呈现升级（图片协议、可插拔外部渲染器、主题语义 token）均已交付（见「当前验证证据」），其余为既有欠账。

1. 终端键位与全路径：本机可做的都已完成（见「物理终端」条与各验证节）。剩余——
   a. SSH 直连远端时 Shift+Enter 不可用：终端类型（`TERM_PROGRAM`）不随 ssh 传递，远端的 aaa 认不出终端、不开启扩展键；套 tmux 不受影响。owner 2026-11-25 决定：不属于产品问题，只在 `docs/commands.md` 说明，不修。
   b. 「iTerm2 + 本机 tmux」真机组合的 Shift+Enter：两端分别验证过，未在真机合测；本机 `~/.tmux.conf` 未配置，加 `set -s extended-keys on` 与 `set -as terminal-features "xterm*:extkeys"` 后即可试。
   c. WezTerm、ghostty、VS Code、Warp、Windows Terminal：本机未安装或需 Windows，仅凭白名单放行，未真机验证。
2. PyPI Trusted Publishing（CI OIDC 自动发布，机制见 `docs/release.md`）。
3. 外部引擎（miniviking）真实召回与 `cached_tokens` 上报核实。
4. Windows 收尾：`windows` 作业已并入 `ci.yml`，每次 push/PR 在 `windows-latest` 上跑启动、工具、后台任务、假模型对话与打包，失败即变红；测试分支与其独立工作流已删除。剩余——
   a. 真实终端按键（Shift+Enter、`Ctrl-J`、补全菜单）未验证：Windows 走 prompt_toolkit 的 Win32 输入，CI 无法模拟按键。
   b. Windows Terminal / conhost 的界面呈现（统一符号在缺字字体下的样子、状态行宽度）未真机走查。
   c. 子进程输出编码按区域编码解码，与前台一致；若某个外部程序输出与系统代码页不同（例如强制 UTF-8 的老工具），仍可能乱码——需要按程序指定编码时再议。

## 待办方向（owner 2026-11-25 列入）

以下大方向，均未拆解；每项动工前先出方案（边界、契约、验收），不直接实施：

1. 补齐算力模型渠道协议：渠道预置已交付官方三家（openai/anthropic/gemini）+ 国内六家（含 `zhipu-coding-plan`）+ OpenRouter，协议表改惰性加载（见「渠道预置第一批与 GLM 适配」节）；剩余国际站预置、云 IAM、分协议探测，待拆。
2. 增强工具能力：`read_file` 已支持读图（见「模型能力字典与读图」）；其余按真实需求补，清单待定。
3. 完善内置技能：`builtin_skills` 现有 create-agent、create-extension、create-team、create-workflow 四个创建向导，协作模式线已补 grilling、code-review、diagnosing-bugs 三个工程技能；其余按使用场景补齐，范围待拆。
4. 设计对齐产品的语义：产品战略已定稿（纯工程语义），见 [`docs/product-design.md`](docs/product-design.md)（确立「三层叙事隔离」、三步演进路线与 `v0.1.0` 首发 6 条硬门禁：以「四层模型治理与思考强度」为 `v0.1.0` 末条功能线，收口后全面功能冻结，经 GitHub Release + 本机 `testPyPI` 彩排后直接发布正式 `PyPI`；`miniviking` 保留随包构建、默认关闭不纳入首版主推与必测）；可选前置 Router 技术层单列设计与进度记录 [`docs/router-design.md`](docs/router-design.md)（留待第二阶段）。待 `v0.1.0` 发版收口后，再逐条复核对齐架构与模块 `DESIGN.md`。
5. Agent 路径架构与角色体系（owner 2026-12-16 定稿，**已实施**；实施规格见 [`docs/plans/agent-instance-spec.md`](docs/plans/agent-instance-spec.md)）：所有 Agent 统一放在 `~/.aaa/agent/agents/<英文标识>/`，共享角色库在 `~/.aaa/agent/roles/`，`~/.aaa/agent/agents.json` 保存注册表、编号计数与可切换的 Main Agent 指针；初始 Main Agent 为 `Amaterasu[amaterasu]`（身份角色 `default`），`main` 不再作为标识或目录名，`--agent main` 拒绝；列表显示 `Main Agent`/`Agent` 与“身份角色”；`/agents` 支持新建、改显示名、切换身份角色、设为 Main Agent、删除，当前 Main Agent 与当前运行 Agent 不可删除；角色共享库可作身份角色或同 Agent 子代理调用；技能默认只读当前 Agent 自己的 `skills/`；目录隔离仅为状态隔离，不是 OS 沙箱。安装后由新版检查数据，普通启动兜底。确认后只迁移旧根目录的 `secret.yaml`、`config.toml`（重写旧家目录路径）到 `agents/amaterasu/`，其余旧数据全部删除，成功不保留备份；非交互遇到旧布局报错退出。模型类型治理继续使用 `/model types` 与 `chat` 命名。
6. `/team` 与 `/workflow` 命令（owner 2026-12-16 列入，后续单开讨论）：`/team` 管理智能体团队机制，可把当前 Agent 角色编排进团队；`/workflow` 将 Agent 资产、Team 资产与 Workflow 资产有机结合并联动适配。当前不展开讨论与实现。

## 异步委派验证

- 日期与环境：2026-12-02，macOS arm64、项目 `.venv`、Agno 3.1.12；离线模型与临时 SQLite。
- 验证：`PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src:tests .venv/bin/python -W error::ResourceWarning -m unittest test_delegation test_cli_controller test_cli_run_lifecycle test_agent_build test_session_fork test_units.SettingsTest`；同环境执行 `pty_cases.background_delegation_case()`。
- 预期依据：`docs/delegation-design.md` 的调用与执行边界。
- 结果：定向 94 项通过，覆盖同轮领取、等待超时、用户插话、原生并发、非交互 JSON 收尾，以及子任务未到终态时保留已完成结果；PTY 主路径通过，覆盖不等待仍可开始前台轮、终态自动回流、重启可查且不重投。
- 证据：`tests/test_delegation.py`、`tests/test_cli_controller.py`、`tests/pty_cases.py`。
- 独立 QA：[DelegationWaitQa](agent://DelegationWaitQa) 通过；基线 `f7143604ca3bf49ed2f7540d1d87ff0e6a07f0a6`，受验范围 diff 指纹 `f0b6797e4e1c4ed30c5c9ba181254e41806570c628c625b9102ce4e8e0f7f9df`。同轮重复等待未再次拿到已领取结果；PTY 独立验证未领取结果自动续轮，不覆盖已领取结果的 PTY 路径。
- 独立审查：[DelegationDeliveryReview](agent://DelegationDeliveryReview) 审查修复前工作树，指出非交互无限等待风险；现用 `delegation.timeout` 限制收集终态的时间，超时明确交付结果不可用，已完成结果不丢。此修订由上列定向回归和 PTY 验证，未单独重审。
- 未覆盖：本轮未跑真实渠道或 Windows 真机；取消是原生请求，不承诺强停。

## 权限模型（`workspace-write` 的两类拦截语义；已实施，随 dc73c3d 提交）

规格 `docs/permissions-design.md`（owner 2026-11-27 批准）已实施在主树：只拦两类动作——命中危险清单的命令、改动可写范围之外的文件，其余一律放行。可写范围是工作区、`/tmp` 与系统临时目录；工作区顶层的 `.git`、`.agents`、`.aws` 可读，改动需确认。判定在 `boundary.judge`，询问在 `cli`，工具层没有审批通道。`danger-full-access` 不询问：危险命令直接拒绝，本轮继续。子代理沿用同一规则，没有审批通道就直接拒绝。委派批确认（`workspace-write` 每批一次）、概览/详情两档（`cli.confirm_detail`）与 per-file 变更队列保留。`read-only` 不动；OS 级沙箱已转主线，见 `docs/sandbox-design.md`。

- **对外可见的变化**：需要拦截的动作每次都问，只有批准与拒绝，没有「本会话总是允许」，也不进审批缓存；任何模式下拒绝都只废掉该次调用并把理由回填模型，本轮继续，界面留一行「已拒绝」。`--allow-shell` 已删除（owner 2026-11-27），非交互只按判定走。`boundary.command_approval` 配置键、`boundary/danger.py` 与 `cli/diff.py` 已删除；旧配置里的 `boundary.command_approval` 会以「未知配置项已忽略」告警一次，直至下次 `/config` 写回。
- **已知边界**：命令清单是对部分可静态识别动作的预警，不是沙箱；不判断命令写入是否越界，文件工具的排除规则也不约束命令。Windows 的 PowerShell 清单与跨盘路径未在 Windows 实测。
- **依赖**：新增直接依赖 `tree-sitter`、`tree-sitter-bash`（解析 `sh -c` 脚本里的字面命令），`pyproject.toml` 与 `uv.lock` 已同步；提交时锁文件变更需显式确认。
- **脚本解析范围**：实现处理了 `sh`、`bash`、`zsh` 的额外选项与参数写法，范围比规格列出的调用形态更宽；独立 QA 仍发现部分静态脚本结构无法识别。owner 2026-11-27 定：到此为止，不再扩面，剩余强度留给沙箱。
- **已裁决（owner 2026-11-27）**：
  1. 包装器与脚本解析口径：保持现状，不再新增覆盖，也不写边界清单。
  2. `danger-full-access` 的文件工具不再走 Agno `Workspace` 的排除路径——`runtime.tools_for_mode` 把放开根的条件从「仅 `workspace-write`」改为两档都放开，工作区顶层 `.git`、`.agents`、`.aws` 随之可读可写，嵌套同名目录仍排除；环境与密钥类排除在任何档都生效（按 `tools/DESIGN.md`，owner 未要求改动）。
  3. 规则冲突以 Agno 内置规则为准。
  4. `--allow-shell` 删除。
  5. 清理由 owner 自理：worktree 已由 owner 删除，`~/.aaa/backups/merge-20261127` 与 `~/.aaa/logs/delegation/` 保留不动。

## 当前验证证据

### Agent 实例与角色体系（2026-12-16）

- 日期与环境：2026-12-16，macOS arm64，项目 `.venv`（Python 3.13）；离线假模型与临时目录隔离 HOME/实例根。
- 命令或人工步骤：
  1. `uvx --offline ruff check` 本次涉及的源码与 `tests/test_instances_roles.py`
  2. `./tests/run.sh`
  3. `PYTHONPATH=src:tests .venv/bin/python -B -m unittest test_instances_roles test_goal_mode test_model_governance test_delegation test_cli_menu test_collaboration_modes`
  4. `PYTHONPATH=src .venv/bin/python -m aaa --agent <临时实例> --version` 与不存在的 `--agent missing` 启动校验（临时 `AAA_BASE_HOME`）
- 预期依据：`docs/plans/agent-instance-spec.md` 与 `docs/plans/work-mode-spec.md` 对齐后的边界。
- 结果：ruff 全过；全量离线回归 **982 项 OK（skipped=1）**；新增定向测试覆盖实例隔离/编号/进程锁、共享角色库、模型类型更名与旧配置迁移、角色绑定解析与工具收窄、面板列表与新建流程、目标恢复角色兼容性；临时实例启动 `--version` 返回 0，不存在实例返回 2 并提示。角色作为子代理的委派链路离线试跑通过（返回 `qa ok`）。
- 复核修复（2026-12-16）：旧 Agent 导入改为一次性路径账本，删除角色后不会再次自动导入；旧资产 `sandbox_mode` 作为主身份权限上限，启动/切换会话取更严模式，权限面板拒绝放宽；真实 PTY 走查通过 `/agents` 运行态颜色与完整状态行、`n` 新建、`/roles` 列表面板、`n/e/d` 快捷键及删除二次确认；选择器无描述列时允许标签使用完整宽度。
- 证据位置：`tests/test_instances_roles.py`、`src/aaa/config/instances.py`、`src/aaa/roles.py`、`src/aaa/runtime/roles.py`、`src/aaa/boundary/policy.py`、`src/aaa/cli/commands/{agents,roles}.py`、`src/aaa/cli/picker.py`。
- 未覆盖风险：真实渠道下的角色委派与技能自动加载未跑；旧版 `[model_roles]` 仅用单元测试验证迁移；`/team`、`/workflow` 按既定计划后续单开。


### Agent 路径架构改造（2026-12-16）

- 升级交接验证（2026-12-16，macOS、项目 `.venv`）：`./tests/run.sh` 全量离线回归 **994 项 OK（skipped=1）**；`test_cli_update` 20 项 OK；`ruff` 通过。临时隔离目录下真实 PTY 验证：`aaa update` 与 `install.sh` 安装后由新版 `--post-install` 检查，确认后迁移成功，取消/中断/无终端返回非零且旧数据不动；`--post-install` 重试与清理失败续清、中断恢复均有定向测试；未执行真实升级或改动本机数据。证据：`tests/test_cli_update.py`、`tests/test_instances_roles.py`、`src/aaa/cli/{update,app,args}.py`、`src/aaa/config/migration.py`、`scripts/install.{sh,ps1}`。

- 日期与环境：2026-12-16，macOS arm64，项目 `.venv`（Python 3.13）；迁移测试使用临时家目录与真实 PTY，未改动本机旧数据。
- 命令或人工步骤：
  1. `PYTHONPATH=src:tests .venv/bin/python -B -m unittest test_instances_roles`
  2. `./tests/run.sh`
  3. `uvx --offline ruff check src/aaa tests/test_instances_roles.py tests/test_cli_run_lifecycle.py tests/test_model_governance.py tests/test_project_extensions.py`
  4. 临时 `AAA_BASE_HOME` 下验证：`--version` 不创建目录、`--agent main --version` 退出 2、无配置新布局初始化、旧布局非交互启动退出 2、真实 PTY 交互确认迁移后旧根目录只剩 `agent/`。
- 预期依据：`docs/plans/agent-instance-spec.md` 当前布局、Main Agent 指针与旧数据迁移约定。
- 结果：全量离线回归 **987 项 OK（skipped=1）**；核心 `test_instances_roles` 18 项 OK；ruff 全过；新布局、Main Agent 切换、旧标识拒绝、旧布局确认迁移/失败回滚与配置路径改写均通过。
- 证据位置：`src/aaa/config/paths.py`、`src/aaa/config/instances.py`、`src/aaa/config/migration.py`、`src/aaa/cli/commands/agents.py`、`tests/test_instances_roles.py`。
- 未覆盖风险：真实旧用户数据迁移未在本机执行（按确认流程保留给用户首次启动）；真实渠道角色技能加载、`/team`、`/workflow` 按既定计划后续处理。

### DeepSeek 渠道真实调用（2026-12-16）

- 日期与环境：2026-12-16，macOS arm64，项目 `.venv`（Python 3.13）；隔离临时 HOME，只复制本机 `~/.aaa/secret.yaml` 的 `deepseek` 渠道配置，不读取或打印 Key，不改现有配置。
- 命令或人工步骤：
  1. 真实对话：`python -m aaa --mode json "只回复两个字：正常"`
  2. 真实工具闭环：`python -m aaa --mode json --permission read-only --approval never "请读取当前目录下的 ping.txt 文件，并只输出文件里的内容，不要添加解释。"`（临时工作目录放置 `ping.txt`，内容 `DEEPSEEK_TOOL_OK`）
- 预期依据：DeepSeek 预置 `api=deepseek`、`base_url=https://api.deepseek.com` 可完成主对话与工具调用闭环。
- 结果：两次退出码均 0；对话返回 `正常`（tokens 6759，0.543s）；工具调用触发 `read_file` 并返回 `DEEPSEEK_TOOL_OK`（tokens 13625，0.817s）；输出已脱敏，无 Key 泄漏。
- 证据位置：本轮隔离环境真实调用输出（临时目录已清理，未落盘）。
- 未覆盖风险：未走 `/provide` 交互向导创建渠道，未测试 `deepseek-v4-pro` 模型与本渠道的模型探查/刷新路径。

### Windows 安装脚本（2026-12-15，待下次发版）

- 日期与环境：2026-12-15，macOS arm64，项目 `.venv` Python 3.13，本机 PowerShell 7.7.1（`pwsh`）；隔离 `UV_TOOL_DIR` / `UV_TOOL_BIN_DIR`。
- 命令或人工步骤：`pwsh` 语法解析；`install.ps1 -Help`；失败路径（缺失 wheel、未知镜像、错误 SHA256SUMS）；`-Wheel dist/amaterasu_agno_agent-0.1.3-py3-none-any.whl` 安装；`-Version v0.1.3` 与无参数（解析 latest tag）从 GitHub Release 下载校验；`Invoke-Expression (Get-Content -Raw scripts/install.ps1)` 验证 `irm | iex` 入口；stub `uv` 验证 `-Mirror cn` 阿里失败后回退清华；`python -m unittest test_cli_update test_cli_run_lifecycle`；`./tests/run.sh`；`uvx --offline ruff check`；YAML `yaml.safe_load`。
- 预期依据：`docs/release.md` 用户侧不变量、`scripts/install.sh` 行为、`src/aaa/cli/DESIGN.md` 的 `aaa update` 契约。
- 结果：语法解析 0 错误，`-Help` 退出 0；缺失 wheel/未知镜像/错误校验和均退出 1；`-Wheel` 在隔离环境安装成功并输出 `aaa 0.1.3`；`-Version v0.1.3` 与 latest 路径均下载并校验成功；`irm | iex` 入口成功；`-Mirror cn` 回退序列为 aliyun -> tuna；相关 49 项测试、全量 968 项回归（skip 1）、ruff 均通过。
- 未覆盖风险：本机无 Windows，`install.cmd` 与 Windows PowerShell 5.1 未实机执行；`release.yml` 的 `windows-latest` 安装冒烟与草稿资产上传待下次发版实际运行。
- 证据位置：`scripts/install.ps1`、`scripts/install.cmd`、`.github/workflows/release.yml`、`scripts/release.py`、`src/aaa/cli/update.py`、`tests/test_cli_update.py` 及本轮命令输出（本文件变更未提交、未推送）。

### 写轮眼启动动画（2026-12-15）

- 环境：macOS arm64、项目 `.venv`、真彩 PTY。按 `src/aaa/cli/DESIGN.md` 的写轮眼布局与动效验收。
- `PYTHONPATH=src:tests .venv/bin/python -B -m unittest test_cli_banner` 隔离 HOME 运行 17 项通过；`uvx --offline ruff check src/aaa/cli/animations/sharingan.py tests/test_cli_banner.py` 通过。
- `PYTHONPATH=src .venv/bin/python -B -m aaa.cli.banner` 读取当前配置，80×24 正常播放；`--duration 0` 在 100×24 显示终帧、57×17 退为标题。三色字标经真彩与 256 色终端抓帧核对（雷电 / 黑炎 / 火遁三个字母在低色模式仍可辨识），扫光峰值依次落在三个字母。2026-12-15 针对 28×28 小尺寸重绘三态几何并重建 48 帧（单向旋转无倒转，终帧与静态图一致），优化前版本存档于 `~/.aaa/backups/sharingan-20261215-before-opt/`（`sharingan.py`  SHA-256 `d6a3a1ab…`）；优化版真彩 PTY 终帧与内置帧逐色点一致，256 色仍可辨识。证据：`tests/test_cli_banner.py`、本轮 PTY 与样稿比对输出。未启动完整模型会话，未测 Windows 真机。

### `/usage` 五页用量面板（2026-12-14）

- 环境：macOS arm64，项目 `.venv`，隔离 HOME、临时 SQLite 用量账本、prompt_toolkit PTY。依据 `docs/commands.md` 用量与花费、`src/aaa/cli/DESIGN.md` 用量面板。
- 命令：`PYTHONPATH=src:tests AGNO_TELEMETRY=false .venv/bin/python -B -m unittest test_units.UsageTest test_cli_menu test_cli_run_lifecycle test_insight`，90 项通过；`uvx --offline ruff check` 本次涉及的 10 个 Python 文件通过。
- 主路径：90 条临时账本记录，110×38 终端打开今天、右切四页、缩至 24 列核对累计页、左切、滚动、Esc 关闭。五页可见，跨度与活跃日完整。另验证纽约夏令时切换日、10 个模型跨页颜色、5 套主题与旧记录缺少计费输入。未覆盖 Windows 真机与真实大账本。
- 证据：`tests/test_units.py` 的 `UsageTest`、`tests/test_cli_menu.py` 与本轮 PTY 输出，受验文件指纹 `d9d9caea0401adb6e46523d88e8765468a0a99f5dd13deea0bbb75b275b2affc`。

### `>` 透传命令（2026-12-14）

- 日期与环境：2026-12-14，macOS arm64，项目 `.venv`（Python 3.13，Agno 3.1.12）；离线假模型与真实带控制终端 PTY；全量回归中 Agno telemetry 有对外 POST（套件既有行为），未调用模型渠道。
- 命令或人工步骤：
  1. `uvx --offline ruff check src/aaa/cli/commands/passthrough.py src/aaa/cli/commands/dispatch.py src/aaa/cli/app.py src/aaa/cli/state.py src/aaa/boundary/dangerous_command.py tests/test_passthrough.py tests/pty_cases.py`
  2. `PYTHONPATH=src:tests TZ=UTC LC_ALL=C LANG=C .venv/bin/python -W error::ResourceWarning -m unittest test_passthrough`
  3. 受影响的既有测试（`test_cli_settings` 等 13 个模块）与 `./tests/run.sh`
  4. `PYTHONPATH=src:tests .venv/bin/python -c "import pty_cases; pty_cases.passthrough_case(print)"`
  5. 独立 QA（`PassthroughQaFinal`）、独立安全复审（`PassthroughSecurityFinal`）、独立代码复审（`PassthroughReviewFinal`），覆盖受验版本 `main` @ `c5e586a` + 12 文件指纹 `ac498df4292ae3e0c0da9ff18c68ac73154c12e37b4a612560c84ce484893027`；复审后仅调整两条测试与一条文档行，无生产代码改动，随后复跑 ruff、44 项单测与 PTY P2.17
- 预期依据：`docs/plans/passthrough-spec.md` 第六节验证清单。
- 结果：
  - 受验文件 ruff 0 告警（全仓 `tests/test_units.py` 有 1 处他人改动带来的导入排序告警，未动）。
  - `test_passthrough` 44 项 OK；受影响既有测试 422 项 OK；`./tests/run.sh` 968 项 OK（skipped=1）。
  - PTY P2.17（read-only + hitl，含 0.6 秒间隔的分次 Alt+Enter、Ctrl-C 杀整组、权限面绕过、cd 迁移）PASS。
  - 独立 QA 通过（无阻塞，八条增量全过，回归数字一致）；独立安全复审 N1–N5 全部关闭（无阻塞）；独立代码复审提出的 Linux dash 文案断言、PTY 分次间隔与 `--trust-repo` 文档措辞已处理并复跑通过。
- 证据位置：`tests/test_passthrough.py`、`tests/pty_cases.py`（`passthrough_case` / P2.17）、`docs/plans/passthrough-spec.md`、`src/aaa/cli/DESIGN.md`、`docs/commands.md`。
- 未覆盖风险：Windows 真机与 PowerShell 路径、Ubuntu dash 实机运行（依赖 CI）、全屏交互程序与读键盘命令；其余已知边界见 `docs/plans/passthrough-spec.md` 第二节。

### 目标模式 v2（2026-12-15）

- 日期与环境：2026-12-15，macOS arm64，项目 `.venv`（Python 3.13）；离线假模型与同目录 PTY；另跑 1 次真实渠道。
- 命令或人工步骤：
  1. `uvx --offline ruff check src tests scripts`
  2. `PYTHONPATH=src:tests ./.venv/bin/python -W error::ResourceWarning -m unittest discover -s tests -p 'test_goal_mode.py'`
  3. `./tests/run.sh`
  4. `./.venv/bin/python tests/e2e.py --pty --only P2.16`
  5. 独立 QA：首轮 `GoalQa`，修复后复验 `GoalQaRecheck`
  6. 真实渠道：临时 HOME（`config.toml` 副本 + 指向真实 `secret.yaml` 的符号链接）与临时仓库，`--permission workspace-write`，PTY 驱动真实 `python -m aaa`；输入 `/goal --budget 80000 --turns 3 在当前目录创建 answer.txt，内容为 42，并读取确认内容确实是 42`（main 角色 `zhipu-coding-plan/glm-5.3-flash(high)`，判定器走 `tiny` 角色）；临时脚本与临时目录已删除
- 预期依据：`docs/collaboration-mode-design.md` 第五节与 owner 2026-12-15 认可的七条取舍。
- 结果：ruff 全过；`test_goal_mode` 38 项 OK；`./tests/run.sh` 967 项 OK（skipped=1）；PTY P2.16 PASS（设定目标注入、needs_user 暂停与角标、用户回复恢复、continue 自动续跑、met 停止、`/goal` 面板解除、提示词撤掉目标）；QA 首轮 6 项缺陷修复后复验 pass；真实渠道一次通过——13.6 秒判定达成（35k/80k tokens，1/3 轮），`write_file` 与 `read_file` 的工具输出被判定器采信并输出可解析 JSON（`met`），`answer.txt` 内容为 `42`。
- 证据位置：`tests/test_goal_mode.py`、`tests/pty_cases.py`（`goal_case`）、`tests/e2e.py`（P2.16 注册）、`docs/collaboration-mode-design.md` 第五节（含 5.4 已知限制与复检触发条件）、`src/aaa/sessions/goals.py`、`src/aaa/cli/goal.py`、`src/aaa/cli/commands/goal.py`。
- 未覆盖/残余风险：真实模型只验证过一次正向 `met` 路径，`needs_user`、`continue` 自动续跑、伪证据拒判、判定器超时或坏 JSON 重试均未用真实模型覆盖；判定器只使用 `tiny` 角色 primary、不消费其 fallbacks；后台委派唤醒轮会计入目标轮次与判定；`/redo` 与 `/edit` 不推进目标；判定器调用用量不计入预算；连续失败达到上限与预算同时耗尽时先报失败原因；极短同时间戳同条件替换目标的竞态保护未覆盖。

### v0.1.2 发版（2026-12-11）

- 日期与环境：tag 与 CI 构建 2026-12-10，PyPI 发布与安装验证 2026-12-11；macOS arm64，`dc14f5f`；GitHub Actions run 48583701388 + 本机 `uv publish`。
- 命令或人工步骤：`python3 scripts/release.py tag v0.1.2` → `gh workflow run release.yml -f tag=v0.1.2 -f confirm=RELEASE` → `pending_deployments` API 批准 → `python3 scripts/release.py verify v0.1.2` → `uv publish`（先 testPyPI 彩排、后正式 PyPI，token 取自 `~/.secrets/`）→ `uv tool install amaterasu-agno-agent==0.1.2 --force --refresh` → `gh release edit v0.1.2 --draft=false --latest`。另在 Windows ARM64 虚拟机人工冒烟：GitHub 下载源码 ZIP + x64 Python，走启动、中文配置向导、对话、`/exit` 与若干命令。
- 预期依据：`docs/release.md` 发布流程与 `.aaa/skills/release/SKILL.md`。
- 结果：888 项离线回归 OK（skip 1）；CI preflight/build/smoke（ubuntu+macOS）/draft-release 全绿——ubuntu 冒烟首跑因 GitHub 504 平台抖动失败，重跑失败作业通过；本地哈希与 `SHA256SUMS` 一致、资产 4 件齐全；testPyPI 与 PyPI 上传成功；PyPI 安装验证 `aaa 0.1.2`；GitHub Release 已发布（非草稿）。Windows 冒烟通过。
- 证据位置：<https://github.com/LMQH/aaa/releases/tag/v0.1.2>、Actions run 48583701388。
- 未覆盖风险与发现：Windows ARM64 需 x64 Python——`tiktoken==0.14.0` 无 win_arm64 wheel，原生 ARM64 解释器触发源码编译且无 Rust 即失败，下版发说明应补一行；PyPI 的 JSON/simple 索引有分钟级缓存滞后，上传成功后立即查询可能看不到新版本；Windows 真实终端按键仍未测（既有欠账）。

### 拒绝审批只废该次调用（2026-12-10）

- 日期与环境：2026-12-10，macOS arm64，项目 `.venv`（Python 3.13，Agno 3.1.12）；离线假模型。
- 命令或人工步骤：
  1. `uvx --offline ruff check src/aaa/cli/run.py tests/test_units.py tests/test_sandbox_integration.py tests/test_cli_permissions.py tests/pty_cases.py`
  2. `PYTHONPATH=src:tests .venv/bin/python -B -W error::ResourceWarning -m unittest tests.test_units tests.test_cli_permissions tests.test_sandbox_integration tests.test_cli_controller tests.test_cli_run_lifecycle tests.test_cli_menu tests.test_cli_settings`
  3. `./tests/run.sh`
  4. `.venv/bin/python tests/e2e.py --pty --only P2.11`
- 预期依据：`src/aaa/cli/DESIGN.md` 审批段与 `docs/architecture.md` 退出码表——拒绝是工具结果，不是进程结论。
- 结果：ruff 全过；定向 213 项通过；离线全量 866 项通过（跳过 1）。交互拒绝不再取消整轮，同批剩余要求继续逐条询问，`rejected` 事件每次拒绝一条。
- 证据位置：`src/aaa/cli/run.py`、`tests/test_units.py`、`tests/test_sandbox_integration.py`、`tests/test_cli_permissions.py`、`tests/pty_cases.py`、`docs/architecture.md`、`docs/commands.md`、`src/aaa/cli/DESIGN.md`。
- 未覆盖风险：TUI 的「已拒绝」渲染分支只由单测的事件记录覆盖，未在真实终端走查；PTY 用例 P2.11 因 `catalog.py:300` 的 `build(..., thinking=...)` 与 `tests/pty_cases.py` 的 `Catalog.build` 夹具签名不一致而未能启动（既有问题，见本文件 2026-12-10 启动状态块）。

### 全权限 + 永不询问不再放行危险命令（2026-12-10）

- 日期与环境：2026-12-10，macOS arm64，项目 `.venv`（Python 3.13，Agno 3.1.12）；离线假模型。
- 命令或人工步骤：
  1. `uvx --offline ruff check src/aaa/boundary/policy.py src/aaa/cli/run.py src/aaa/cli/commands/permissions.py tests/test_cli_permissions.py tests/test_units.py`
  2. `PYTHONPATH=src:tests .venv/bin/python -B -W error::ResourceWarning -m unittest tests.test_cli_permissions tests.test_units tests.test_sandbox_integration tests.test_cli_run_lifecycle tests.test_cli_controller tests.test_cli_menu tests.test_cli_settings`
  3. `./tests/run.sh`
- 预期依据：`src/aaa/boundary/DESIGN.md` 铁律「静默绝不扩权」；`docs/permissions-design.md`「`danger-full-access`：`rm` 带 force 同样禁止，直接拒绝、不询问」。
- 变更：`judge` 删除「交互主会话 + `danger-full-access` + `never` 放行危险命令」分支与 `interactive` 参数，危险命令在全模式统一按交互偏好轴判定（`never` 拒绝并回填，`on-request`/`hitl` 询问）；`/permissions` 切到全权限 + 永不询问时不再输出「命令将直接放行」。
- 结果：ruff 全过；定向 213 项通过；离线全量 866 项通过（跳过 1）。`test_units` 两处改为断言该组合下拒绝理由回填模型、本轮不中止（`aborted` 为假）。
- 证据位置：`src/aaa/boundary/policy.py`、`src/aaa/cli/run.py`、`src/aaa/cli/commands/permissions.py`、`tests/test_cli_permissions.py`、`tests/test_units.py`、`docs/sandbox-design.md`、`src/aaa/boundary/DESIGN.md`。
- 未覆盖风险：未用真实终端走查该组合下被拒后的界面呈现；未跑真实渠道 e2e。

### 非交互拒绝回填、不再中止（2026-12-10）

- 日期与环境：2026-12-10，macOS arm64，项目 `.venv`（Python 3.13，Agno 3.1.12）；离线假模型 + 真实渠道 e2e。
- 命令或人工步骤：
  1. `uvx --offline ruff check src/aaa/cli/run.py tests/test_sandbox_integration.py tests/test_cli_permissions.py tests/e2e.py`
  2. `PYTHONPATH=src:tests .venv/bin/python -W error::ResourceWarning -m unittest tests.test_sandbox_integration tests.test_cli_permissions tests.test_units tests.test_cli_run_lifecycle tests.test_cli_controller`
  3. `./tests/run.sh`
  4. `.venv/bin/python tests/e2e.py --suite p0 --only P0.3`
- 预期依据：`src/aaa/cli/DESIGN.md` 六「非交互无法询问」与 `docs/architecture.md` 退出码表——拒绝是工具结果，不是进程结论。
- 结果：ruff 全过；定向 167 项通过；离线全量 865 项通过（跳过 1）；e2e P0.3 真实渠道 PASS——`rm -f` 被拒、文件未动、日志含带工具名的拒绝记录、退出码 0。`test_sandbox_integration` 的非交互降级用例现断言拒绝后模型继续（下一次模型输出 `never-reached` 到达），`aborted`/`cancelled` 均为假。
- 证据位置：`src/aaa/cli/run.py`（`approve_requirements`）、`tests/test_sandbox_integration.py`、`tests/test_cli_permissions.py`、`tests/e2e.py`、`tests/README.md`。
- 未覆盖风险：真实渠道只跑 P0.3 一条，未在 Harbor 适配器下复测；交互模式下用户拒绝仍中止本轮（由 `test_units` 的拒绝类用例覆盖）。

### 启动状态块（2026-12-10）

- 日期与环境：2026-12-10，macOS arm64，项目 `.venv`（Python 3.13，Agno 3.1.12）；离线假模型 + 真实 PTY。
- 命令或人工步骤：
  1. `uvx --offline ruff check src/aaa/cli/state.py src/aaa/cli/app.py src/aaa/config/settings.py tests/test_extensions.py`
  2. `PYTHONPATH=src:tests .venv/bin/python -B -W error::ResourceWarning -m unittest tests.test_extensions tests.test_cli_run_lifecycle tests.test_cli_render tests.test_cli_settings tests.test_cli_menu tests.test_cli_banner`
  3. PTY 启动真实 CLI（临时 `HOME` + 离线渠道 + 假模型），分别跑 `ui.startup_info=true/false` 与 `ui.banner_enabled=true/false`
- 预期依据：`src/aaa/cli/DESIGN.md`「启动状态块」与设置表 `ui.startup_info`。
- 结果：ruff 全过；定向 **163 项通过**（33 + 56 + 74，零 `ResourceWarning`）。PTY 实测横幅之后输出：空行、`记忆（memory）：未启用`、`技能（skills）：7`、`工具（tools）：13`、`插件（plugins）：0`、`输入 /help 查看命令。`；无 MCP 扩展时 `MCP：` 行整行不出现；`ui.startup_info=false` 时只剩 `输入 /help 查看命令。`；横幅关闭与否不影响状态块。
- 证据位置：`src/aaa/cli/state.py`（`startup_lines`、`project_note` 去句）、`src/aaa/cli/app.py`、`src/aaa/config/settings.py`、`tests/test_extensions.py`、`src/aaa/cli/DESIGN.md`。
- 未覆盖风险：`MCP：<名> 已连接` 未用真实 MCP 服务器走查，仅由单测覆盖格式化；e2e `P2.14` 在本次运行中因 `tests/pty_cases.py` 的 `Catalog.build` 夹具不接受 `thinking=` 关键字而报 `TypeError`，属既有夹具与当前 `build` 签名不一致，未改动。

### `aaa update` 升级子命令（2026-12-10）

- 日期与环境：2026-12-10，macOS arm64，项目 `.venv`（Python 3.13，Agno 3.1.12）；离线单测 + 真机 uv tool 实装副本冒烟。
- 命令或人工步骤：
  1. `uvx --offline ruff check src tests scripts`
  2. `PYTHONPATH=src:tests .venv/bin/python -W error::ResourceWarning -m unittest tests.test_cli_update -v`
  3. `./tests/run.sh`
  4. `PYTHONPATH=src .venv/bin/python -m aaa update`：真机 uv + 本机按包名 receipt，走真实 `uv tool upgrade`；PyPI 最新即已装 0.1.1，预期空操作报「已是最新」。
  5. 行为佐证：隔离 `UV_TOOL_DIR` 内 `uv tool install <wheel URL>` 后 `uv tool upgrade` 报 `Nothing to upgrade`（退出码 0）——URL 安装源不能盲走 upgrade，必须按 receipt 分派；另实测环境目录 mtime 变更后 importlib `version()` 立即读到新值，升级前后版本报告可信。
- 预期依据：`src/aaa/cli/DESIGN.md`「持久化与非交互」`aaa update` 条目与 `docs/commands.md` 启动参数。
- 结果：ruff 全过；`test_cli_update` 15/15（首词解析、receipt name/url/缺失三分派、uv 升级三态报告、安装脚本下载执行/下载失败/脚本失败）；全量 `./tests/run.sh` **849 项通过（skip 1，0 失败）**；真机冒烟输出 `✔ 已是最新版本 0.0.0+dev。`（源码运行无发行元数据回落开发版本号），退出码 0。
- 证据位置：`src/aaa/cli/update.py`、`src/aaa/cli/args.py`、`src/aaa/cli/app.py`、`tests/test_cli_update.py`。
- 未覆盖风险：install.sh 重跑路径未真机端到端执行（会真实改装本机副本，仅以隔离 uv 实测佐证来源分派的必要性）；Windows receipt=URL 的提示分支未真机验证；`uv` 不在 PATH 时的安装脚本自举路径未触发。

**安装脚本测试的平台覆盖**

- 日期与环境：2026-12-10，macOS arm64、项目 `.venv`；Windows 条件在本机模拟。
- 验证步骤：`uvx --offline ruff check tests/test_cli_update.py`；`PYTHONPATH=src:tests .venv/bin/python -B -W error::ResourceWarning -m unittest test_cli_update`；另在 `os.name="nt"` 下重载测试模块，再运行同一组用例。
- 预期依据：安装脚本仅支持 POSIX；Windows 提示手动升级并返回 `2`，不下载脚本。
- 结果：Ruff 通过；本机 16 项通过；模拟 Windows 13 项通过、3 项按平台跳过。
- 证据位置：`tests/test_cli_update.py`；原失败见 [Windows CI](https://github.com/LMQH/aaa/actions/runs/48379674683) 的 `windows-logs/unit.txt`。
- 未覆盖：本机模拟不替代 Windows CI。

### `/insight` 外置记忆闭包崩溃修复与单段降级（2026-12-10）

- 日期与环境：2026-12-10，macOS arm64，项目 `.venv`（Python 3.13，Agno 3.1.12）；离线单测。
- 命令或人工步骤：
  1. `PYTHONPATH=src:tests .venv/bin/python -W error::ResourceWarning -m unittest tests.test_insight -v`
  2. `uvx --offline ruff check src tests scripts`
  3. `./tests/run.sh`
- 预期依据：`src/aaa/insight/DESIGN.md` 分段口径（基础提示词行）。
- 结果：线上故障为外置记忆开启时 `/insight` 报 `'function' object has no attribute 'encode'`——`MemoryHost.instructions` 返回每轮渲染闭包，采集侧按字符串 `.encode` 崩溃（traceback 见 `~/.aaa/logs/aaa.log` 2026-12-10 02:16/02:17）。修复后：闭包以空上下文取静态正文并注明「召回块未计入」；`count_segment` 单段失败降级为 0 并记脚注告警，兑现「任何一段失败只影响该段」注释承诺。`test_insight` 13/13（含新增外置闭包渲染、单段降级 2 例）；`ruff` 0 告警；全量 `./tests/run.sh` **834 项通过（skip 1，0 失败）**。
- 证据位置：`src/aaa/insight/collect.py`、`tests/test_insight.py`、`src/aaa/insight/DESIGN.md`。
- 未覆盖风险：本机安装的 aaa 为 uv tool wheel（故障发生在已装副本），修复需重装后才在实体终端生效；真实外置记忆引擎（miniviking）开启状态的交互式 `/insight` 走查未实跑。

### CLI 体验修复与会话控制（#3 面板残留、#4 列表截断、#6 切会话清屏、#7 命令排序、双补全浮层去重、`/plan` 图标、`/q`/`/q!`/`/exit!`/`/restart`，2026-12-09）

- 日期与环境：2026-12-09，macOS arm64，项目 `.venv`（Python 3.13，Agno 3.1.12）；离线单测、真实 PTY 与实体终端自测。
- 命令或人工步骤：
  1. 真实 PTY 启动 `report.show("/usage", ...)` 并发送 `Esc`，校验终端字节流在 `\x1b[?1049l` 之前发出回到顶行 + `\x1b[J` 擦除序列
  2. `PYTHONPATH=src:tests .venv/bin/python -B -W error::ResourceWarning -m unittest test_cli_render test_cli_menu test_cli_settings test_collaboration_modes test_units.UsageStatsTest test_units.TerminalCleanupAndReportEraseTest`
  3. `uvx --offline ruff check src tests scripts`
  4. `./tests/run.sh`
- 预期依据：`src/aaa/cli/DESIGN.md` 与 `docs/commands.md`。
- 结果：
  - PTY 验证通过：`report.show` 退出输出 `\r\x1b[23A...\x1b[J...\x1b[?1049l`；
  - `build_restart_argv`、`force_exit` 顺序清理（退出码 `0`）、`shutdown_all_managed_jobs` 真实后台子进程强杀、`_disable_builtin_completion_menus` 彻底关闭 `PromptSession` 单/多列自带浮层与 `/plan` 图标单测全部通过；`ruff` 0 告警；全量 `./tests/run.sh` **831 项通过（skip 1，0 失败）**；owner 已在实体终端走查验证其余项正常。
- 证据位置：`src/aaa/cli/{report,settings_view,render,ui,completer,key_input,app}.py`、`src/aaa/cli/commands/{dispatch,session}.py`、`src/aaa/plugins.py`、`src/aaa/tools/builtin/processes.py`、`tests/test_cli_render.py`、`tests/test_cli_menu.py`、`tests/test_units.py`。
- 未覆盖风险：Windows 真机下的 `/restart` 子进程回退路径未在 Windows 实测。

### Workflow 确定性命令与随包脚本步骤 + Condition 增强 & 用户级技能路径可控（2026-12-09）

- 日期与环境：2026-12-09，macOS arm64，项目 `.venv`（Python 3.13，Agno 3.1.12）；离线假模型、隔离临时目录与真实 macOS Seatbelt 沙箱，不联网。
- 命令或人工步骤：
  1. `PYTHONPATH=src:tests .venv/bin/python -B -W error::ResourceWarning -m unittest test_project_extensions test_cli_settings test_units.PluginsTest test_model_governance`
  2. `PYTHONPATH=src:tests .venv/bin/python -B -W error::ResourceWarning -m unittest test_delegation`
  3. `uvx --offline ruff check src tests scripts`
  4. `./tests/run.sh`
- 预期依据：`docs/plans/workflow-command-step-spec.md`、`docs/delegation-design.md`、`src/aaa/config/DESIGN.md` 与 `docs/extending/skills.md`。
- 结果：
  - 用户级技能路径可控：`skills.user_enabled` / `skills.user_dirs` 校验、多目录先写优先、停用用户级保留内置技能、`create_skill` 联动拒绝/写首目录与 `/config`/`/skills` 展示全部通过（69/69）。
  - Workflow 确定性步骤与 `Condition` 增强：`test_delegation` 24/24 通过，覆盖 `command`/`script`/`scripts`/`Condition(status|contains|equals)` 静态校验、失败仅执行 1 次（`max_retries=0`）并经 `stdin="previous"` 透传失败日志、`fail_fast`、临时 `.staging` 自动清理、`save_delegation` HITL 描述器预览与只读落盘、SHA-256 防篡改、危险命令与无沙箱降级硬拒、以及真机 macOS Seatbelt 拦截 `read-only` 与 `.git` 写入。
  - `ruff check src tests scripts`：`All checks passed!`；全量 `./tests/run.sh` **822 项全通过（skip 1，0 失败）**。
- 证据位置：`src/aaa/config/{paths,settings}.py`、`src/aaa/plugins.py`、`src/aaa/cli/{state,settings_view,run}.py`、`src/aaa/cli/commands/extensions.py`、`src/aaa/runtime/{delegation_registry,delegation,delegation_background,agent}.py`、`src/aaa/builtin_skills/create-workflow/SKILL.md`、`tests/test_project_extensions.py`、`tests/test_delegation.py`、`docs/plans/workflow-command-step-spec.md`。
- 未覆盖风险：Linux `bwrap` 与 Windows 真机下的 `command`/随包脚本路径、以及真实 LLM 渠道交互式走查 `create-workflow` → `save_delegation` 弹窗与 `/config skills.user_enabled` 重启自测尚未实跑。

### v0.1.0 发版前准备与非交互 JSON 日志修复（2026-12-07，发版暂缓待 owner 指示）

- 日期与环境：2026-12-07，macOS arm64，项目 `.venv`（Python 3.13，Agno 3.1.12）；离线回归、lint 与隔离临时目录 wheel 安装冒烟。
- 命令或人工步骤：
  1. `uvx --offline ruff check src tests scripts`
  2. `./tests/run.sh`
  3. `uv build --offline` + 校验 wheel 元数据/入口点/随包文件 + 隔离临时目录 `uv tool install --force dist/*.whl` 后验证 `aaa --version`、`aaa --help` 与无渠道退出码 `2`
- 预期依据：`docs/product-design.md` `v0.1.0` 门禁 #2/#4/#5、`src/aaa/runtime/DESIGN.md` 日志契约与 `docs/release.md`。
- 结果：
  - `e07b26d` 修复 `setup_logging` 补齐 `agno-team`/`agno-workflow` 及 `run_once(..., "json")` 兜底剥离 Agno 终端 handler，消除原基线 2 项 `test_delegation.py::test_print_json_*` stdout 日志污染；`./tests/run.sh` **778 项全通过（skip 1，0 失败）**，`ruff` 全过。
  - `9b41230` 定稿 `docs/product-design.md`、`docs/router-design.md`、重写 `docs/memo.md`、更新 `docs/release.md` 并清理两份旧 Goal Agent 调研文档。
  - 打包与隔离安装冒烟通过：`amaterasu-agno-agent` 元数据、`Apache-2.0`、`console_scripts: aaa`、双包（`aaa`/`miniviking`）与 `create-extension/references` 均齐全，安装后 `aaa --version`/`--help` 正常。
- 证据位置：`src/aaa/runtime/logging_setup.py`、`src/aaa/cli/app.py`、`docs/product-design.md`、`docs/release.md` 及本次命令输出。
- 未覆盖与待决：owner 决定 `v0.1.0` 正式发版暂缓待后续指示；门禁 #3 真实渠道核心 5 闭环 E2E、首版 `CHANGELOG`、`main` 推送远端与未跟踪调研文件 `docs/research/Harness模型机制四层构思.md` 处理均留待发版启动前完成。

### 四层模型治理与思考强度（2026-12-07，含审查返工复验）

- 日期与环境：2026-12-07，macOS arm64，项目 `.venv`（Python 3.13，Agno 3.1.12）；离线假模型、隔离临时 HOME/SQLite 与真实 PTY 终端，不联网。
- 命令或人工步骤：
  1. `uvx --offline ruff check src tests`
  2. `PYTHONPATH=src:tests .venv/bin/python -B -W error::ResourceWarning -m unittest test_model_governance test_knowledge test_memory_engine test_miniviking test_channels_presets test_model_capabilities test_cli_menu test_cli_render test_cli_run_lifecycle test_agent_build`
  3. `PYTHONPATH=src:tests .venv/bin/python -c "from pty_cases import model_governance_case; res=[]; model_governance_case(lambda n,s,d: res.append((n,s,d))); print(res); assert res and res[0][1] == 'PASS', res"`
  4. 首轮落地后曾跑 `./tests/run.sh`（774 项，零新增失败，保留基线既有 2 项 `test_delegation.py::test_print_json_*` 错误与 1 项 Windows 跳过）；本轮局部返工按审查建议做上述定向复验（含 `test_delegation` 之外全部受影响模块 227 项 + PTY 全链路），未重跑全套。
- 预期依据：`docs/plans/model-slots-spec.md`（第 3 版已批准规格）、`docs/model-governance-design.md` 及审查返工清单。
- 结果：
  - `ruff check src tests`：`All checks passed!`（0 告警）。
  - 定向单测 **227/227 通过**（零 `ResourceWarning`），其中 `test_model_governance`（25 项）额外覆盖：
    - **P2 计费闭环离线端到端**：真 Agno `Agent(model=failing_primary, fallback_models=[backup], db=SqliteDb)` 经 `stream_run` 触发原生 fallback → 读取原生 SQLite `agno_runs` → `ledger.sync` 核对跨渠道按备用渠道单价精确计费，以及跨渠道同名不同价按「未知不猜」记 `channel=None`/`cost_total=None`；
    - **委派动态读取治理**：仅改 `subagent` 绑定或清空仅供委派用的 `deep` 表，无需重建主 Agent，下一次 `list_delegations`/`register_delegation` 立即生效；
    - **知识库索引无歧义隔离**：`test_knowledge` 验证渠道 `a-b`+模型 `c` vs 渠道 `a`+模型 `b-c` 与 `a/b` vs `a:b` 同维度下目录绝对隔离；
    - **写盘失败回滚**：单文件（`/model`、`/model list`/`roles`）先写盘后改内存，写盘失败零内存污染；双文件（`/provide` 删渠道触发 `deep` 回退）第二步写 `config.toml` 失败自动回滚 `secret.yaml`，回滚也失败明确抛 `PartialConfigSaveError`；
    - **空 `deep` JSON 错误事件**：从 `app.main(["--mode", "json", "--model", "deep", "hello"])` 入口验证 stdout 产出结构化 `{"type": "error", "error_type": "ModelTargetUnavailableError", ...}` 事件且退出码为 `2`。
  - PTY 主路径 `P5.1 四层模型治理与 /provide + /model 交互（PTY）`：`PASS`（初始不预写模型表，实测 `/provide` 标嵌入模型与维度 `1024` → `/model list embedding` 添加嵌入模型 → `/model list deep` 添加 `beta/chat-b(high)` → `/model list show`/`roles show`/`info` → `/model deep` 持久化跨重启保持 `deep:chat-b(high)` → `/model list deep` 清空在用 `deep` 自动退回 `default:chat-a`）。
- 证据位置：`tests/test_model_governance.py`、`tests/test_knowledge.py`、`tests/pty_cases.py:model_governance_case`、`docs/model-governance-design.md`、`docs/plans/model-slots-spec.md`。
- 未覆盖风险：P4 思考档位标注的「已验证载荷」仅代表 Agno `get_request_params()` 产出的客户端请求体已核对，**未做真实远端厂商端点 200/400 实网验收**；`/provide` 交互式删除渠道路径与 `miniviking` 真机本地 GGUF 加载未单独录 PTY；Windows 真机未测；全量 `./tests/run.sh` 仅在首轮运行（零新增失败，非全绿——保留基线既有 2 项 `test_delegation.py::test_print_json_*` 报错与 1 项 Windows 跳过）。

### 协作模式与显式技能调用（2026-12-06）

- 日期与环境：2026-12-06，macOS arm64，项目 `.venv`（Python 3.13，Agno 3.1.12）；离线假模型 + 隔离临时 HOME + 真实 PTY 终端，不联网（标题生成已替换为本地桩以避免离线端点重试）。
- 命令或步骤：
  1. `uvx --offline ruff check src tests`
  2. `./tests/run.sh`（全量离线回归）
  3. `PYTHONPATH=src:tests AAA_PYTHON=… .venv/bin/python tests/e2e.py --pty --only P2.15 / P2.11 / P2.14`
- 预期依据：`docs/plans/collaboration-mode-spec.md` 全部条款；`docs/collaboration-mode-design.md`。
- 结果：
  - ruff 全过；`./tests/run.sh` 共 753 项 **OK（skip 1，Windows 平台跳过）**，其中新增 `tests/test_collaboration_modes.py` 62 项（发现与信任门控、排序、冲突隔离、`create_plugin(kind="mode")`、`/plugin` 停用后仍可管理、扩展注册与透传、提示词注入、工具面正交、AppState 生命周期与回滚、`parse_plan` 容错矩阵、`$` 展开与补全）。
  - PTY `P2.15 协作模式与 plan 闭环` PASS：Shift+Tab 与 `/plan` 切换、`▸ PLAN` 角标、权限档不变、普通文本自然收尾、四选一面板四条路径（Esc 留在 plan、执行当前会话、清空上下文并执行、退出不执行）、`$` 补全与 `$grilling` 展开。
  - 既有 `P2.11 HITL` 与 `P2.14 视觉与运行态` PASS（空闲提示改为「⇧Tab 切换协作模式」后同步更新两处等待断言）。
- 证据位置：`tests/test_collaboration_modes.py`、`tests/pty_cases.py`（`collaboration_case`）、`tests/e2e.py`（P2.15 注册）；受影响模块机制见各 `DESIGN.md`。
- 独立 QA：[CollabModeQa](agent://CollabModeQa)，受验修订 HEAD `66f4eece0ca7a0d3be5cbfb732e65a4891beb153` + 工作树。首轮 Fail（阻断：`/plugin` 停用协作模式后重启即无法重新启用——管理列表只从已加载注册表取）；已修复（新增 `plugins.iter_mode_files`，`/plugin` 改为直接扫文件系统含停用项）并补两条回归，复验 Pass（用户级与始终信任项目级各一次完整往返：停用 → 重启不加载、不进补全与循环 → 重新启用 → 恢复可用）。
- 未覆盖：真实渠道端到端对话（假模型离线验证）；`Esc` 防误触 500ms 计时未单独断言（沿用审批面板同一 `ApprovalSelection` 机制）；WezTerm/ghostty 等终端的 `Shift+Tab` 键序未真机走查；`Event.payload` 透传在真实扩展里的消费未实测；全量回归中的 Agno telemetry 外发为既有行为，本轮未改。

### CLI 交互与视觉样式优化（2026-12-04）

- 日期与环境：2026-12-04，macOS arm64、项目 `.venv`，离线假模型与隔离临时 HOME。
- 命令或步骤：定向 `unittest` 覆盖 CLI 渲染、详情、菜单、生命周期、打断、控制器、主题、渠道预置与设置；使用 `tests/pty_cases.py` 的 `hitl_case`、`visual_case`；变更文件执行 `uvx --offline ruff check`。
- 预期依据：`docs/plans/cli-visual-ux-spec.md` 与本模块现行设计；编辑片段仅为拟议内容，不冒充实际文件 diff。
- 结果：最后一次 diff 修复前定向 227 项通过；最后一次代码变更后相关定向 97 项通过，审批与视觉 PTY 两项通过，受影响文件 ruff 通过。227 项运行结束后出现 FastMCP 后台任务未清理警告；本轮未查明归属（2026-12-06 已查明：测试进程经 MCP 桥接真连过插件、退出时未关会话所致；退出清理已补，`plugins.close_mcp_sessions` 挂 `app.main` finally，见 `McpBridgeTest`）。
- 证据位置：`tests/test_cli_render.py`、`tests/test_cli_details.py`、`tests/test_cli_menu.py`、`tests/test_cli_run_lifecycle.py`、`tests/test_channels_presets.py`、`tests/pty_cases.py`；独立 QA [CliFixIndependentQa](agent://CliFixIndependentQa)，受验 HEAD `dc73c3d` 加工作区，文件指纹见其报告。QA 复验窄屏 diff、五主题热切、极矮窗口拒绝不可见确认、审批详情翻页与本地密钥遮蔽通过。
- 未覆盖：本次最终版本未重跑全量回归；浅底与 16 色实体终端观感、完整色深矩阵和 Windows 真机未验；`ui.motion=reduced` 秒级计时未单独走查。

### OS 沙箱与统一工具面（2026-12-04）

- 日期：2026-12-04
- 环境：macOS arm64，项目 `.venv`（Python 3.13.12，Agno 3.1.12）；离线模型夹具 + 真实 macOS `/usr/bin/sandbox-exec`（Seatbelt）与 PTY 终端。
- 命令或人工步骤：
  1. `uvx --offline ruff check src tests`
  2. `./tests/run.sh`（全量离线回归）
  3. `PYTHONPATH=src:tests AAA_PYTHON=/Users/lmqhx/code_space/aaa/.venv/bin/python ./.venv/bin/python` 运行 `pty_cases.hitl_case` 与 `pty_cases.background_delegation_case`
  4. 真实 macOS Seatbelt 端到端走查（`Agent` + `stream_run` + `SeatbeltSandbox`：`read-only` 读放行/写拦截、`workspace-write` 区内写与 `.git` 写拦截后显式 `escalate=True` HITL 审批落盘、`~/.aaa/*` 写触发越界审批、`danger-full-access` 危险命令按 `ApprovalPolicy` 生效）
- 预期依据：`docs/sandbox-design.md`、`src/aaa/sandbox/DESIGN.md`、`src/aaa/boundary/DESIGN.md`、`src/aaa/tools/DESIGN.md`、`src/aaa/runtime/DESIGN.md`。
- 结果：
  - `ruff check src tests`：`All checks passed!`（0 告警）。
  - `./tests/run.sh`：共跑 669 项，零新增失败、零 `ResourceWarning`（仅保留基线既有的 2 项 `test_delegation.py::test_print_json_*` 报错——Agno 原生 `INFO Background run ... created with PENDING status` 日志混入 `stdout` 所致，以及 1 项 Windows 平台跳过）。
  - `test_sandbox.py` 全部通过（macOS Seatbelt 真实写边界、未创建 `.aaa`/`.agents` 拦截、符号链接越界拦截、`/dev/null` 放行、`EPERM`/`EROFS` 与普通非零退出/`EACCES` 区分、超时进程组强杀；Linux `bwrap` 参数构造/禁 `--unshare-net`/探针 fail-closed shim；Windows 显式不支持占位）。
  - `test_sandbox_integration.py` 全部通过（统一工具面、3×3 双轴矩阵、取消 `.env` 敏感读排除、进程内文件写校验、两步提权流、无沙箱降级态、MCP `readOnlyHint` 与扩展 `read_only`、三档禁用 `get_skill_script`、委派单向收窄与 Team 传播、审批缓存不可绕过 `always_ask`/切偏好、提示词 `<approval_policy>`/`<sandbox_status>`）。
  - 真实 PTY：`P2.11 HITL 真实确认（PTY）` PASS，`background_delegation_case` PASS；真实 macOS Seatbelt 端到端走查 `ALL_PASS`。
  - 双轴代码审查（Standards + Spec）发现的跨适配器耦合、审批缓存绕过 `ALWAYS_ASK_TOOLS`/偏好切换、Team 成员未继承 Team `sandbox_mode`、扩展 `confirm="mode"` 在 `hitl` 漏审、`delegate_task` 在 `never` 降级态过严、系统提示词缺偏好/降级态与遗留死代码均已修复并补齐回归。
- 证据位置：`tests/test_sandbox.py`、`tests/test_sandbox_integration.py`、`tests/test_agent_build.py`、`tests/test_extensions.py`、`tests/test_delegation.py`、`tests/pty_cases.py` 及本次运行输出。
- 未覆盖风险：Linux 真机 `bubblewrap` 实际内核写隔离（本机为 macOS，仅经 shim 验证参数、探针失败语义与 `EROFS` 归类）；Windows 真机降级与 PowerShell 路径；真实 LLM 渠道端到端对话；`test_delegation.py::test_print_json_*` 既有 Agno 日志污染 stdout 问题未在本轮顺手改动。

### 网页搜索（2026-11-30）

- 环境：macOS arm64，项目 `.venv`，Python 3.13.12；`uv lock` 与 `uv sync` 仅访问 PyPI。
- 变更：`tools.web_search`（默认 `off`，重启生效）接入 12 家搜索服务：`keenable`、`baidu`（免密钥）、`exa`、`tavily`、`serply`、`searchapi`、`sofya`、`perplexity`、`parallel`、`valyu`、`oxylabs`（以上经由 Agno 客户端）、`deepseek`（Agno 无对应工具包，按官方 Search API 直接实现）；统一为单一 `web_search` 工具（能力名 `web_search`，三档声明、默认 off），经 Agno 原生确认暂停后发送查询，结果收敛为标题、链接、摘要，失败不换服务。依赖：`agno[exa,tavily]`、`baidusearch`、`pycountry`、`parallel-web`、`valyu`、`oxylabs`（`uv.lock` 已同步）。
- 命令或步骤：`uv lock --default-index https://pypi.org/simple`；`uv sync --frozen --extra embedding`；`uvx --offline ruff check src tests scripts`；`./tests/run.sh`；`Settings().describe("tools.web_search")`。
- 预期依据：`src/aaa/tools/DESIGN.md`「网页搜索」；默认不暴露工具，批准后才向所选服务发送查询，12 家返回同一形状，失败报错并给出凭据提示。
- 结果：全量 **639 项 OK（skip 1）**，ruff 全过；配置描述列出 `off` 与 12 家服务；各服务客户端模块导入通过；独立代码审查发现的错误字符串误判、exa 摘要恒空、摘要/条数无上限、凭据提示误归因均已修复并补回归。
- 未覆盖：12 家均未用真实密钥调用，结果字段按 Agno 3.1.12 源码收敛、未对真实响应核对；`keenable`/`baidu` 的免密钥端点与限流未实测。
- 证据位置：本次验证输出；`tests/test_web_search.py`。

### 默认工具移除天气查询（2026-11-30）

- 环境：macOS arm64，项目 `.venv`，Python 3.13.12；离线。
- 命令或步骤：`PYTHONPATH=src:tests .venv/bin/python -W error::ResourceWarning -m unittest test_tools_scope.ToolScopeTests test_units.ToolsTest test_units.SettingsTest`；另用默认 `Settings` 装配三档工具并检查工具名与配置键。
- 预期依据：`src/aaa/tools/DESIGN.md`「可见性」；三档均无天气工具，原有文件检索与任务清单仍可装配，工具配置不再列出天气超时。
- 结果：22 项回归通过，三档装配断言通过。
- 证据位置：本次执行输出；回归入口见 `tests/test_tools_scope.py`、`tests/test_units.py`。

### 知识库首版（2026-11-30）

- 环境：macOS arm64，项目 `.venv`（Python 3.13，agno 3.1.12）；离线，LanceDB 落临时目录，不连嵌入服务。
- 变更：新增 `knowledge/`（协议、发现、宿主、内置构造、存储后端发现 `stores`）；外置引擎协议含必需 `insert(path)`，`/knowledge add` 按来源分派（内置 Agno 原生 `insert`，外置经宿主转插件），启动校验 `search` 与 `insert` 都在；`build_agent` 接入 `Agent(knowledge=…)`（`add_knowledge_to_context=False`、`add_search_knowledge_instructions=False`）；`system_instructions` 合并知识说明块；`state` 启动/重建/退出持有实例；`/knowledge` 命令与补全；信任类别与项目目录加入 `knowledge_engines`；配置键 `knowledge.*`；依赖 `lancedb`、`pyarrow`（`uv add`，锁文件同步）。存储插件：插件实现 Agno `VectorDb`，索引落 `builtin/<模型>-<维度>/<id>/`。
- 命令或人工步骤：`./tests/run.sh`；`uvx --offline ruff check src tests`；真实链路——本机 llama.cpp 起 OpenAI 兼容嵌入服务（Q8 GGUF，512 维），临时 HOME 下入库 `docs/finance.md`、`docs/hr.md`，再用默认渠道 `deepseek/deepseek-flash` 以 `--mode json` 提问两次；外置入库——临时 HOME 下写 `knowledge_engines/demo.py`（`search` + `insert` 写标记文件）与 `noadd.py`（只有 `search`），`_open_knowledge` 构造宿主后调 `insert` 并检查标记与隔离目录。
- 预期依据：本文件「关键约定·知识库」、`src/aaa/knowledge/DESIGN.md`、`docs/extending/knowledge-engines.md`。
- 结果：离线回归 **620 项 OK（skip 1）**，ruff 全过；`tests/test_knowledge.py` 30 项。
  - 嵌入：`curl /v1/embeddings` 批量两条返回 2×512；`search("差旅报销上限")` 命中 `finance.md`。
  - 入库：单文件 `insert` 与 `/knowledge add` 同一代码路径均成功；新进程复检「年假」命中 `hr.md`，跨文档排序正确；目录入库的确认文案显示文件数。
  - 存储插件：临时 HOME 下 `~/.aaa/knowledge_stores/demo.py` 被 `store_ids()` 发现（`lancedb`、`demo`），`resolve_store` 返回 `LanceDb`，`/config knowledge.vector_db` 描述列出 `demo`；非 `VectorDb` 返回、未知 id、非法文件名分别被拒绝或忽略。
  - 外置入库：`external:demo` 构造出 `KnowledgeHost`，`insert` 收到真实路径并把记录写进 `~/.aaa/knowledge/external-demo/`；`external:noadd` 提示「缺少 insert」并按知识库关闭启动。
  - 真实渠道：两次运行的 JSON 事件均含 `tool_start: search_knowledge_base`；回答分别给出「每人每月 8000 元 / finance.md」「满一年 10 天、满三年 15 天 / hr.md」，未写到的档位明确说文档未提及。
- 未覆盖：外置知识引擎的真实召回与真实入库（只验到转发与标记写入）；Windows；入库的用量归因（嵌入成本不进 `usage.db`）；目录入库的大规模性能；存储插件的真实入库与检索（只验到构造），入口点形态未实测。

### 模型能力字典与读图（2026-11-27）

- 环境：macOS arm64，项目 `.venv`（Python 3.13，agno 3.1.12）；真实渠道默认模型 `deepseek/deepseek-flash`。
- 变更：新增 `model/capabilities.py` 与随包快照 `model/catalog_data.json.gz`（326 家、10072 个模型、113 KB，生成脚本 `scripts/build_model_catalog.py`）；`Catalog` 按「用户声明 > 刷新缓存 > 随包快照 > 默认值/未知」解析窗口、最大输出、单价与 `vision`；`read_file` 遇图片走 `ToolResult` 附件（Agno 原生媒体通路），看不了时只回元数据与说明；发送前按 `images.max_per_request`（默认 5，渠道/模型可覆盖）把超出的图片换成占位文本；新增 `/models` 与 `/models refresh`（后台语义为阻塞下载，实测 4–5 秒；失败保留原字典、启动不联网）；新增配置键 `tools.file_max_image_bytes`、`images.max_per_request`；尺寸解析下沉到 `aaa/media.py`，`cli` 与 `tools` 共用。
- 命令或人工步骤：`./tests/run.sh`；`uvx --offline ruff==0.17.6 check src tests scripts`；真实渠道——`--image` 送入一张左红右蓝的 200×100 PNG 问左右颜色；`HOME` 指向临时目录并把该模型声明为 `vision: false` 再问同一张图；`cd /tmp` 用 `-p` 让模型自己调 `read_file` 读同一张图；`/tmp/cap_check.py` 走真实配置执行 `/models` 与 `/models refresh`。
- 预期依据：`src/aaa/model/DESIGN.md`「能力字典」、`src/aaa/tools/DESIGN.md`「读图」、`src/aaa/cli/DESIGN.md`「图片预算」、`docs/extending/models-and-channels.md`「模型能力字典」。
- 结果：离线回归 590 项 OK（skip 1），ruff 全过。看图模型答「红色、蓝色」；声明 `vision: false` 时模型明确说看不到、不猜颜色；工具路径（`read_file`）同样答对。`/models` 显示四项来源；`/models refresh` 拉到 326 家 10072 个模型、缓存 116 KB、与随包快照无差异并重建执行体。防假抽查：把「未知按看不了」改成「未知按能看」，新增用例转红。
- 证据位置：本节与 `tests/run.sh` 输出；`tests/test_model_capabilities.py`（26 项）。
- 未覆盖：其它多模态渠道（OpenAI/Anthropic/Gemini）真实看图；`/models refresh` 在代理不可用时的重试（只验了单次失败保留原字典）；`tool_result.images` 在委派子代理里的实际呈现。

按工作线分组，只保留最新证据；历史批次在版本控制记录中。

### 权限裁决落地：全权限文件根与 `--allow-shell` 删除（2026-11-27）

- 环境：macOS arm64，项目 `.venv`（Python 3.13，agno 3.1.12）；临时目录充当工作区，不联网。
- 变更：`runtime.tools_for_mode` 的放开根条件改为 `mode in (MODE_WRITE, MODE_FULL)`——`danger-full-access` 此前落在 Agno `Workspace` 的原生排除分支，读不到也写不了工作区顶层 `.git`，比 `workspace-write` 更严；`--allow-shell` 从 `cli/args.py`、`cli/app.py`、`cli/run.py` 三个入口整体删除（两个非交互 emitter 的放行分支一并去掉）。
- 命令或人工步骤：`./tests/run.sh`；`uvx --offline ruff==0.17.6 check src tests`；`PYTHONPATH=src .venv/bin/python -m aaa --help` 与 `-m aaa --allow-shell -p hi`；防假验证——把 `unrestricted` 条件改回旧值，新增用例变红。
- 预期依据：`docs/permissions-design.md`「`danger-full-access`」与「危险清单」；`src/aaa/cli/DESIGN.md` 非交互一条。
- 结果：离线回归 564 项 OK（skip 1），ruff 全过。新增 `test_tools_scope.py::test_full_access_reaches_workspace_top_readonly_subdirs`：全权限档读 `.git/config`、写 `.git/config` 成功，嵌套 `sub/.git/inner` 仍被排除；改回旧条件该用例失败（`Error: path is excluded from this workspace`）。`--help` 不再列出 `--allow-shell`，传入该参数退出 2。新增 `test_cli_run_lifecycle.py::NonInteractiveShellTest` 两项：参数被拒（退出 2）、`PlainEmitter` 对 shell 一律不批准——补上删除本身的回归守护。
- 独立 QA（`QaFullAccessDelta`，2m13s，只读，受审修订 HEAD `91d7f3a` + 工作区）：结论 Pass（附 1 条 Low 覆盖缺口）。全权限档 `.git` 读写放行、嵌套仍拒；三档下 `.env`、`*.pem` 均拒绝且列表不显示；`--allow-shell` 代码零残留；防假抽查把它加回去时套件仍全绿，据此提出 D1「删除本身无用例守护」——已补上述两项。残余：`.agents`/`.aws` 未逐项实测（同分支推断等价）；非交互 `--mode json` 不再有 `confirm_approved` 事件，未做真实渠道端到端。
- 证据位置：本节与 `tests/run.sh` 输出；`tests/test_tools_scope.py`、`tests/test_cli_run_lifecycle.py`。
- 未覆盖：真实渠道的 P0.2（全权限写入）未重跑；`.agents`、`.aws` 只在装配层断言，未单独起会话走查；非交互 `--mode json` 的 `confirm_approved` 消失属行为收缩，只在文档同步，未做真实渠道端到端。

### 权限规格实施（2026-11-27）

- 环境：macOS arm64，项目 `.venv`（Python 3.13，agno 3.1.12），临时 HOME 与工作目录；终端用例用离线模型夹具，不联网、不碰真实渠道。
- 命令或人工步骤：`./tests/run.sh`；`.venv/bin/python tests/e2e.py --pty --only P2.11`；`uvx --offline ruff==0.17.6 check src tests`；防假验证——在内存或临时副本里改坏实现，确认对应用例变红；非交互入口离线走查一次（真实 `aaa` 入口、假模型、临时 HOME）。
- 预期依据：`docs/permissions-design.md` 全部条款；`src/aaa/boundary/DESIGN.md`「拦截规则」。
- 结果（下列收尾修订前）：离线回归运行 558 项（跳过 1），ruff 全过，终端用例 P2.11 通过：区内命令自动执行，工作区顶层 `.git` 写入批准后落盘，拒绝后显示「已中止」且不落盘，面板不提供「本会话总是允许」。非交互入口：危险命令被拒、文件未动、日志有带工具名的拒绝记录、退出码 130。
- 独立 QA（`QaPermissionRecheck`，受审指纹 `8a36287f6f4e83b31e2c47a669d7ddcd462d84e021542fa1a55c94e39287b34d`）：Pass，附非阻断项。权限口径待裁决；其余遗留项见下方收尾验收。
- 证据位置：`tests/test_units.py`、`tests/test_tools_scope.py`、`tests/test_delegation.py`、`tests/pty_cases.py:hitl_case`。
- 未覆盖：真实渠道的 P0.3、P0.8 已按新规则改写（危险命令被拒；不危险命令直接执行）但未重跑；Windows 的 PowerShell 清单与跨盘路径；真实终端里委派批确认与批后汇总的走查。

### 委派治理吸收三项批次机制（2026-11-27 搬入主树）

- 环境：同上。
- 命令或人工步骤：`./tests/run.sh`；防假验证同上。
- 预期依据：`docs/delegation-design.md`「批次治理」；`src/aaa/runtime/DESIGN.md`「委派」。
- 结果：离线回归 558 项 OK（skip 1）。批量质量门（三种拒绝理由各自可辨、重复 input 放行、单项不设门）、摘要预算（头 75% 尾 25% 按整行对齐、全文落盘、页脚给出回读路径）、实时日志（生命周期与工具调用逐行落盘、只记结果首行、被拒绝的调用同样留痕；建不出来或写失败时停用且不影响委派）、委派批确认的概览/详情两档、需用户确认的第三方工具在子代理里不执行，各有用例。测试把实时日志目录隔离到临时目录。
- 证据位置：`tests/test_delegation.py`。
- 未覆盖：实时日志的并发追加写；真实终端里 `tail` 实时日志与批确认面板的走查。

### 权限与委派收尾验收（2026-11-27）

- 环境：macOS arm64，项目 `.venv`，隔离 HOME 与 TMPDIR，禁网；PowerShell 路径使用 POSIX 替身进程，不执行脚本。
- 步骤：`CloseoutQa` 用 `.venv/bin/python -B -W error::ResourceWarning` 运行 `unittest` 定向用例，并在独立进程中注入回归变体；具体命令与文件 SHA-256 见 [复核报告](agent://CloseoutQa)。
- 预期依据：`src/aaa/runtime/DESIGN.md`「委派」与 `src/aaa/boundary/DESIGN.md`「拦截规则」。
- 结果：Pass；5 项通过、无跳过，5 个回归变体均使对应用例失败。长首行与尾部保持分行且正文不超预算；批次目录可写时，实时日志创建失败不影响全文回读；PowerShell 解析子进程使用宿主指定路径。
- 证据位置：`tests/test_delegation.py`、`tests/test_units.py`；受审 `HEAD` 为 `91d7f3a821f9dde89d4ff24a66c6ee8c1bdd4803`，工作区文件指纹见复核报告。
- 未覆盖：Windows 真机与原生 PowerShell 解析器；本轮未重跑全量、PTY 或真实渠道。

### 渠道预置第一批与 GLM 适配（2026-11-26）

- 环境：macOS arm64，`.venv` Python 3.13，agno 3.1.12；PTY 用临时 HOME，P2.13 以假 key 打真实 moonshot 端点（401 回落手填），P2.12 用本机 deepseek 渠道真实探查。
- 变更：`/provide` 新建渠道先问「平台」——十三家预置（OpenAI/Anthropic/Gemini/Kimi/Zhipu/Zhipu Coding Plan/Qwen/MiniMax/OpenRouter/SiliconFlow/Ollama/LM Studio/Unsloth）一键落协议与地址，渠道 id 预填、`name` 写预置展示名；「自定义」走原流程。`model/provider.py` 新增 `ProviderPreset`/`PRESETS`/`preset_for`，`API_CLASSES` 增 `moonshot`/`dashscope`/`minimax`/`openrouter`/`siliconflow`/`glm`/`openai`/`anthropic`/`gemini` 九条，表值为惰性加载器（避免启动即导入全部官方 SDK）；官方 SDK `anthropic` 2.14.0 与 `google-genai` 3.6.1 进基础依赖（`uv add`，owner 2026-11-26 指示），`pyproject.toml` 与 `uv.lock` 同步；`build_model`/`build_title_model` 先解析加载器、再按类签名裁剪构造参数（`Claude`/`Gemini` 不收 `base_url`——端点锁官方，`Gemini` 不收 `max_tokens`）。`glm` 指向新增的 `model/glm.py`（`GLM(OpenAILike)` 最小适配，不覆盖采样与 thinking 参数，`max_tokens` 不设）。智谱按量与订阅分列 `glm` 与 `zhipu-coding-plan` 两条预置——官方 Key 互不通用，订阅 Key 只在 `/api/coding/paas/v4` 生效。展示名一律品牌/产品名、不加地区括号（owner 规则：国内品牌 zhipu、国际 z.ai；确需区分时用 id 后缀，当前都不加）；菜单条目只展示「展示名 + 地址」，并按 `group`（厂商直连/聚合平台/本地服务）三节灰条分组展示，导航跳过分隔条、选择与落盘行为不变。本地三家（`ollama`/`lmstudio`/`unsloth`，`local=True`）为本机 OpenAI 兼容服务：Base URL 以默认端口预填可改，Key 默认占位 `local`（Unsloth 需其 Studio 生成的 `sk-unsloth-…`）；`anthropic`/`gemini` 为原生协议，模型探查不适用，照旧回落手填。落盘形状不变。机制并入 `src/aaa/model/DESIGN.md`，用法表进 `docs/extending/models-and-channels.md`；计划文件 `channels-presets-design.md` 按其验收条款删除。
- 命令与步骤：`uvx ruff==0.17.6 check <改动文件>`；`./tests/run.sh`；`tests/e2e.py --pty --only P2.13` 与 `--only P2.12`。
- 预期依据：`src/aaa/model/DESIGN.md`「渠道预置」节；`tests/test_channels_presets.py`。
- 结果：ruff 全过；离线回归 531 项 OK（skip 1）。新增 `tests/test_channels_presets.py` 18 项：表不变量（十三家、id 唯一合法、`api` 已注册、`base_url` 形状按 `local` 区分、展示名无地区括号）、官方三家端点、本地三家端点与协议、缺 SDK 时得到含包名与「安装」提示的 RuntimeError、`preset_for` 命中与未知、`zhipu-coding-plan` 命名（旧 id `glm-coding-plan` 不保留）、`glm` 映射到 aaa 适配类、`glm` 与 `zhipu-coding-plan` 端点分立且协议同类、每个预置 `build_model` 构造出对应类（十三家全部真构造，含 Claude/Gemini 签名裁剪）、GLM 是 OpenAILike 且不带附加默认、预置路径协议菜单未出现且产出字段等于预置、本地预置 Base URL 与 Key 以默认值预填、自定义路径仍问协议与地址、平台菜单按三组灰条分节（直连/聚合/本地/自定义四节、组序与成员断言）、渠道 id 预填默认值。PTY：P2.13 预置路径 PASS（按表内下标动态定位 Kimi → 假 key → 401 回落手填 → 落盘 `api=moonshot`、`base_url` 正确、`name=Kimi`、默认 `kimi/moonshot-v1-8k`、权限 0600）；P2.12 自定义路径在平台菜单（十三项）之后照常 PASS（真实探查 deepseek）。
- 证据位置：本节与 `tests/run.sh`、`tests/e2e.py` 输出；`tests/pty_cases.py` 的 `preset_case`（P2.13）。
- 未覆盖：云端预置均未用真实 key 实连（OpenAI 真实探查、Anthropic/Gemini 真实对话未验；GLM 适配类只验构造与类型）；`zhipu-coding-plan` 未用订阅 Key 实连；本地三家未对运行中的真实 Ollama/LM Studio/Unsloth 服务实连；国际站预置与云 IAM 仍在非范围。
- 代码未提交，提交需 owner 指令。

### 运行中温和插话与排队键位（2026-11-26）

- 环境：macOS arm64，`.venv` Python 3.13，agno 3.1.12；工作区含并行线未提交改动。
- 变更：运行中 Enter 从排队改为温和插话——`controller.stop_and_send` 登记「停止后发送」并置 `cancel_gentle`，不立即请求原生取消；`run.py` worker 在工具边界（`ToolCallStarted/Completed/Error`）与审批暂停点才发 `cancel_run`，温和挂起时 Esc 升级为立即打断；排队在 Alt+Enter（`dispatch` 加 `queue_only` 路由），插话挂起时后续消息转排队不再覆盖 `after_stop`。handle 增加 `cancel_gentle`/`cancel_native`；`cli/DESIGN.md` 键位表、「插话与打断」节与 `HANDOFF` 关键约定同步。Agno 3.1.12 无轮内消息注入挂点（`tool_hooks` 浅拷贝防写，已查实），真 steer 待上游装配点。
- 命令与步骤：`uvx ruff==0.17.6 check <改动文件>`；`./tests/run.sh`；pty 端到端——临时 HOME + 指向本机挂住端口的假渠道起真实 REPL，运行态下依次敲「文本+Enter」「文本+Alt+Enter」「Esc」。
- 预期依据：`src/aaa/cli/DESIGN.md`「插话与打断」节与键位表 Enter/Esc/Alt+Enter 三行。
- 结果：ruff 全过；离线回归 512 项 OK（skip 1）。新增 5 项：温和插话不立即请求原生取消且消息带现场发出、第二条插话转排队不覆盖、Esc 升级立即打断（`cancel_run` 恰好一次）、worker 侧工具边界才发原生取消、无工具事件时温和取消随正常完成作废；`test_cancel_before_run_id` 的 handle 断言改字段级（原断言钉死整只 dict）。pty 端到端 4 项全 PASS（启动、插话文案、排队文案、升级文案）。
- 键位复验（2026-11-26，owner 否决 Alt+Down 后）：排队键改 Alt+Enter——`key_input` 撤销 `ESC`+CR 的换行融合（`ALT_ENTER_SEQUENCES` 删除），`ESC`+CR 原样交给 prompt_toolkit 解析为 `escape`+`enter`（一次读取成组合键，跨读取保持「先取消、再提交」），扩展键终端的 `ESC[27;3;13~` 由 `_key` 还原为同键序；app.py 排队绑定 `escape, enter`，hint/键位表/「插话与打断」/`commands.md` 同步（`Alt+Enter` 不再是换行替代，换行兼容只剩 `Ctrl-J`）。单测 84 项过（键输入 3 条改断言：`ESC`+CR 同块与跨块均解析为 escape+enter、`27;3;13~` 不再是换行标记）；pty 端到端 4 项 PASS（`ESC`+CR 排队文案在内）；离线回归 513 项 OK（skip 1）。
- 证据位置：本节与 `tests/run.sh` 输出；`tests/test_cli_interrupt.py`、`tests/test_cli_run_lifecycle.py`。
- 未覆盖：假渠道下取消终态到 `after_stop` 发送的完整轮转（controller 层由既有 `StopThenSendTests` 覆盖，pty 只验到升级文案）；Windows 与 tmux 内 Alt+Enter 的转发实测（字节形态 `ESC`+CR 已由物理终端实测记录覆盖，见「物理终端」节）。

### find 工具接入（2026-11-26）

- 环境：macOS arm64，`.venv` Python 3.13，agno 3.1.12；工作区含并行线未提交改动。
- 变更：内置工具新增 `find`——按 glob 模式找文件，是 `WorkspaceTools` 自带实现，与文件工具共用排除规则与豁免项并跳过符号链接。`boundary/policy.py` 新增能力名 `find` 并加入三档预设（只读）；`runtime/prompt.py` files 段触发器与 `prompts/files.md` 指引同步（`list_files` 回归纯列目录，`find` 接管按名找文件）。
- 命令与步骤：`uvx ruff==0.17.6 check <改动文件>`；`./tests/run.sh`。
- 预期依据：`src/aaa/tools/DESIGN.md`「文件与检索」表与可见性表；`tests/test_units.py::PolicyTest`。
- 结果：ruff 全过；离线回归 507 项 OK（skip 1）。新增 `tests/test_tools_scope.py::test_find_matches_by_glob_in_every_mode`：三档均装配、`*.py` 顶层匹配、`**/*.py` + `path` 子目录匹配、不进确认名单；`test_units.py` read-only 能力集断言同步为含 `find`。
- 证据位置：本节与 `tests/run.sh` 输出。
- 未覆盖：`find` 的交互式端到端走查（未起真实会话调用）。

### /mcp 命令（2026-11-26）

- 环境：macOS arm64，`.venv` Python 3.13，agno 3.1.12；工作区未提交改动。
- 变更：新增 `/mcp` 斜杠命令管理 MCP 插件——裸命令或 `list` 列表（名称、来源、启停与本次会话连接结果，状态来自 `AppState.mcp_status`）、`add <名> <命令|--url <地址>>`（写 `~/.aaa/extensions/<名>/extension.toml`，非法名与重名拒绝，裸命令走两步输入）、`remove <名>`（仅用户级，确认后删目录，项目级拒绝）、`test [名]`（`plugins.probe_mcp` 当场连接并立即关闭，报告工具数或失败原因）。`plugins` 抽出 `_session_kwargs` 供 `open_mcp_tools` 与 `probe_mcp` 共用；帮助、补全、命令手册与 `docs/extending/mcp-extensions.md` 同步。
- 命令与步骤：`uvx ruff==0.17.6 check src tests`；`./tests/run.sh`。
- 预期依据：`docs/commands.md` 命令一览 `/mcp` 行，`src/aaa/cli/DESIGN.md`「命令交互形态」两条路径约定。
- 结果：ruff 全过；离线回归 506 项 OK（skip 1）。新增 `tests/test_mcp_command.py` 19 项：add（写声明、拒绝重名与路径穿越名、url 模式、裸命令输入路径）、remove（确认后删目录、取消保留、项目级拒绝、未知名提示）、list（状态与摘要、空态提示）、test（成功报工具数、失败报原因、停用标注、未知名）、分派（未知子命令用法、裸命令即列表）；`add_mcp_server` 写出的声明可被 `discover_mcp` 原样发现，引号与反斜杠转义往返一致。
- 证据位置：本节与 `tests/run.sh` 输出；`tests/test_mcp_command.py`。
- 未覆盖：`test` 子命令对真实 MCP server 的连接走查（`probe_mcp` 与 `open_mcp_tools` 共用连接参数构造，toy MCP 单测覆盖桥接路径）；remove/test 的菜单选择路径只有分派层覆盖，选择器交互归 `cli/picker` 既有测试。

### 外部工具审批统一走策略路径（2026-11-26）

- 环境：macOS arm64，`.venv` Python 3.13，agno 3.1.12；工作区未提交改动。
- 变更：删除 `boundary.EXTERNAL_TOOL_PREFIXES` 与 `is_external_tool`；`cli/run.py` 审批循环的外部早问分支收敛为 `ALWAYS_ASK_TOOLS`（`create_plugin`/`create_skill` 安装类必问），MCP 与编程扩展工具改走统一 `needs_approval(strategy)` 路径；`runtime/agent.py` 装配点把 `mcp_*` 的确认标记按当前模式名单落（read-only 与 danger-full-access 不问，workspace-write 按审批策略）；`ConfirmRule` 从 `always/dangerous/mode` 收敛为 `always/mode`（`dangerous` 此前即等同 `always`，纯文档级收敛）。信任门（trust once/always/deny）与安装确认不受影响。
- 命令与步骤：`uvx ruff==0.17.6 check src tests`；`./tests/run.sh`。
- 预期依据：`src/aaa/extensions/DESIGN.md`「工具命名与信任面」「确认规则」两条，`docs/extending/mcp-extensions.md`「运行期行为」，`src/aaa/boundary/policy.py` 策略声明。
- 结果：ruff 全过；离线回归 487 项 OK（skip 1，12 秒）。新增断言：`test_mcp_tool_confirmation_follows_mode`（三档模式下 MCP 标记 False/True/False）、`test_mcp_tool_follows_dangerous_strategy`（dangerous 下未命中危险规则自动放行）；`SessionToolAllowTest` 原「本会话总是允许」路径在 `always` 策略下行为不变；记忆引擎声明确认的路径不受影响。
- 证据位置：本节与 `tests/run.sh` 输出；`tests/test_agent_build.py`、`tests/test_extensions.py`、`tests/test_units.py`。
- 未覆盖：真实 MCP server 的交互式审批走查（用例与既有 toy MCP 单测同路径，未单独立 PTY 用例）；Windows。
- 后续（2026-11-27）：审批策略随权限规格实施废除；MCP 与编程扩展工具的确认改为 `always` 在任何模式下每次询问、`mode` 只在 `workspace-write` 询问，见 `src/aaa/extensions/DESIGN.md`。

### 技能包（目录即包，2026-11-25）

- 环境：macOS arm64，`.venv` Python 3.13。单测用临时目录；界面走查用 PTY（默认 80 列）、临时 HOME、合成技能（平铺 1 个 + `lark-cli` 包内 2 个，附 `PACK.md`）与指向 `127.0.0.1:9` 的假渠道。
- 变更：撤 TOML 声明式包。发现改为目录即包的语义——任意深度，含 `SKILL.md` 的目录即技能且不再下钻（点目录、符号链接目录、技能支持目录不进）；`<根>/<包>/…` 归包，包名取根下第一段；`PACK.md` 给包描述；`.disabled` 支持技能与包两级停用。索引 names-only（`PackSkills`：包条目 = 名字 + 描述 + 成员名单，包内技能描述省略、名字保留；read-only 变体 `without_scripts()` 保留包视图并收起脚本工具）。信任指纹与发现共用遍历：嵌套技能文件与 `PACK.md` 全部进指纹。`GatedSkills` 由 `PackSkills` 取代，TOML 读写、`SKILL_PACKS_FILE` 与 `packs_file` 装配参数移除。
- 命令与步骤：`uvx ruff==0.17.6 check src tests`；`./tests/run.sh`（484 项 OK，skip 1）；`tests/test_skill_packs.py` 18 项；PTY 里 `/skills`、`/insight`、`/plugin` → 回车停用 → 重启 → `/skills`、`/insight` → `/plugin lark-cli` 启用 → 重启 → `/skills`。
- 预期依据：`docs/extending/skills.md`「技能包」一节，`src/aaa/runtime/DESIGN.md` 装配节的技能条。
- 结果：ruff 全过，484 项 OK。单测覆盖：递归发现（平铺与包内并存、支持目录与点目录不误判、符号链接不下钻）、两级停用、跨根同名优先级不变、names-only 渲染（包条目含描述与成员名单、包内描述省略、成员正文可读、无包技能保持完整条目）、read-only 保留包视图并收脚本工具、信任指纹含嵌套文件与 `PACK.md`、`/plugin` 切包写 `.disabled`、`/skills` 带 `[包名]`。PTY：初始 `/skills` 列出平铺与包内技能（`[lark-cli]` 标签）；`/plugin` 停用 `lark-cli` 提示重启生效；重启后 `/skills` 只剩平铺技能；启用后恢复。
- 独立 QA（`QaDirPacks`，4 分 14 秒，只读；受审修订 HEAD `a86ba1b` + 工作区）：9 条全部 PASS，无阻断缺陷；发现 1 项低危 D1——跨根同名时包归属与装配赢家脱节（平铺赢家被标成包成员），已修复并补回归测试；残余：索引替换正则绑定 Agno 3.1.12 的文本格式（升级改格式会静默退化）、名为支持目录的包不可见、`/insight` 面板数值与 Windows 未覆盖。
- 真机 lark 包：`~/.agents/skills/lark/` 收纳 28 个 `lark-*` 技能，`PACK.md` 写触发场景；进程内装配 92 个技能、索引 12,306 → 5,374 tokens（−56%），成员描述省略、名字保留。注意：`.skill-lock.json`（安装器账本）对这批记录已失真，安装器同步可能重装回平铺；omp 新会话看不到包内技能。

### e2e 渠道与临时目录（2026-11-25）

- 环境：macOS arm64，`.venv` Python 3.13；真实渠道，默认渠道为 `deepseek/deepseek-flash`，每个用例独立临时 HOME。
- 命令与步骤：`uvx ruff==0.17.6 check tests/e2e.py tests/pty_cases.py`；`tests/e2e.py --suite p1`；`tests/e2e.py --suite p0 --only P0.6`；`tests/e2e.py --pty --only P2.12`。
- 预期依据：P1.7、P1.8 的窗口改在本次运行真正使用的渠道上（与 P0.6 同一个取法），自动压缩按 `context_window − 16384` 的阈值触发；P2.12 改用本机第一个 deepseek 协议渠道，没有则 SKIP；临时目录统一建在本次运行的根下，跑完删除，有失败或带 `--keep-temp` 时保留并打印路径；PTY 读取按截止时间返回，不再被静默子进程无限阻塞。
- 结果：ruff 全过。P1.7 第 4 轮触发自动压缩 PASS；P1.8 PASS（答对但未走检索工具，可能仍在保留尾内）；P0.6 换用共用取法后 PASS（exit=1，日志有 ERROR）；P2.12 PASS（11 秒，探到 1 个模型，落盘权限 0600）。P1 合计 52.6 秒。成功跑完临时目录数不变（29→29）；`--keep-temp` 保留并打印路径；失败的运行保留目录。
- 过程：P2.12 先按「把渠道地址打进 Base URL」改过，向导的预填默认值会追加成非法地址、探查失败；改回接受向导默认值后通过。
- 证据位置：本节与 `tests/e2e.py`、`tests/pty_cases.py`。
- 未覆盖：P1.8 未实际走到 `search_compacted_history`；`--no-proxy` 仍不生效（`STRIP_PROXY` 只赋值、无人读取），本轮未修。

### 会话分叉、打断并发出、中文提示词与工具作用范围（2026-11-24）

- 环境：macOS arm64，`.venv` Python 3.13，agno 3.1.12，HEAD `e0d3412` + 本线未提交改动；PTY 110×34，`TERM=xterm-256color`，临时 HOME，渠道指向本地慢速流式假端点；真实渠道验收用默认渠道 `deepseek/deepseek-flash`，临时 HOME，保留 HTTPS 代理。
- 命令与步骤：`./tests/run.sh`；`tests/e2e.py --suite p0`（真实渠道）；伪终端里用 `-r` 续接预置三轮的会话，执行 `/fork` → ↓ → Enter，在预填的草稿上补字后回车，流式输出期间输入一句话并按 Esc；改错验证 5 处（不传启动目录、先列完整棵树、grep 不做排除、去掉相对路径解析、`list_files` 不换算路径）。
- 预期依据：`src/aaa/cli/DESIGN.md`「打断并发出」「会话分叉」两节，`src/aaa/sessions/DESIGN.md`，`src/aaa/runtime/DESIGN.md` 提示词一条，`src/aaa/tools/DESIGN.md` 与 `src/aaa/boundary/DESIGN.md` 里关于作用范围的条目。
- 结果：离线回归 388 项 OK（9.8 秒）。三个权限模式下命令都在启动目录执行，全权限档的相对路径按启动目录解析，`list_files` 给出的路径能原样传回其他工具；`grep` 搜不到 `.env`、`node_modules` 下的内容，豁免项照常可搜。`/fork` 列出三轮，选中第 2 轮后提示「已分叉到会话 …，回到第 2 轮之前」，草稿预填原句；新会话里模型收到的上下文只有第 1 轮与新的提问。运行中按 Esc 后提示「已请求打断，运行确认取消后立即发送」，确认取消后自动发出；后一次请求的最后一条用户消息带打断前的请求与新指示，历史里没有被取消的那一轮。提示词按工具裁剪，用假模型实际装配三种权限模式，系统消息各段齐全、`<cwd>` 正确、无重复；workspace-write 全量装配约 2,500 字符。真实渠道 P0 11/11（26 秒）。改错验证 5 处全部被测试抓到。
- 证据位置：本节与 `tests/run.sh`、`tests/e2e.py --suite p0` 的输出；`tests/test_session_fork.py`、`tests/test_cli_interrupt.py`、`tests/test_prompt_assembly.py`、`tests/test_tools_scope.py`。
- 未覆盖：Windows；压缩记录较多的长会话分叉；审批待决与打断相邻的路径只有单测；P1（压缩、归档检索）未在真实渠道重跑；分叉、打断与提示词三项没有独立 QA 结论。
- 独立 QA：分叉与打断（`QaForkInterrupt` 37 分钟）、提示词（`QaZhPrompts` 29 分钟）两个只读 QA 任务按 owner 要求中止，未出结论，以主 Agent 的自测证据交付；提示词 QA 中止前的有效发现是 grep 不受排除路径约束，已修复。工具作用范围的修复由 `QaScopeFixes` 验收（3 分 36 秒，受审修订 HEAD `e0d3412` + 工作区）：三项 PASS；发现 1 项低级缺陷——全权限档 `list_files` 的路径不能原样回读——已修复并补测试。

### 技能装配移交 Agno（2026-11-24）

- 环境：macOS arm64，`.venv` Python 3.13，agno 3.1.12；本机真实技能数据（project 1 + user 89 + builtin 4）。
- 变更：技能发现/披露/读取整体移交 `agno.skills`——`plugins.build_skills`（loader 按 builtin → user → project，`validate=False`）、`Agent(skills=…)` 原生注入 `<skills_system>` 索引与 `get_skill_instructions`/`get_skill_reference`/`get_skill_script` 三工具；删除自建 `discover_skills`/`skill_body`/`make_skill_tool`/`skill_context` 与 `prompts/skills.md`；`create-extension` 引用改为 `references → docs/extending` 符号链接，打包双路径适配（wheel 直构跟随链接收集、sdist exclude 链接 + force-include 实文件，`uv build --wheel` 与 sdist→wheel 均验证无重复）；`/skills`、`/insight`、内置技能正文与 `docs/extending/skills.md` 同步更新。脚本执行进模型信任面，owner 已明确接受（2026-11-24 本会话）。
- 命令：`./tests/run.sh`；`plugins.build_skills` 真实数据装配；`uv build` 后核对 wheel 内 `create-extension/references`。
- 预期依据：`src/aaa/runtime/DESIGN.md` 装配节、`docs/extending/skills.md`、agno `skills/agent_skills.py`。
- 结果：353 项 OK；真实装配 94 个技能（来源分布 1/89/4）、同名覆盖语义 project > user > builtin 与迁移前一致、snippet 约 3.9 万字符含 `<skills_system>`、三技能工具在列；wheel 内 9 份 `references/*.md` 实文件齐全；符号链接逃逸在发现后仍被路径安全检查拒绝。
- 证据位置：本节与 `tests/run.sh` 输出；`dist/` 构建产物验证后保留未删（gitignore 覆盖，不入库）。
- 未覆盖：`get_skill_script(execute=true)` 对真实技能的执行未实测（QA 订正：本机 89 个用户技能中 7 个带 `scripts/`，共 29 个脚本，如 lark-sheets 9 个；QA 用临时目录合成脚本验证了执行通路）；Windows 布局未跑。
- D1 决策与收紧（owner 2026-11-24 本会话拍板，选项 c）：技能纳入仓库信任类别——`trust.KINDS` 新增 `skills`（指纹覆盖 `.aaa/skills/<名>/` 全部文件，含 `scripts/`），项目技能目录仅在信任后装配（`AppState.start(trusted=…)`，非交互未信任时跳过并提示 `--trust-repo`）；read-only 不开放脚本执行——`runtime.skills_for_mode` 在合并点换用 `plugins.GatedSkills`（移除 `get_skill_script` 工具，索引中脚本清单置 `none` 且不宣传该工具），`/insight` 同步按模式计数。残余：workspace-write 非交互不带 `--allow-shell` 时技能脚本仍可执行（owner 仅限定 read-only）。
- 变更附带影响：分类目录 `<分类>/<技能名>/SKILL.md` 不再被发现（Agno 只扫一层，静默丢弃）；技能索引体积从约 6,946 tokens 增至 12,306 tokens（索引现列出引用与脚本清单），每轮随系统消息发送。
- 独立 QA（`QaSkillMigration`，43m20s，只读；受审修订 HEAD `943e313` + 工作区 diff）：主流程验收 1–4 通过（353 项 OK、真实装配 94 个技能且来源/覆盖方向正确、三工具正文与引用逐份比对一致、越界路径被拒、系统提示含 `<skills_system>` 且无正文泄漏）；发现并推动修复 `uv build --wheel` 直构失败（符号链接 + force-include 双份写入，R2 打包配置复核通过）；缺陷 D3–D8（miniviking 文档残留、来源标签按目录名而非 frontmatter 名、四处「纯文本不执行」过期表述、畸形 frontmatter 使 `/skills` 抛异常、DESIGN/HANDOFF 旧签名）当轮已全部修复并补 D4/D6 回归测试；D1（技能脚本执行绕过权限模式与 `--allow-shell`，含未信任仓库的 `.aaa/skills` 脚本）待 owner 决定。防假测试 11 处改错抓到 6 处；`/insight` 接线与排序等 5 处测试缺口未补。证据目录 `/tmp/aaa_qa_skills.Ba3e2a/`。

### Windows 实测（2026-11-25）

- 环境：GitHub Actions 的 `windows-latest`（Windows 10.0.26100，x64），uv 0.13.10，Python 3.13。摸底阶段跑在测试分支 `test/windows-ci` 的独立工作流上；修复后该作业已并入 `ci.yml`，测试分支已删除。仓库公开，运行免费；日志公开，全程只用假渠道与本地假模型。
- 变更：四处修复——`cli/key_input.py` 的 VT100 输入类只在 POSIX 分支定义（Windows 上该模块导入即断言）；Windows 启动时把 stdout/stderr 重设为 UTF-8；`danger-full-access` 的锚点根下绝对路径先折算成根相对路径再交给 Agno（Windows 上带盘符的路径与其他盘符不再被判越界）；Windows 上按 Windows 规则拆 MCP 启动命令并以结构化参数交给 Agno（Agno 的 `command=` 走 POSIX 拆词）。信任指纹与描述统一用正斜杠；依赖平台符号、`pwd`、`/bin/echo` 与类 Unix 绝对路径的测试改用产品符号表、平台命令与自建目录，后台任务与扩展键开关测试在 Windows 按设计跳过。工作流新增重定向中文帮助探针与汇总步骤：任一探针或测试失败时任务变红。修复提交为 `cb7c02c`（main），Windows 作业并入 `ci.yml` 的提交为 `9ccd6b7`。
- 命令与步骤：首版与修正版（`45571926465`、`45575349762`）用于摸底；修复后两次（`45579784195` 红、`45581571970` 绿）。每轮依次安装依赖、默认编码探针、单元测试（`python -m unittest discover`）、启动与工具直调（含 `--version`、重定向中文 `--help`、导入 `key_input`）、假模型下跑一轮对话、构建 wheel、汇总；日志作为产物 `windows-logs` 保留 14 天。
- 预期依据：aaa 在 Windows 上应能启动、跑完一轮对话并使用工具；单测全过或按设计跳过。
- 结果（最终 `45581571970`）：全部步骤成功。单测 `Ran 447 tests … OK (skipped=9)`；`--version`、重定向中文 `--help`、导入 `key_input` 均退出 0；全权限模式下相对路径与 `C:/Windows/win.ini` 都能读写，`list_files` 正常；后台任务返回「不支持 Windows」的明确提示；PowerShell 工具（pwsh 7.6.10）控制台编码 utf-8、中文输出正常；`trust.describe` 输出 `.aaa/skills/toy/SKILL.md`；假模型对话输出中文无编码异常；wheel 构建成功。摸底轮曾出现 25 项问题，逐条对应上面的修复或测试调整。
- 未覆盖：真实终端里的按键（CI 无法模拟）；Windows Terminal / conhost 的界面呈现；npm/npx 一类 `.cmd` 启动的 MCP 服务（拆词与 `.cmd` 处理有代码路径，未实跑）。
- 证据位置：GitHub 运行 `45581571970` 的日志与 `windows-logs` 产物；本节。

### Windows 能力对齐：后台任务、整树终止与符号统一（2026-11-25）

- 环境：macOS arm64（本地 POSIX 回归）与 GitHub Actions `windows-latest`；uv 0.13.10，Python 3.13；分支 `feat/windows-parity`，合并后删除。
- 变更：Windows 上启用后台任务——每个 job 一个 Job Object（`KILL_ON_JOB_CLOSE`），`job_kill`、前台超时与退出回收都作用于整棵进程树，Job Object 建不起来时退回 `taskkill /T /F`；子进程输出前后台统一按区域编码解码；提示词不再在 Windows 隐藏后台任务段，工具注册、提示词与错误信息口径一致；界面符号与命令图标全平台统一，去掉 ASCII 回退。
- 命令与步骤：本地 `./tests/run.sh` 全量；CI 跑 `ci.yml` 的 `windows` 作业（启动、工具直调含后台任务探针、假模型对话、打包、汇总）。新增用例「杀 job 带走子进程」两端都跑：POSIX 用 `kill(pid,0)` 复核，Windows 用 `tasklist` 复核。
- 预期依据：`src/aaa/tools/DESIGN.md`（整树回收与解码一致）、`docs/commands.md`「平台」。
- 结果：分支运行 `45591569357` 四个作业全绿；Windows 单测 `Ran 486 tests … OK (skipped=15)`，工具直调里后台任务返回 `job … started` 而非拒绝；POSIX 本地 486 项通过。
- 未覆盖：Windows 真实终端按键与界面观感；外部程序输出编码与系统代码页不一致时的乱码。
- 证据位置：GitHub 运行 `45591569357` 与 `windows-logs` 产物；本节。

### 公式链真实 TeX 验收、SSH 与 Omarchy tmux（2026-11-25）

- 环境：macOS arm64，`.venv` Python 3.13；owner 授权本机安装组件做验证、连接 Omarchy 主机检查 tmux。TeX Live 2026（scheme-minimal + collection-latex + dvipng + standalone + preview）装在 `/tmp/aaa-texlive`（196MB，不进 PATH、不写 `$HOME`，从清华 CTAN 镜像安装共 86 秒）；`latex` 为 pdfTeX 1.40.29，`dvipng` 1.18。
- 变更：修正公式包装——`standalone` 文档类把正文装进盒子，行间公式标记 `\[…\]` 在其中非法，原包装在真实 TeX 下报 `Missing $ inserted`、整条公式链失效；改为 `$\displaystyle …$`，并剥掉公式自带的外层行间标记。新增可选测试 `RealTexTest`（装有 `latex` 与 `dvipng` 才跑，否则跳过），以及包装形态与剥标记的单测。
- 命令与步骤：`./tests/run.sh`；`PATH` 含 TeX 时单独跑 `tests.test_cli_renderers.RealTexTest`；端到端用本地假模型服务驱动真实 `python -m aaa`——先直接调渲染器，再在 REPL 里流式输出两个 `$$` 块，随后输出一个非法公式；打开产物 PNG 目视核对。
- 预期依据：`src/aaa/cli/DESIGN.md`「可插拔外部渲染器」。
- 结果：477 项 OK；ruff 全过。真实 TeX 下：直接渲染 `\frac{a}{b}+\sqrt{x^2+1}=\sum_{i=1}^{n}x_i` 得 260×76 PNG；REPL 内两个合法公式块出 2 张图（1KB、2KB），公式源码未回显，前后文字完好；非法公式回落为源码块且不出图。产物目视正确：分式、根号、带上下限的求和与 `E = mc²` 均无误。反向验证：把包装临时换回 `\[…\]`，真实 TeX 下渲染失败，说明 `RealTexTest` 能抓住这类退化。常规环境下 17 项渲染器测试 OK（`RealTexTest` 跳过）。
- SSH 与 tmux：查到一个限制——ssh 默认不转发 `TERM_PROGRAM`（本机 sshd 的 `AcceptEnv` 只有 `LANG LC_*`），直连远端的 aaa 认不出终端、不会开启扩展键（套 tmux 不受影响）。owner 2026-11-25 决定：不属于产品问题，只在 `docs/commands.md` 说明，不修。本机 SSH 自连测试不做（owner 指示本机连本机不合适）；此前的一次尝试在认证处被拒，其临时 known_hosts 文件已删除。Omarchy 主机只读检查结果见「物理终端」条；测试用唯一临时会话名，未向远端写文件，结束后确认无 tmux 进程残留。
- 未覆盖：「iTerm2 + tmux」真机组合；装在 `/tmp` 的 TeX 重启后消失，未验证重启后的行为（按设计未装即回落源码）。
- 证据位置：本节与 `tests/run.sh` 输出；代码未提交，提交需 owner 指令。

### 公式渲染链与单会话全路径走查（2026-11-25）

- 环境：macOS arm64，`.venv` Python 3.13；owner 指示「剩下的也要做，继续推进」。公式链探查：本机无 latex/dvipng/tex2svg/mathjax/katex/ImageMagick/rsvg/matplotlib，仅有 node 与 mermaid-cli。
- 变更：(1) 渲染器扩成多步流水线——`cli/renderers.py` 新增 `RenderStep`，`RendererSpec.steps` 为命令序列，`available()` 要求整条流水线命令齐全才注册；`render()` 逐步执行，任一步非零退出即停；缓存键改为「流水线 + 源码」。内置登记公式链 `math → latex → dvipng`（公式包成 `standalone` 最小文档）。(2) `split_block` 同时认带语言的代码围栏与 `$$…$$` 公式块，`MarkdownStream.on_code_block` 改用它；块内再含 `$$` 的散文不认。
- 命令与步骤：`./tests/run.sh`；`tests/test_cli_renderers.py` 15 项（在原有 8 项上新增：`$$` 块进钩子并取到内层源码、公式链需两步命令齐全才注册、两步依次执行且源码被包成 TeX 文档、首步失败即停且末步不执行、`$$` 块单行与多行识别、含多个 `$$` 的散文与普通段落不误判）。单会话全路径走查：用本地假模型服务（按最后一条消息回文字、发 `run_shell_command` 工具调用、慢速流）驱动真实 `python -m aaa`（临时 HOME、伪终端 140 列、`TERM_PROGRAM=iTerm.app`），同一会话内依次执行 9 步，连跑两遍。
- 预期依据：`src/aaa/cli/DESIGN.md`「可插拔外部渲染器」、`docs/commands.md` 键位表。
- 结果：475 项 OK；ruff 全过。走查两遍均 9/9——启动进入 REPL；Shift+Enter 插入换行且模型请求数不变；多行括号粘贴不提交；普通一轮对话完成；`/mode workspace-write` 后工具调用先出审批面板、回车后执行出 `approval-ok` 并续跑完成；慢速流中按 Esc 取消本轮；`/help` 面板打开后 Esc 关闭、输入区回到面板下方；`/todos` 面板同上；窗口内双击 Ctrl-C 退出码 0 且写出扩展键还原序列。
- 未覆盖：走查中的按键是向伪终端写入 iTerm2 会发的字节序列，不是 iTerm2 窗口里的物理按键；走查未覆盖 `/fork`、`/redo`、`/edit`、会话恢复与压缩触发。公式链当时只用假命令验证，真实 TeX 验收见上一节。
- 证据位置：本节与 `tests/run.sh` 输出；走查脚本为一次性脚本，未入库；代码未提交，提交需 owner 指令。

### 主题语义 token、加载失败可见、tmux 透传与提示（2026-11-25）

- 环境：macOS arm64，`.venv` Python 3.13，tmux 3.6a；owner 指示「先改能够改的，推进剩下的」。
- 变更：(1) 主题改为语义 token——`cli/ui.py` 用 `TOKENS`/`THEME_TOKENS`（19 个 token）+ `CLASS_TEMPLATES`（类名到样式模板）+ `THEME_CLASS_OVERRIDES`（contrast 8 项、neon 1 项显式覆盖）生成样式表，改配色只动 token，新增界面元素只加一行模板。(2) 扩展加载失败在终端可见——启动摘要点名加载失败的编程式扩展与连接失败的 MCP 插件。(3) tmux 键位提示——`key_input.tmux_extended_keys_hint` 在 tmux 内且 `extended-keys` 未开启时启动即提示怎么修；`docs/commands.md` 的 `Shift+Enter` 说明补上确切的两行配置。
- 命令与步骤：`./tests/run.sh`；`tests/test_cli_theme_tokens.py` 3 项（三主题最终样式串与重构前字面量逐项相等、每主题定义全部 token、模板占位符均为已定义 token 且覆盖不指向不存在的类）；`tests/test_extensions.py` 的 `LoadFailureVisibilityTest`；`tests/test_cli_key_input.py` 的 `TmuxExtendedKeysHintTest` 4 项。tmux 两段端到端——(a) 脚本扮演外层终端，向 tmux 客户端的终端写入 `ESC[27;2;13~`，在默认配置与开启 `extended-keys` 两种配置下各跑一次探针，看窗格内收到的字节；(b) 在真实 tmux 会话里启动 aaa（临时 HOME + 本机假渠道），两种配置下各看一次启动输出是否出现修复提示。
- 预期依据：`src/aaa/cli/DESIGN.md`、`docs/commands.md` 键位表、HANDOFF「物理终端」条。
- 结果：468 项 OK；ruff 全过。(a) 默认配置窗格内收到裸 `CR`，开启后原样收到 `ESC[27;2;13~`；(b) 默认配置启动出现「tmux 未开启 extended-keys」提示，开启后不出现。主题重构由金标准测试确认界面零变化（测试先抓到两处偏差——contrast 表头 token 选错、neon 指针词序——修正后逐项相等）。
- 未覆盖：tmux 透传用脚本模拟外层终端，证明的是 tmux 的转发配置成立，不是「iTerm2 + tmux」的真机组合；WezTerm、ghostty、VS Code、Windows Terminal、SSH 均未真机验证。
- 证据位置：本节与 `tests/run.sh` 输出；代码未提交，提交需 owner 指令。

### 终端内图片与外部渲染器（2026-11-25）

- 环境：macOS arm64，`.venv` Python 3.13；iTerm2（`TERM_PROGRAM=iTerm.app`）；本机装有 mermaid-cli 11.16.0（`mmdc`）；端到端用临时 HOME + 指向本机假渠道/假模型服务的真实 `python -m aaa` 进程（不触真实模型）。
- 变更：`src/aaa/cli/images.py`（环境变量探测、OSC 1337 与 kitty graphics 编码含分块、PNG/GIF/JPEG 尺寸解析、`[图片] 名称 WxH NKB` 文本降级、「整行即存在的图片路径」识别）；`ui.images`、`ui.image_max_kb`、`ui.external_renderers`、`ui.render_timeout` 进键表；`app.py` 三个入口——`/image` 本地预览、工具结果整行图片路径自动渲染、`MarkdownStream.on_code_block` 接管 Mermaid 围栏；`src/aaa/cli/renderers.py`（围栏语言 → 外部命令 → PNG 的规格表、`mmdc` 探测、按「命令 + 源码」哈希缓存、超时与失败返回空）；渲染在工作线程执行，成功出图，失败回落源码块。带转义序列的终端写入改走 `app.output.write_raw`。`docs/commands.md` 与 `cli/DESIGN.md` 同步。
- 命令与步骤：`./tests/run.sh`；`tests/test_cli_images.py` 13 项与 `tests/test_cli_renderers.py` 8 项；PTY 端到端三段——(1) `/image` 一张 380KB 的 PNG，抓原始字节核对 OSC 1337 载荷与原文件逐字节一致、序列后紧跟换行与界面重绘；(2) 假模型流式输出合法 Mermaid 围栏，核对图片上屏且源码不再作为代码块回显、前后文字完好；(3) 假模型输出非法 Mermaid，核对回落为源码块且不出图。
- 预期依据：`src/aaa/cli/DESIGN.md`「终端内图片」「可插拔外部渲染器」。
- 结果：459 项 OK；ruff 全过；端到端 (1)(2)(3) 全部符合预期（合法图 10.9KB PNG，真 `mmdc` 单次渲染约 0.4 秒）。端到端过程中抓到并修复一个真缺陷：`output.write` 会把 `ESC` 换成 `?`，图片序列此前发到终端的是乱码。
- 未覆盖：屏上像素观感未由人眼确认（字节流已核对）；kitty 协议未在 kitty/Ghostty 真机验证；tmux 内按设计直接降级未测透传；公式渲染无内置规格（接口已就绪，缺「一步产出 PNG」的常见命令）。
- 证据位置：本节与 `tests/run.sh` 输出；代码未提交，提交需 owner 指令。

### 扩展生态收口：接口欠账、面板命名空间、作者文档（2026-11-25）

- 环境：macOS arm64，`.venv` Python 3.13，agno 3.1.12。
- 变更：补齐审定接口面的三处欠账——`ctx.settings`（只读视图，未知键返回默认值，无写入口）、`ctx.log`（`aaa.ext.<名>` logger，写入 aaa 日志）、`ctx.register_command`（与 `commands/*.md` 同名字空间、同 `$ARGUMENTS`，文件模板优先，名字经 `[a-z0-9][a-z0-9_-]*` 校验）；`ctx.home` 暴露扩展目录。面板名自动加 `<扩展名>/` 前缀（不同扩展同名可共存，同一扩展重名仍拒绝加载），`/panel` 支持唯一短名。新增作者文档 `docs/extending/extensions.md` 与可运行示例 `docs/extending/examples/hello/`（在测试中实际加载，防止示例腐烂），并在 `docs/extending/README.md` 一览与 `create-extension` 技能表登记。
- 命令：`./tests/run.sh`；`tests/test_extensions.py` 30 项（新增：settings 只读/未知键默认/无 set、日志前缀、命令注册校验与同名拒绝、扩展命令与 md 命令合并且 md 优先、面板短名解析与跨扩展同名、示例扩展全挂载点加载）。
- 预期依据：`src/aaa/extensions/DESIGN.md`、`docs/extending/extensions.md`。
- 结果：420 项 OK；ruff 全过。
- 未覆盖与边界：开发循环仍为「重启生效、无 /reload」；示例扩展未在真实模型会话里跑（只验证装载与注册）。加载失败的终端提示在本节当时未做，已于 2026-11-25 补上（见「主题语义 token、加载失败可见、tmux 透传与提示」节）。前四阶段的遗留未覆盖并入本条：`ext_` 工具走真实 HITL 审批流未端到端测过；`/plugin` 不显示编程扩展的启停；面板逻辑有单测但未起 PTY 走查；提示词块在真实模型下的行为未测；扩展间通信未设计（留待真实需求）。
- 证据位置：本节与 `tests/run.sh` 输出；代码未提交，提交需 owner 指令。

### 工具调用前钩子与审批第三档（2026-11-25）

- 环境：macOS arm64，`.venv` Python 3.13，agno 3.1.12；owner 决定开前置钩子、按建议修确认语义并加会话级放行。
- 变更：`ExtensionContext.intercept_tool(handler)`——注册工具调用前拦截器，`ToolCall`/`ToolDecision` 契约，拒绝以说明作为工具结果；`extensions.loader.tool_guard` 挂 Agno 原生 `Agent(tool_hooks=…)`（装配点，`delegation._rejection` 同款机制），只在有拦截器时挂。契约：只能收紧（不放行需确认的调用、不改参——Agno 的确认暂停在钩子之前），异常或超时（新键 `extensions.hook_timeout`，默认 5 秒）视为拒绝并写日志，同一扩展 3 次失败会话内挂起。修正 `confirm="mode"` 语义为跟随模式确认名单（原实现在 read-only 也询问，偏离审定接口面）。审批加第三档「本会话总是允许」：`AppState.tool_allows`（会话级、不落盘）按工具名放行，`approve_requirements` 先查会话放行再询问；文件改动类工具不提供该档。
- 命令：`./tests/run.sh`；`tests/test_extensions.py` 24 项（新增：mode 确认语义两档、会话放行与文件审阅不记忆、拦截器拒绝/放行/异常三次挂起/超时拒绝、Agent 运行内工具被拦截）。
- 预期依据：`src/aaa/extensions/DESIGN.md` 关键约定「工具调用前拦截」「审批第三档」「确认规则」。
- 结果：413 项 OK；ruff 全过。
- 未覆盖与边界：交互审批三档 UI 未起 PTY 走查（现有审批相关测试全绿，行内三选项不改变高度）；钩子只覆盖主 Agent，委派子 Agent 的工具调用不经拦截（子 Agent 本就不执行需确认的动作）；拦截线程超时后无法终止，只在后台跑完；宪法「成本治理不进运行路径」红线文字未动，owner 表示「或许可以调整」，钩子契约对用途中立，是否改写红线待 owner 明确。
- 证据位置：本节与 `tests/run.sh` 输出；代码未提交，提交需 owner 指令。

### 仓库、CI 与发布门（2026-11-24）

- `main` 已推送；PR #1（Dependabot `setup-uv`）已 squash 合并，合并后 CI run `45210930919` 的 `test`、`secret-scan`、`lint` 全部 success。
- GitHub：`main-protection` / `release-tags` ruleset active，bypass 仅 `LMQH`；`release` environment required reviewer `LMQH`、`can_admins_bypass=false`、部署分支 `main`/`v*`；Actions 默认只读；secret scanning、push protection、Dependabot alerts/security updates 已开启。
- 开发入口：`scripts/aaa-dev.sh` 从 `/tmp` 与 `pi` 目录执行 `--version` 均为 `aaa 0.0.0+dev`；本机 wrapper 为 `~/.local/bin/aaa-dev`。



### 启动动画尾段落定修复与默认时长 2 秒（2026-12-13）

- 环境：macOS arm64，`.venv` Python 3.13，prompt_toolkit 3.0.53；播放链路经 pty.fork 100×30 真彩 PTY 实测字节流。
- 变更：`cli/animations/default.py` 尾段（剩余相位 < 0.5）整幅按落定权重（三次方升到 1）压回静止渐变——此前右下角回绕格会停在品红端、终帧才跳回青色终点；`ui.banner_duration` 默认 3.0 → 2.0 秒（`config/settings.py` 与 `cli/DESIGN.md` 同步），owner 本机 `~/.aaa/config.toml` 显式钉住的 3.0 一并改为 2.0。
- 命令：`unittest tests.test_cli_banner tests.test_cli_settings`；`uvx --offline ruff check`（改动文件）；pty.fork 真彩 PTY 跑 `python -m aaa.cli.banner --duration 2` 抓字节流。
- 预期依据：`src/aaa/cli/DESIGN.md`「默认动画」动效描述。
- 结果：45 项 OK；ruff 全过；末帧右下角落到渐变终点 (0,219,228)，尾段相邻帧色差 < 40、末步 < 5（新增用例 `test_default_animation_tail_settles_without_wrap_snap` 钉住，对旧实现会以 ~285 色差失败）；`load_settings()` 实测读到 2.0 秒。
- 未覆盖：屏上观感未由人眼确认（字节流已核对）；`sharingan` 未动；探针会话曾出现 NO_COLOR/1 位色深降级假象，定位为 agent 会话环境变量所致，与产品无关。
- 证据位置：本节与测试输出；代码未提交，提交需 owner 指令。

### 空岛启动动画（2026-12-14）

- 环境与步骤：macOS arm64，项目 `.venv`，`PYTHONPATH=src:tests .venv/bin/python -m unittest test_cli_banner`；80×24 真彩 PTY 播放 `python -m aaa.cli.banner --animation skyblock --duration 2`。
- 依据与结果：`src/aaa/cli/DESIGN.md`「启动图案与品牌」。30 项通过；真彩终端定格后第 7 行和第 10 行无可见字符，版本号在第 11 行，正常退出。尺寸边界与末帧证据见 `tests/test_cli_banner.py` 的 `test_skyblock_frames_render_with_valid_terminal_colors` 和本节。
- 命名统一与出处（2026-12-14）：展示名「浮空岛」统一改为「空岛」，`skyblock.py` 模块注释注明致敬 Minecraft 经典空岛生存地图 SkyBlock。
- 补全修复（2026-12-14）：`/config` 补全改为层级渐进——`/config ` 只给 start 与 15 个分组（此前一次倾泻 94 项键名）；组名前缀过滤出「组.」；带「.」后按严格前缀列组内键；`start` 主键与动画名候选（展示名与选择器一致，复用 `commands.settings.animation_choices` 抽出的 `_ANIMATION_DESCRIPTIONS`）。`tests/test_cli_menu.py` 断言各级候选集合。另修正 skyblock 标签重复（`skyblock（空岛）` → `空岛`）。
