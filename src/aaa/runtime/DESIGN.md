# runtime — 模块设计

## 边界与目标

装配主 Agent、配置进程日志；不介入 Agno 执行路径。启动与重建按当前模型、权限策略、交互偏好、沙箱实例和记忆引擎装配，新建与续聊只选择会话。

## 拥有者与不变量

- `build_agent` 是主 Agent 的唯一装配入口。
- **工作模式（已实施）**：设计见 [docs/work-mode-design.md](../../../docs/work-mode-design.md)，规格见 [docs/plans/work-mode-spec.md](../../../docs/plans/work-mode-spec.md)。协作模式更名为工作模式，提示词块改为 `<work_mode name="…">`；目标契约并入 `goal` 工作模式状态，移除独立 `<active_goal>` 注入轴。宿主按用户权限、角色工具范围与模式阶段约束取交集，`plan` 与 `goal` 澄清强制只读且只收窄不修改权限配置。模型档位/模型切换安全暂停后重建执行体并保留契约与有效证据，角色身份不热切，恢复暂停目标时检查当前生效角色职责与契约是否兼容、不兼容保持暂停；压缩/恢复/重建后重新注入独立保存的任务状态，不依赖压缩摘要。`judge` 是通用判定模型类型，判定与主执行使用独立调用、上下文且无工具。现行注入规则在实施前保持。
- 切换模型、权限模式、交互偏好、工作模式，或目标条件注入发生变化，均重建执行体，不原地改模型或 fallback 配置；工作模式只改提示词，不改权限轴、交互偏好轴与工具面，也不改会话 id。
- 持久化固定为当前 Agent 的 `~/.aaa/agent/agents/<标识>/data/sessions.db`（`SqliteDb`）；`metadata={"cwd": …}` 写进会话记录，是 `-c` 的目录归属依据。
- 压缩参数全部来自 `context`（其值来自 `config.toml`）：阈值 `compact_threshold(window, settings)`、`uncompacted_runs=history_runs(settings)`、预算 `compaction_budget(settings)`，并开启压缩消息存储/搜索与溢出即压缩。
- `tools_for_policy(policy, settings, *, cwd=None, sandbox=None, changed=None, vision=False)` 按统一工具面装配全部内置工具（写类与命令类工具挂 `requires_confirmation` 暂停，由外层 `boundary.judge` 按双轴策略判定），并把 `SandboxPolicy` 与 `Sandbox` 实例传入工具层。
- `runtime/prompts/` 维护内置中文指令：基础指令（身份与工作方式）、当前目录、权限模式与交互偏好说明、按工具裁剪的工具指引。装配顺序固定为：基础指令 → 用户追加 → 项目指令 → 当前目录 → 权限说明 → `<permission_mode>` / `<approval_policy>` / `<sandbox_status>` → shell → PowerShell → 文件与检索 → 后台任务 → 任务清单 → 委派 → 工作模式（`<work_mode name="…">`，靠近系统指令末尾以利用近因效应抗工具指引稀释；`default` 不注入，正文来自内置 `prompts/plan-mode.md`、模式文件或扩展注册）→ 当前会话目标（`<active_goal>`：`<condition>` 原文加内置 `prompts/active-goal.md` 的规则，放在最末尾；不属于任何工作模式，仅交互主会话的进行中/暂停目标注入；`prompts/goal-mode.md` 是目标起步与自动续跑指令）。文本传给 Agno `instructions`，不接管系统消息或授权。
- 技能由 Agno 原生 `agno.skills.Skills` 装配（`plugins.build_skills`）：所有来源技能的脚本清单全部可见，除 `scripts/` 外递归纳入 `bin/` 下文件（相对技能根路径，如 `bin/archify.mjs`）。`get_skill_script` 只读（返回脚本正文与绝对路径；`execute=true` 直接拒绝并指向 `run_shell_command`）；`get_skill_instructions` 增加技能目录绝对路径 `skill_path`。用户/项目技能可在 frontmatter 声明 `disable-model-invocation: true` 仅限手动调用：不进系统提示词索引、`get_skill_instructions` 拒绝，只能用 `$<技能名>` 或 `¥<技能名>` 显式触发；内置技能不设该标记，全部允许模型自主调用。脚本执行不存在独立通道，统一经 `run_shell_command` 走既有权限轴与审批、OS 沙箱、超时与输出限制；权限层不感知「技能」概念。来源标签（project/user/builtin）与技能包视图（`PackSkills`）保留不变。
- 主 Agent 装配 `list_delegations`、`register_delegation`、`delegate_task`、`save_delegation`。宿主注册表跨同一 CLI 实例的 Agent 重建复用；临时定义按原生 run 的用户与会话隔离，保存只接受本轮 HITL 已确认的原始定义。
- `knowledge` 只经装配点接入：内置是 Agno `Knowledge`（向量库默认 LanceDB、嵌入走 OpenAI 兼容端点，索引按嵌入模型分目录）；外置由 `knowledge.KnowledgeHost` 适配成 `KnowledgeProtocol`，同样传给 `Agent(knowledge=…)`。检索工具由 Agno 原生注入，说明块由 `system_instructions` 合成，`add_knowledge_to_context` 关闭——没有轮前自动注入。
- Agent 只使用应用传入的生效来源：内置保留 Agno 原生 `MemoryManager`（同一 model/db）；外置只借用宿主召回与观察回调，不创建原生 manager；关闭两者都不用。装配不发现、不创建外置引擎。
- 不启用治理策略；知识库只按 `knowledge.source` 装配，关闭时不构造。`add_history_to_context` 与 `num_history_runs` 负责把同会话历史带进下一轮。
- 主对话（`chat`，委派默认同样解析 `chat`）、内置记忆（`memory`）按第 3 层模型类型装配：主 Agent 与委派子 Agent 消费表内显式跨渠道有序 `fallback_models` 与条目思考强度；内置 `MemoryManager` 仅消费 `memory` 模型类型首位有效主模型；委派工具（`list_delegations`/`register_delegation`/`delegate_task`）每次调用实时读取已生效的模型治理配置（`governance` 可传动态读取器），编辑/清空委派定义使用的表无需重建主 Agent 即可在下次委派生效；`subagent` 不再是模型类型；委派定义接受 `llm` 表名（`fast`/`default`/`deep`）与具体 `llm` 模型，空 `deep` 与 `embedding` 模型显式拒绝；共享角色定义可作实例主身份或委派子代理调用。
- `fallback_models` 为空时传 `None`，不传空列表。

## 对外接口

- `build_agent(..., skills=None, memory=None, delegation=None, delegation_models=(), extensions=None, sandbox=None, cwd=None, approval="on-request", work_mode="default", collaboration_prompt="", active_goal="") -> Agent`：CLI 提供扩展、技能束、记忆引擎、委派注册表、沙箱实例、交互偏好、当前工作模式提示词与当前会话目标条件段。
- `tools_for_policy(policy, settings, *, cwd=None, sandbox=None, changed=None, vision=False) -> list`：按统一工具面与 `SandboxPolicy` 装配工具，`changed` 是批内共享的改动收集器。
- `setup_logging(settings)`：为 `agno` / `agno-team` / `agno-workflow` 与 `aaa` 配置同一个文件 handler，移除终端 handler 并关闭传播，保证非交互 JSON 输出为纯 JSONL；重复调用不重复挂载；级别取 `log.level`，`AAA_LOG_LEVEL` 可临时覆盖。`strip_agno_terminal_handlers()` 供非交互 JSON 入口直接兜底清除 Agno 默认终端 handler。
- 日志轮转与库告警阈值来自 `log.max_bytes` / `log.db_warn_bytes`；`sessions.db` 超限只告警，不清理。

## 委派

- `delegate_task` 统一挂确认暂停，由 `boundary.judge` 按主会话交互偏好与沙箱可用性判定：沙箱可用时 `on-request` / `never` 免弹窗直接派发，`hitl` 或无沙箱降级且处于受限模式下的 `on-request` 触发批确认（概览/详情两档由 `cli.confirm_detail` 控制）。
- 委派定义（`agent` / `team` / `workflow` 及 `command` 步骤）支持可选 `sandbox_mode` 字段：经 `narrow_sandbox_policy` 向父策略单向收窄（Team 与 Workflow 的 `sandbox_mode` 继续向下约束成员与步骤），任何放宽企图在注册与构造期均直接拒绝。
- Workflow 确定性步骤与条件增强：支持 `kind: "command"`（`command` 命令行与 `script` 随包脚本直调二选一，装配为 Agno `Step(executor=..., max_retries=0)`，经 `boundary.judge(..., APPROVAL_NEVER)` + OS 沙箱在子进程运行，实时日志记录启停与退出码）；私有随包脚本 `scripts` 临时试跑物化于 `DELEGATIONS_DIR/.staging/<token>/` 并在后台观察结束 `finally` 清理，经 `save_delegation` HITL 审阅弹窗确认后原子落盘为只读 `<entry>.scripts/<wf>/<file>` 并在运行前校验 SHA-256；`Condition` 支持 `equals` / `status`（`succeeded`|`failed`）/ `contains` 三选一谓词。详细规格留存 [`docs/plans/workflow-command-step-spec.md`](../../../docs/plans/workflow-command-step-spec.md)。
- Agent、Team、Workflow 统一通过 Agno `arun(background=True)` 派发。Agno 独占排队、并发和终态；aaa 从独立 SQLite 观察终态，在所属用户与会话的进程内信箱暂存结果。`delegation.background_max_parallel` 默认 32，重启生效。
- `wait_agent(timeout_ms)` 只等信箱到达、用户中断或超时；同轮等待与跨轮交付共用一次领取。同步工具入口在独立工作线程等待，Agno 后台事件循环不被该等待阻塞。
- 子代理固定落入 `APPROVAL_NEVER`（彻底静默·越界硬拒）：`JUDGED_TOOLS` 与外部/扩展工具挂 `_guard` 钩子并去掉确认暂停，调 `boundary.judge(..., approval="never", sandbox_available=...)`——允许的直接执行（命令仍走子级 `SandboxPolicy` 的 OS 沙箱），需拦截的（越界写、危险命令、提权、未声明只读外部工具、无沙箱降级命令）一律直接拒绝并把理由回填主 Agent。
- 结果行携带实际改动路径；同轮领取时同时汇总 `changed_files`、`live_logs`。
- 批量质量门：两项及以上的批量在派出任何子任务之前校验——占位的 input（`todo`、`task N`）、未展开的模板占位、不足 8 个字符的 input 整批拒绝并给出改写指引；同一 input 重复提交有意放行。
- 实时日志：每个子任务一个追加式日志（`delegation_live_log.py`，`~/.aaa/logs/delegation/<batch_id>/task-<n>.log`），记下生命周期与每次工具调用及结果首行，被拒绝的调用同样留痕；只记委派定义里声明的工具，Team 与 Workflow 自带的原生工具不记。三档全挂，纯侧信道，建不出来或写失败即停用该写入器、不影响委派。路径随批结果（`live_logs` 与结果行的 `live_log`）返回，批跑期间可读。
- 摘要预算：单任务结果超过 `delegation.summary_max_chars`（默认 4000）时，按头 75% 尾 25% 截取并尽量对齐到整行；首尾以换行分隔，正文不超预算。批次目录可写时，全文落盘为 `task-<n>.summary.md`，结果行带 `summary_spill` 回读路径，不依赖实时日志。

## 计划

- 委派演进的缺口清单见 `docs/delegation-design.md`「演进方向」。


