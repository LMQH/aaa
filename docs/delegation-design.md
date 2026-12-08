# 委派机制：需求设计

## 目标与范围

主 Agent 可把独立任务交给 Agno 的 Agent、Team 或 Workflow，不把子任务的对话过程塞进主会话。`delegate_task` 只派活，`wait_agent` 才等待；不提供进程级隔离或强制终止。

## 三种委派对象

| 对象 | 用途 | 执行边界 |
|---|---|---|
| Agent | 独立执行一个子任务 | 通过原生后台运行独立子 Agent |
| Team | 多个成员协作完成一个子任务 | 通过原生后台运行 Team，成员协作由 Agno 决定 |
| Workflow | 按固定步骤执行一个子任务 | 通过原生后台运行 Workflow，步骤由 Agno 推进 |

## 定义、保存与复用

- Agent、Team、Workflow 都可现场定义、直接委派及独立保存。定义默认只在创建会话可见；模型仅在有复用价值时主动提议，用户明确要求保存时直接发起请求。用户确认后保存同一份定义及为它现场创建的私有依赖；公共依赖保留引用，运行时重新解析并检查权限。运行进度、线程和当次审批不随定义保存。
- **保存与执行分别授权。** 模型可先生成 Workflow、技能或插件的草案；最终落盘须经用户确认。批准保存不授予未来运行权限，也不替代具体动作的审批。
- **不把模型临场代码放进主进程，按安全边界组合执行步骤。** Agno 原生 `Workflow` 的 `Step(executor=fn)` 支持纯 Python 函数步骤；但 `aaa` 的声明式委派定义绝不允许把模型临场生成的任意代码放进 `aaa` 主进程执行，也不允许扩大权限。执行步骤支持已解析且授权的 `Agent`、`Team`、`Workflow`，以及零 LLM 的确定性 `command` 步骤（shell 命令或私有随包脚本 `scripts`，经 Agno `Step(executor=..., max_retries=0)` 在 OS 沙箱 + 危险命令守卫子进程中运行），加 `Parallel` / `Condition` 编排结构；随包脚本保存落盘须经 HITL 人工确认。
- **创建、注册、执行分开。** `register_delegation` 接收一份 `{entry, definitions}`，校验后临时注册整组；`list_delegations` 发现可见入口以及可用模型与工具；`delegate_task` 接收有序 `{ref, input}` 列表。Agno 负责步骤推进，工具不接受未注册的现场定义。

## 调用与执行边界

1. 主会话始终由原生 `Agent.run()` 驱动，暂停后的续跑仍由 Agno 管理。主 Agent 决定何时调用 `delegate_task`，选择委派对象并显式传入任务及必要上下文。
2. `delegate_task` 统一调用 Agno `arun(background=True)`，只回执批次与运行编号。Agno 拥有排队、并发和终态；派发不等结果。
3. 每个顶层委派任务使用独立的执行对象与会话身份，不继承主会话历史；Team 成员之间或 Workflow 步骤之间的信息传递由各自的 Agno 执行体管理。子执行对象的工具权限不得高于主会话，同进程不是 OS 沙箱。
4. 委派不转发交互审批。`workspace-write` 档由主会话对 `delegate_task` 确认一次；子代理直接拒绝危险命令、可写范围外的改动及需要用户确认的第三方动作。`read-only` 档子代理只读；`danger-full-access` 不弹确认，危险命令照样拒绝。
5. `wait_agent(timeout_ms)` 等发起会话的下一批可用结果，不指定运行编号。默认等 10 秒；每次可指定时长，低于下限托底，高于上限拒绝。结果到达则交回本轮；用户插话或打断则结束等待并沿用既有 CLI 发送或取消规则；超时明确返回，子任务不受影响。
6. 每项终态只向发起会话交付一次。交互模式打印完成提示，未领取结果在主会话空闲后触发后续轮；主动打断后不自动续跑。非交互模式在 `delegation.timeout` 内收集本批结果；到期仍未确认终态的任务请求取消并标明结果不可用，已完成的结果照常处理，再输出末条结果。切换会话请求取消未完成任务；已落盘结果仍可在原会话查。

## 实现约定

- Team 支持 `coordinate`、`route`、`broadcast`、`tasks`。现场定义的角色和指令由模型决定；模型与工具只能取宿主允许的选项。子工具不包含委派、注册或保存入口。
- Agno 3.1.12 的 `tasks` 在 `execute_task` 后未自动刷新已阻塞的依赖。领队确认前置任务确实成功后，经 Agno 原生 `update_task_status` 更新状态，再执行依赖项；aaa 不改原生任务清单或调度器。
- Workflow 用 Agno `Step`、`Parallel` 和 `Condition` 表达执行、并行和条件分支；循环引用在注册前拒绝。
  - `command` 步骤支持 `command`（命令行，自动注入 `AAA_SCRIPTS_DIR` 等环境变量）与 `script`（直调当前 Workflow 私有 `scripts` 中的脚本，免 shell 转义）二选一，支持 `stdin`（`none`/`previous`/`input`）、`timeout`、`fail_fast` 与单向收窄的 `sandbox_mode`；装配为 `Step(executor=..., max_retries=0)`，固定落 `APPROVAL_NEVER`，受限模式走 OS 沙箱 + `boundary.judge` 危险命令拦截，无沙箱降级硬拒。
  - 随包脚本 `scripts`（单脚本 ≤ 64 KiB、单 Workflow ≤ 16 个 / 总计 ≤ 256 KiB）临时试跑时物化到 `~/.aaa/data/delegations/.staging/<token>/`（位于 OS 沙箱只读保护区域，运行结束自动清理），经 `save_delegation` HITL 确认后原子落盘至 `~/.aaa/data/delegations/<entry>.scripts/<workflow>/<file>`（`0444` 只读），运行前做 SHA-256 防篡改校验。
  - `Condition` 谓词支持 `equals`（精确匹配，兼容首尾空白）、`status`（`succeeded` / `failed`，按前序 `StepOutput.success` 判定）与 `contains`（子串包含）三选一；前序步骤被跳过时求值为 `False`。
- `save_delegation` 以用户审阅的完整定义为确认对象（弹窗展示入口、命令步骤与随包脚本正文预览，`Ctrl-O` 看全文）；不用审批签名缓存，不自动覆盖。同一份定义可保存于 `~/.aaa/data/delegations/`，私有依赖与随包脚本不在其他会话的发现列表中单独出现。
- 子任务会话不进主会话索引，不单独归入用量账本。执行超时只请求取消，不承诺强停；原生执行真正退出前仍占用并发名额。

## 批次治理（吸收批次级质量门、摘要预算与实时日志）

- **批量质量门**：`tasks` 数组（两项及以上）在创建任何子执行对象前校验——占位 input（`todo`、`task N`）、未展开模板占位（`{多词}`、`<多词>`）、不足 8 字符的 input 整批拒绝并给出改写指引；重复 input 有意放行（同一问题多解是合法形态）。
- **实时日志**：每批在 `~/.aaa/logs/delegation/<batch_id>/task-<n>.log` 为每个子任务建追加式日志，记录生命周期与每次工具调用及结果首行（工具钩子实现，纯侧信道不碰消息内容，被拒绝的调用同样留痕）；路径随批结果（`live_logs` 与逐项 `live_log`）返回，批跑期间可 `read_file` 或 `tail` 观察。写入永不抛进委派循环，首次写失败即停用该写入器；不做自动清理。
- **摘要预算**：单任务结果超过 `delegation.summary_max_chars`（默认 4000）时截断——保留头 75% 与尾 25%（行对齐），全文落盘为 `task-<n>.summary.md`，页脚给出回读路径；路径随结果项（`summary_spill`）返回。

## 演进方向（owner 2026-11-26、2026-11-27 决断）

**定位**：委派对象是**结构**（Agno 原生 Agent、Team、Workflow 加输入），结构是一等资产——可确认保存、跨会话复用；这是本机制相对其他 harness 的核心差异，其余部分属主流成熟实现。

**拓扑原则**：委派一律采用星形——子执行对象只与主会话通信，Team 由 Agno 的队长编排成员；不采用子代理间点对点通信。

**待完成的缺口**（本节是清单的唯一维护处；各项相互独立）：

1. 中途干预：提供列出、停止和转向运行中子任务的通道。
2. `Condition` 可选接入 CEL 表达式：待确认是否引入 `cel-python` 依赖后再实施（当前环境 `CEL_AVAILABLE=False`；零依赖的 `status` / `contains` / `equals` 谓词已实现）。
3. 消费 Agno 原生步骤事件：`StepStartedEvent`、`StepProgressEvent`、`StepCompletedEvent` 与成员级启停事件进实时日志。

**Workflow 相关问题的归属**（只记录，不自行修复上游）：

- Team `tasks` 模式依赖不刷新是 Agno 3.1.12 的上游缺陷，现以队长指令补丁绕开，等上游修复。
- `Condition` 当前以零依赖的 `equals`/`status`/`contains` 谓词实现；Agno 原生支持 CEL 表达式但需额外安装 `cel-python`。
- 进程内 Python 扩展步骤暂不纳入：受 OS 沙箱保护的 `command` + 随包脚本已覆盖确定性场景，步骤按 `kind` 分派保留未来增量空间。
- 步骤级可观测同样不是上游缺陷：Agno 原生提供步骤与成员级事件，本项目尚未消费。

worktree 写隔离、Team 递归语义探索与网关接入见 `docs/memo.md`。


## 验收标准

- 在同一个主 Agent 会话中，能分别委派一个 Agent 任务、一个实际调用成员的 Team 任务和一个实际运行步骤的 Workflow 任务；每次结果都回到原主会话，无需切换会话执行体。
- 一次调用提交多个独立任务时，执行时间有重叠且不超出并发上限；部分任务失败时，其余结果仍可用。
- 子任务不会自动收到主会话历史，也不能取得主会话未获授权的能力；子任务的内部过程不会被写成主会话历史。
- 未确认保存时不写入持久存储；确认后，新会话可复用原定义及其私有依赖。例如仅为该 Workflow 创建的 Team 不需要重新定义。
- 子任务遇到需要拦截的动作（危险命令、改动可写范围之外）或需要用户确认的第三方工具时，该动作不执行、不弹出子任务审批，主 Agent 收到拒绝原因；读与不需要拦截的动作照常执行。
- 取消、超时和执行完成分别报告；不把停止等待误报为线程退出。

## 概念验证（POC）

离线 POC 已验证：不改主循环即可从线程调用原生 Agent、Team 和嵌套 Workflow；取消须由外层委派工具显式转发给子执行对象。

1. 用同一最小流程引用一个 Agent、一个实际调用成员的 Team、一个至少执行一步的嵌套 Workflow。由主 Agent 调用 `delegate_task`，用步骤输出与原生执行记录确认三类对象确实运行、结果回到原主会话，不以构造成功或返回一句成功作为通过。
2. 先临时注册并运行；验证新会话看不到未保存的定义。保存原定义后，在新会话发现并重新运行，核对两次使用的是同一份流程定义。
3. 提交引用未知对象或非上述三类执行能力的定义，确认注册失败且没有启动步骤。

POC 使用隔离环境与临时存储；不要求接入正式 CLI、配置或账本。
