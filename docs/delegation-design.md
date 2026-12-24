# 委派机制：需求设计

## 目标与范围

主 Agent 可把独立子任务交给 Agno 的 Agent 或 Team 执行，不把子任务的对话过程塞进主会话。`delegate_task` 只派活，`wait_agent` 才等待；不提供进程级隔离或强制终止。

独立 Workflow 已升级为单独编排资产：定义、保存、工具与 CLI 见 [`src/aaa/workflow/DESIGN.md`](../src/aaa/workflow/DESIGN.md)。Agent/Team 委派与 Workflow 的边界是：Agent/Team 是可复用的执行角色/协作体，Workflow 是声明式编排流程；后者可组合私有 Agent/Team、已保存 Agent/Team、共享角色、确定性 command/script、条件/并行/循环/路由与步骤级 HITL。

## 两种委派对象

| 对象 | 用途 | 执行边界 |
|---|---|---|
| Agent | 独立执行一个子任务 | 通过原生后台运行独立子 Agent |
| Team | 多个成员协作完成一个子任务 | 通过原生后台运行 Team，成员协作由 Agno 决定 |

Workflow 不再是 `delegation` 包的 `kind: "workflow"` 定义；旧 Workflow 委派包在注册、保存、发现与 `public:` 读取阶段直接拒绝，不迁移、不兼容，旧 `.scripts` 目录可忽略且不删除。`delegate_task` 仍接受 `workflow:<name>`（文本输入）触发独立 Workflow 的后台运行，结果与 Agent/Team 共用 `wait_agent` 与后台交付。

## 定义、保存与复用

- Agent、Team 可现场定义、直接委派及独立保存。定义默认只在创建会话可见；模型仅在有复用价值时主动提议，用户明确要求保存时直接发起请求。用户确认后保存同一份定义及为其现场创建的私有依赖；公共依赖保留引用，运行时重新解析并检查权限。运行进度、线程和当次审批不随定义保存。
- **保存与执行分别授权。** 模型可先生成草案；最终落盘须经用户确认。批准保存不授予未来运行权限，也不替代具体动作的审批。
- **创建、注册、执行分开。** `register_delegation` 接收一份 `{entry, definitions}`，校验后临时注册整组；`list_delegations` 发现可见入口以及可用模型与工具；`delegate_task` 接收有序 `{ref, input}` 列表。Agno 负责步骤推进，工具不接受未注册的现场定义。
- 注册/保存的 Agent/Team 定义可被独立 Workflow 用 `public:<name>` 引用；保存的 Agent 同步进入共享角色库，角色也可直接作为委派/Workflow 的 agent 身份。

## 调用与执行边界

1. 主会话始终由原生 `Agent.run()` 驱动，暂停后的续跑仍由 Agno 管理。主 Agent 决定何时调用 `delegate_task`，选择委派对象并显式传入任务及必要上下文。
2. `delegate_task` 统一调用 Agno `arun(background=True)`，只回执批次与运行编号。Agno 拥有排队、并发和终态；派发不等结果。`workflow:<name>` 分支把定义交给独立 Workflow 运行器，同样只回执。
3. 每个顶层委派任务使用独立的执行对象与会话身份，不继承主会话历史；Team 成员之间或 Workflow 步骤之间的信息传递由各自的 Agno 执行体管理。子执行对象的工具权限不得高于主会话，同进程不是 OS 沙箱。
4. 委派不转发交互审批。`workspace-write` 档由主会话对 `delegate_task` 确认一次；子代理直接拒绝危险命令、可写范围外的改动及需要用户确认的第三方动作。`read-only` 档子代理只读；`danger-full-access` 不弹确认，危险命令照样拒绝。步骤级 HITL 仅独立 Workflow 的交互式前台 `/workflow run` 可用，后台/委派 Workflow 启动前拒绝 `human_review`。
5. `wait_agent(timeout_ms)` 等发起会话的下一批可用结果，不指定运行编号。默认等 10 秒；每次可指定时长，低于下限托底，高于上限拒绝。结果到达则交回本轮；用户插话或打断则结束等待并沿用既有 CLI 发送或取消规则；超时明确返回，子任务不受影响。后台 Agent/Team 与 Workflow 结果共用信箱。
6. 每项终态只向发起会话交付一次。交互模式打印完成提示，未领取结果在主会话空闲后触发后续轮；主动打断后不自动续跑。非交互模式在 `delegation.timeout` 内收集本批结果；到期仍未确认终态的任务请求取消并标明结果不可用，已完成的结果照常处理，再输出末条结果。切换会话请求取消未完成任务；已落盘结果仍可在原会话查。

## 实现约定

- Team 支持 `coordinate`、`route`、`broadcast`、`tasks`。现场定义的角色和指令由模型决定；模型与工具只能取宿主允许的选项。子工具不包含委派、注册或保存入口。
- Agno 3.1.12 的 `tasks` 在 `execute_task` 后未自动刷新已阻塞的依赖。领队确认前置任务确实成功后，经 Agno 原生 `update_task_status` 更新状态，再执行依赖项；aaa 不改原生任务清单或调度器。
- Agent/Team 支持可选 `sandbox_mode`：经 `narrow_sandbox_policy` 向父策略单向收窄（Team 的 `sandbox_mode` 继续向下约束成员），任何放宽企图在注册与构造期均直接拒绝。
- `save_delegation` 以用户审阅的完整定义为确认对象（弹窗展示入口、类型与定义摘要）；不用审批签名缓存，不自动覆盖。同一份定义保存于 `~/.aaa/data/delegations/`，只保存 Agent/Team；私有依赖不在其他会话的发现列表中单独出现。
- 子任务会话不进主会话索引，不单独归入用量账本。执行超时只请求取消，不承诺强停；原生执行真正退出前仍占用并发名额。

## 批次治理（吸收批次级质量门、摘要预算与实时日志）

- **批量质量门**：`tasks` 数组（两项及以上）在创建任何子执行对象前校验——占位 input（`todo`、`task N`）、未展开模板占位（`{多词}`、`<多词>`）、不足 8 字符的 input 整批拒绝并给出改写指引；重复 input 有意放行（同一问题多解是合法形态）。
- **实时日志**：每批在 `~/.aaa/logs/delegation/<batch_id>/task-<n>.log` 为每个子任务建追加式日志，记录生命周期与每次工具调用及结果首行（工具钩子实现，纯侧信道不碰消息内容，被拒绝的调用同样留痕）；路径随批结果（`live_logs` 与逐项 `live_log`）返回，批跑期间可 `read_file` 或 `tail` 观察。写入永不抛进委派循环，首次写失败即停用该写入器；不做自动清理。
- **摘要预算**：单任务结果超过 `delegation.summary_max_chars`（默认 4000）时截断——保留头 75% 与尾 25%（行对齐），全文落盘为 `task-<n>.summary.md`，页脚给出回读路径；路径随结果项（`summary_spill`）返回。

## 演进方向（owner 2026-11-26、2026-11-27 决断）

**定位**：委派对象是**结构**（Agno 原生 Agent、Team 加输入），结构是一等资产——可确认保存、跨会话复用；这是本机制相对其他 harness 的核心差异，其余部分属主流成熟实现。

**拓扑原则**：委派一律采用星形——子执行对象只与主会话通信，Team 由 Agno 的队长编排成员；不采用子代理间点对点通信。

**待完成的缺口**（本节是清单的唯一维护处；各项相互独立）：

1. 中途干预：提供列出、停止和转向运行中子任务的通道。
2. 进程内 Python 扩展步骤暂不纳入独立 Workflow：受 OS 沙箱保护的 `command` + 随包脚本已覆盖确定性场景；Workflow 的 loop/router/inputs/步骤事件/运行记录已在独立 Workflow 模块实现，详见 [`src/aaa/workflow/DESIGN.md`](../src/aaa/workflow/DESIGN.md)。

**Workflow 相关问题的归属**（只记录，不自行修复上游）：

- Team `tasks` 模式依赖不刷新是 Agno 3.1.12 的上游缺陷，现以队长指令补丁绕开，等上游修复。
- Workflow 的 `Condition` 与 `Loop` / `Router` 均以零依赖 callable 谓词实现，不引入 `cel-python`；Agno 原生 CEL 字符串支持刻意不使用。
- 步骤级事件与运行记录由 Agno 原生事件流/持久化消费，不再由委派层落后重造。

worktree 写隔离、Team 递归语义探索与网关接入见 `docs/memo.md`。

## 验收标准

- 在同一个主 Agent 会话中，能分别委派一个 Agent 任务、一个实际调用成员的 Team 任务；每次结果都回到原主会话，无需切换会话执行体。
- 一次调用提交多个独立任务时，执行时间有重叠且不超出并发上限；部分任务失败时，其余结果仍可用。
- 子任务不会自动收到主会话历史，也不能取得主会话未获授权的能力；子任务的内部过程不会被写成主会话历史。
- 未确认保存时不写入持久存储；确认后，新会话可复用原定义及其私有依赖。例如仅为该 Team 创建的成员不需要重新定义。
- 子任务遇到需要拦截的动作（危险命令、改动可写范围之外）或需要用户确认的第三方工具时，该动作不执行、不弹出子任务审批，主 Agent 收到拒绝原因；读与不需要拦截的动作照常执行。
- 取消、超时和执行完成分别报告；不把停止等待误报为线程退出。
- `delegate_task` 的 `workflow:<name>` 能将文本输入交给已注册独立 Workflow 后台执行，与 `wait_agent` 共用交付；旧 `kind: "workflow"` 委派包被拒绝。
