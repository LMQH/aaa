# runtime — 模块设计

## 边界与目标

装配主 Agent、配置进程日志；不介入 Agno 执行路径。启动与重建按当前模型、权限策略、交互偏好、沙箱实例和记忆引擎装配，新建与续聊只选择会话。

## 拥有者与不变量

- `build_agent` 是主 Agent 的唯一装配入口；内部经 `plan_agent_assembly` 产出不可变 `AgentBlueprint`（统一承接窗口、`SmallModelProfile`、系统指令、技能束、工具归属与压缩参数，同时挂接供 `insight.collect` 经 `blueprint_of` 只读复用），并在一次装配内为委派与 Workflow 构造唯一共享 `ActorFactory`。委派与 Workflow 共用的摘要预算落盘（`budgeted_summary`）与所有者键函数收敛在 `runtime/_subactor_support.py`。
- **工作模式（已实施）**：设计见 [docs/work-mode-design.md](../../../docs/work-mode-design.md)，规格见 [docs/plans/work-mode-spec.md](../../../docs/plans/work-mode-spec.md)。协作模式更名为工作模式，提示词块改为 `<work_mode name="…">`；目标契约并入 `goal` 工作模式状态，移除独立 `<active_goal>` 注入轴。宿主按用户权限、角色工具范围与模式阶段约束取交集，`plan` 与 `goal` 澄清强制只读且只收窄不修改权限配置。模型档位/模型切换安全暂停后重建执行体并保留契约与有效证据，角色身份不热切，恢复暂停目标时检查当前生效角色职责与契约是否兼容、不兼容保持暂停；压缩/恢复/重建后重新注入独立保存的任务状态，不依赖压缩摘要。`judge` 是通用判定模型类型，判定与主执行使用独立调用、上下文且无工具。现行注入规则在实施前保持。
- 切换模型、权限模式、交互偏好、工作模式，或目标条件注入发生变化，均重建执行体，不原地改模型或 fallback 配置；工作模式只改提示词，不改权限轴、交互偏好轴与工具面，也不改会话 id。
- 持久化固定为当前 Agent 的 `~/.aaa/agent/agents/<标识>/data/sessions.db`（`SqliteDb`）；`metadata={"cwd": …}` 写进会话记录，是 `-c` 的目录归属依据。
- 压缩与小窗口/小模型自适应参数全部来自 `context`（`compact_threshold`、`history_runs`、`compaction_budget`、`resolve_small_model_profile`）：开启压缩消息存储/搜索与溢出即压缩，`enforce_min_fold_ratio=False`（对齐 Agno 默认，避免满窗或爆窗时因旧历史/尾轮折叠比低于阈值跳过压缩而锁死）；`offload_tool_results` 按窗口与小模型适配档传入 Agno 原生 `ResultStore(threshold_chars, preview_chars)`（>64k 16k/1.2k、≤64k 8k/800、≤32k 或小模型适配 4k/600）。
- **小模型适配模式（已实施，设计见 [`docs/stop-and-small-model-design.md`](../../../docs/stop-and-small-model-design.md)）**：由 `model.small_model_mode`（`auto`/`on`/`off`，默认 `auto`）与 `model.small_model_window_threshold`（默认 `32768`）决定激活。激活时：`tools_for_policy(core_only=True)` 仅保留核心单兵工具（文件 8 工具 + 前台 shell/PowerShell）并收紧读文件行数/字符与 shell 尾行上限；停装委派、Workflow、Todo、后台作业、MCP、非核心扩展与网页搜索，但**保留用户显式启用的记忆与知识库工具**；不向 Agno 传自动 `skills` 索引（保留宿主 `$skill` 手动触发）；使用紧凑版 `prompts/SYSTEM-compact.md` 与当前权限档一句话约束、`AGENTS.md` 上限收紧至 2k 且跳过扩展提示词块；按 `model.small_model_tool_call_limit`（默认 20，0 不限）传 Agno 原生 `tool_call_limit`。权限轴、审批偏好、OS 沙箱与危险命令守卫零降级。
- `tools_for_policy(policy, settings, *, cwd=None, sandbox=None, changed=None, vision=False)` 按统一工具面装配全部内置工具（写类与命令类工具挂 `requires_confirmation` 暂停，由外层 `boundary.judge` 按双轴策略判定），并把 `SandboxPolicy` 与 `Sandbox` 实例传入工具层。
- 默认提示词覆盖文档、资料、通用命令与代码任务；有项目约定时按发现的项目根读取 `AGENTS.md`。文件夹发现优先识别 Git 工作目录，无 Git 时取最近的 `AGENTS.md` 或 `.aaa/`，向上搜索不加载用户家目录本身，也不改变命令 cwd 或写入边界。
- `runtime/prompts/` 维护内置中文指令：基础指令（身份与工作方式）、当前目录、权限模式与交互偏好说明、按工具裁剪的工具指引。装配顺序固定为：基础指令 → 用户追加 → 项目指令 → 当前目录 → 权限说明 → `<permission_mode>` / `<approval_policy>` / `<sandbox_status>` → shell → PowerShell → 文件与检索 → 后台任务 → 任务清单 → 委派 → Workflow → 工作模式（`<work_mode name="…">`，靠近系统指令末尾以利用近因效应抗工具指引稀释；`default` 不注入，正文来自内置 `prompts/plan-mode.md`、模式文件或扩展注册）→ 当前会话目标（`<active_goal>`：`<condition>` 原文加内置 `prompts/active-goal.md` 的规则，放在最末尾；不属于任何工作模式，仅交互主会话的进行中/暂停目标注入；`prompts/goal-mode.md` 是目标起步与自动续跑指令）。文本传给 Agno `instructions`，不接管系统消息或授权。
- 技能由 Agno 原生 `agno.skills.Skills` 装配（`plugins.build_skills`）：所有来源技能的脚本清单全部可见，除 `scripts/` 外递归纳入 `bin/` 下文件（相对技能根路径，如 `bin/archify.mjs`）。`get_skill_script` 只读（返回脚本正文与绝对路径；`execute=true` 直接拒绝并指向 `run_shell_command`）；`get_skill_instructions` 增加技能目录绝对路径 `skill_path`。用户/项目技能可在 frontmatter 声明 `disable-model-invocation: true` 仅限手动调用：不进系统提示词索引、`get_skill_instructions` 拒绝，只能用 `$<技能名>` 或 `¥<技能名>` 显式触发；内置技能不设该标记，全部允许模型自主调用。脚本执行不存在独立通道，统一经 `run_shell_command` 走既有权限轴与审批、OS 沙箱、超时与输出限制；权限层不感知「技能」概念。来源标签（project/user/builtin）与技能包视图（`PackSkills`）保留不变。
- 主 Agent 装配 `list_delegations`、`register_delegation`、`delegate_task`、`save_delegation`（Agent/Team）与 `list_workflows`、`register_workflow`、`run_workflow`、`save_workflow`（独立 Workflow）。宿主注册表跨同一 CLI 实例的 Agent 重建复用；临时定义按原生 run 的用户与会话隔离，保存只接受本轮 HITL 已确认的原始定义。旧 `kind: "workflow"` 委派包在注册、保存、发现与 `public:` 读取时直接拒绝；Workflow 资产与脚本由 `workflow` 模块管理，运行装配由 `runtime/workflow_runtime.py` 注入模型、工具、权限与沙箱。
- `knowledge` 只经装配点接入：内置是 Agno `Knowledge`（向量库默认 LanceDB、嵌入走 OpenAI 兼容端点，索引按嵌入模型分目录）；外置由 `knowledge.KnowledgeHost` 适配成 `KnowledgeProtocol`，同样传给 `Agent(knowledge=…)`。检索工具由 Agno 原生注入，说明块由 `system_instructions` 合成，`add_knowledge_to_context` 关闭——没有轮前自动注入。
- Agent 只使用应用传入的生效来源：内置保留 Agno 原生 `MemoryManager`（同一 model/db）；外置只借用宿主召回与观察回调，不创建原生 manager；关闭两者都不用。装配不发现、不创建外置引擎。
- 不启用治理策略；知识库只按 `knowledge.source` 装配，关闭时不构造。`add_history_to_context` 与 `num_history_runs` 负责把同会话历史带进下一轮。
- 主对话（`chat`，委派默认同样解析 `chat`）、内置记忆（`memory`）按第 3 层模型类型装配：主 Agent、委派子 Agent 与 Workflow actors 消费表内显式跨渠道有序 `fallback_models` 与条目思考强度；内置 `MemoryManager` 仅消费 `memory` 模型类型首位有效主模型；委派/Workflow 工具每次调用实时读取已生效的模型治理配置（`governance` 可传动态读取器），编辑/清空定义使用的表无需重建主 Agent 即可在下次运行生效；`subagent` 不再是模型类型；定义接受 `llm` 表名（`fast`/`default`/`deep`）与具体 `llm` 模型，空 `deep` 与 `embedding` 模型显式拒绝；共享角色定义可作实例主身份、委派子代理或 Workflow 的 agent actor 调用。
- `fallback_models` 为空时传 `None`，不传空列表。

## 对外接口

- `build_agent(..., skills=None, memory=None, delegation=None, delegation_models=(), workflows=None, extensions=None, sandbox=None, cwd=None, approval="on-request", work_mode="default", collaboration_prompt="", active_goal="") -> Agent`：CLI 提供扩展、技能束、记忆引擎、委派注册表、独立 Workflow 注册表、沙箱实例、交互偏好、当前工作模式提示词与当前会话目标条件段。
- `tools_for_policy(policy, settings, *, cwd=None, sandbox=None, changed=None, vision=False) -> list`：按统一工具面与 `SandboxPolicy` 装配工具，`changed` 是批内共享的改动收集器。
- `setup_logging(settings)`：为 `agno` / `agno-team` / `agno-workflow` 与 `aaa` 配置同一个文件 handler，移除终端 handler 并关闭传播，保证非交互 JSON 输出为纯 JSONL；重复调用不重复挂载；级别取 `log.level`，`AAA_LOG_LEVEL` 可临时覆盖。`strip_agno_terminal_handlers()` 供非交互 JSON 入口直接兜底清除 Agno 默认终端 handler。
- 日志轮转与库告警阈值来自 `log.max_bytes` / `log.db_warn_bytes`；`sessions.db` 超限只告警，不清理。

## 委派与独立 Workflow

- 共享 Agent/Team 装配由 `runtime/actors.py` 的 `ActorFactory` 承担：模型绑定、工具权限钩子（`_guard` / `_unavailable` / 实时日志）、`sandbox_mode` 收窄、Team tasks 指令补丁与模型渠道收集。委派与 Workflow 私有/公开 actor 复用同一实现。
- `delegate_task` 统一挂确认暂停，由 `boundary.judge` 按主会话交互偏好与沙箱可用性判定：沙箱可用时 `on-request` / `never` 免弹窗直接派发，`hitl` 或无沙箱降级且处于受限模式下的 `on-request` 触发批确认（概览/详情两档由 `cli.confirm_detail` 控制）。`ref` 为已注册 Agent/Team 或角色，或 `workflow:<name>` 触发独立 Workflow（文本输入）。
- 委派定义（`agent` / `team`）支持可选 `sandbox_mode`：经 `narrow_sandbox_policy` 向父策略单向收窄（Team 的 `sandbox_mode` 继续约束成员），任何放宽企图在注册与构造期均直接拒绝。旧 Workflow 委派包（`kind: "workflow"`）在注册、保存、发现与 `public:` 读取时直接拒绝；旧 `.scripts` 可忽略。
- 独立 Workflow 的定义、脚本资产与 Agno 装配见 [`src/aaa/workflow/DESIGN.md`](../workflow/DESIGN.md)，运行装配与工具在 `runtime/workflow_runtime.py` / `runtime/workflow_tools.py`：
  - `WorkflowRegistry` 保存于 `WORKFLOWS_DIR`（`<name>.json`、只读 `<name>.scripts/<workflow>/<file>`，SHA-256 防篡改）；临时定义按会话隔离；新增 `workflow.timeout` / `workflow.cancel_poll` / `workflow.summary_max_chars` / `workflow.run_list_limit` 配置。
  - `run_workflow` 支持结构化 `inputs`（声明 `inputs` schema 时校验）或文本输入；与 `delegate_task` 的 `workflow:<name>` 一起通过 Agno `arun(background=True)` 在独立 `workflow-runs.db` 运行；启动前拒绝任何 `human_review`（含嵌套）。结果在共享后台信箱交付，带步骤树、`changed_files`、`refusals` 与预算截断。
  - `save_workflow` 强制 HITL 确认（独立 `workflow_save_approvals` 上下文变量），只接受与临时快照一致的原始定义并拒绝覆盖；摘要展示定义与随包脚本预览。
  - `run_foreground` 供交互式 `/workflow run` 使用：在同一主会话 `SandboxPolicy` 与审批偏好下流式消费 Agno 步骤事件；读取持久化 `StepRequirement` 审批步骤级 `human_review`（确认/输出/迭代审阅与可选用户输入/路由），拒绝按 `on_reject` 处理；经 Agno 原生 `acontinue_run` 续跑，结束后清理脚本 staging。
- Agent、Team、Workflow 统一通过 Agno 后台运行。Agno 独占排队、并发和终态；aaa 从独立 SQLite（委派 `delegation-runs.db`、Workflow `workflow-runs.db`）观察终态，在所属用户与会话的进程内信箱暂存结果。`delegation.background_max_parallel` 默认 32，重启生效；`workflow.timeout`/`workflow.cancel_poll` 控制 Workflow 终态等待与取消轮询。
- `wait_agent(timeout_ms)` 只等信箱到达、用户中断或超时；同轮等待与跨轮交付共用一次领取。同步工具入口在独立工作线程等待，Agno 后台事件循环不被该等待阻塞。主轮停止/插话取消时 Controller 调 `BackgroundDelegation.cancel_owner` 取消当前会话全部后台委派与 Workflow 观察任务，并请求 Agno 原生取消。
- 子代理与后台 Workflow 固定落入 `APPROVAL_NEVER`（彻底静默·越界硬拒）：`JUDGED_TOOLS` 与外部/扩展工具挂 `_guard` 钩子并去掉确认暂停，调 `boundary.judge(..., approval="never", sandbox_available=...)`——允许的直接执行（命令仍走子级 `SandboxPolicy` 的 OS 沙箱），需拦截的（越界写、危险命令、提权、未声明只读外部工具、无沙箱降级命令）一律直接拒绝并把理由回填主 Agent。前台 Workflow 依当前交互偏好询问，拒绝同样回填 `reasons`。
- 结果行携带实际改动路径；同轮领取时同时汇总 `changed_files`、`live_logs`。
- 批量质量门：两项及以上的批量在派出任何子任务之前校验——占位的 input（`todo`、`task N`）、未展开的模板占位、不足 8 个字符的 input 整批拒绝并给出改写指引；同一 input 重复提交有意放行。
- 实时日志：每个委派子任务一个追加式日志（`delegation_live_log.py`，`~/.aaa/logs/delegation/<batch_id>/task-<n>.log`），记下生命周期与每次工具调用及结果首行，被拒绝的调用同样留痕；Workflow 委派任务同样写生命周期，步骤事件由 Agno 事件流保存进运行库。三档全挂，纯侧信道，建不出来或写失败即停用该写入器、不影响委派。路径随批结果（`live_logs` 与结果行的 `live_log`）返回，批跑期间可读。
- 摘要预算：单任务结果超过 `delegation.summary_max_chars` / Workflow 结果超过 `workflow.summary_max_chars`（默认均 4000）时，按头 75% 尾 25% 截取并尽量对齐到整行；首尾以换行分隔，正文不超预算。全文落盘并在结果行带 `summary_spill` 回读路径，不依赖实时日志。
- 用量归因：后台/前台 Workflow run metadata 带 `aaa_parent_session_id` 与 `aaa_model_channels`；`usage.ledger.sync(..., workflow_db=WORKFLOW_RUNS_FILE)` 同时读取主会话库、委派库与 Workflow 库，从 `WorkflowMetrics.steps[*].metrics.details` 提取各模型用量并归到主会话。

## 计划

- 委派演进的缺口清单见 `docs/delegation-design.md`「演进方向」。


