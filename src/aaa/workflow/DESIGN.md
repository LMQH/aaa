# workflow — 模块设计

独立 Workflow 资产：声明式定义、注册表与 Agno 装配。执行推进始终由 Agno 原生 `Workflow` / `Step` / `Loop` / `Router` / `Condition` / `Parallel` / `HumanReview` / `continue_run` 负责；本模块只做定义校验、脚本资产治理与装配。

## 边界与不变量

- **资产独立**：Workflow 拥有独立定义、注册表、脚本目录与运行库；Agent/Team 委派包不携带 Workflow。旧 `kind: "workflow"` 委派包在注册、保存、发现与 `public:` 读取时直接拒绝，不迁移、不兼容，旧 `.scripts` 目录忽略且不自动删除。
- **代码不进主进程**：模型生成的确定性逻辑只允许 `command` 与私有 `scripts`，经 Agno `Step(executor=..., max_retries=0)` 在 OS 沙箱 / 危险命令守卫约束的子进程中运行。禁止任意 Python executor、动态导入、CEL 或 callable 字符串。
- **私有/公共边界**：`public:<name>` 只引用已保存 Agent/Team（共享角色可作为 agent 回退）；私有 `actors` 随 Workflow 定义保存，不进入委派发现；子 workflow 只能引用私有 `actors` 中的 `workflow`。
- **保存与执行分开授权**：模型可注册临时定义并试跑；`save_workflow` 必须经人工 HITL 确认同一份快照，不覆盖已保存资产；批准保存不授予未来运行权限。
- **单向收窄**：Workflow / actor / command / 嵌套 workflow 的 `sandbox_mode` 只能在父策略上收窄，放宽在注册期与装配期均拒绝。
- **后台与前台分开**：后台工具/委派运行固定 `APPROVAL_NEVER`，启动前拒绝任何 `human_review`（含嵌套）；步骤级 HITL 只允许交互式前台 `/workflow run`，继承主会话 `SandboxPolicy` 与审批偏好，暂停后由 Agno 原生 `continue_run` / `acontinue_run` 续跑。

## 定义与校验（`definition.py`）

顶层定义 `{name, description?, inputs?, actors?, scripts?, sandbox_mode?, steps}`；名称匹配 `[a-z0-9][a-z0-9_-]*`，字段多余或缺失直接拒绝。

- **actors**：`{名称: {kind, ...}}`，kind 为 `agent`、`team` 或 `workflow`。agent/team 字段与原委派一致（`instructions`、`mode`/`members`、`model`、`tools`、`sandbox_mode`、`description`）；team 成员只引用 agent（私有 agent、`public:<已保存 agent>` 或共享角色）。嵌套 workflow actor 含 `steps`、可选 `scripts`/`description`/`sandbox_mode`。存在未被引用的 actor 或没有入口步骤时拒绝；私有 workflow 循环引用拒绝；每个 Workflow 步骤树内步骤名唯一（router 分支名与合成 else 名一并占名）。
- **步骤**：`agent` / `team` / `workflow`（均需 `ref`）、`command`、`condition`、`parallel`、`loop`、`router`。所有步骤可带 `human_review`。
  - `command`：`command` 与 `script` 二选一；脚本名必须在当前 Workflow `scripts` 中；`args`/`interpreter` 仅配 script；`.py`/`.sh` 可推断解释器，其余需显式指定；`stdin` 为 `none`/`previous`/`input`；`timeout` 正数；`fail_fast` 布尔；`sandbox_mode` 收窄。
  - `condition`：`after` 指向当前路径已出现的步骤；`equals` / `status`（`succeeded`|`failed`）/ `contains` 恰好一项；`then` 非空、`else` 可选；前序被跳过时谓词为 `False`。
  - `loop`：必须提供正整数 `max_iterations`；`steps` 非空；可选 `end_condition` 使用同一谓词集，对最后一次迭代输出求值并编译为 Agno callable；不支持 CEL 字符串。
  - `router`：`after` 指向已出现步骤；`routes` 非空，每项 `{name, when, steps}`，`when` 为同一谓词集；`else` 可选；`selector` 编译为 callable，按顺序匹配第一条命中的分支，无命中走 `else`（若有），否则返回空分支。分支包装为 Agno `Steps(name=route_name)`，合成默认分支名为 `<router>__else`。
  - `human_review`：字段子集与 Agno `HumanReview` 对齐（确认/用户输入/输出审阅/迭代审阅、消息、on_reject/on_error/on_timeout、max_retries、timeout、路由多选）；按组件类型校验支持范围（`condition`/`parallel` 限制字段，`parallel` 不支持任何暂停字段，`loop` 仅确认与迭代审阅）。`has_human_review` 递归检查全部步骤树与私有嵌套 workflow，用于后台/委派启动前拒绝。
- **inputs JSON Schema 子集**：顶层 `type: "object"`，支持 `properties`、`required`、`additionalProperties`（false 时禁止额外字段）、`description`/`title`/`default`、原始类型 `string`/`integer`/`number`/`boolean`/`array`/`object`/`null` 及 `[类型, "null"]`、`enum`/`const`、数值上下界、字符串长度与 `pattern`、数组 `items`/`minItems`/`maxItems`。编译为独立 Pydantic 模型挂到 `Workflow.input_schema`；`validate_inputs` 返回规范化字典（避免不同编译模型实例的 `isinstance` 冲突），无 schema 时输入必须为文本。不支持的关键字或类型在注册期拒绝。
- **scripts**：文件名 `[A-Za-z0-9][A-Za-z0-9._-]*`、禁止 `..`、忽略大小写唯一；非空 UTF-8、无 NUL；单脚本 ≤ 64 KiB、单 Workflow ≤ 16 个、合计 ≤ 256 KiB。脚本作用域限于声明的 Workflow（入口或对应嵌套 workflow actor）。
- **校验回调**：`validate_definition` 通过注入的 `check_public`（保存的 Agent/Team 包与共享角色）、`check_actor`（模型/工具/沙箱）与 `check_sandbox` 完成，不依赖 runtime 模块，避免循环依赖。

## 注册表与脚本资产（`registry.py`）

- 路径：`WORKFLOWS_DIR/<name>.json` 与 `WORKFLOWS_DIR/<name>.scripts/<workflow_name>/<file>`，其中 `<workflow_name>` 为入口 Workflow 名或嵌套 workflow actor 名；运行库 `WORKFLOW_RUNS_FILE`（`workflow-runs.db`）。
- 临时定义存 `temporary[(user_id, session_id, name)]`，按 run 用户与会话隔离；重名（临时或已保存）拒绝。
- `save` 要求与临时快照逐字节规范化一致；在目录内 staging 写入 JSON 与全部只读脚本（`0444`），`os.replace` 脚本目录并 hardlink JSON 原子落盘；任一步失败清理半成品；拒绝覆盖已有文件或脚本目录。
- `materialize_scripts`：
  - 已保存资产返回 `<saved>.scripts/<workflow_name>` 并逐文件比对 SHA-256，缺失/篡改明确报“校验失败”；
  - 临时定义物化到 `.staging/<token>/<workflow_name>`（`0444`），返回清理回调；装配失败与运行结束均清理。
- 发现列表返回 `{name, description, saved}`；损坏文件跳过。

## 装配（`assembly.py`）

`assemble_workflow` 由 runtime 注入 factory（模型绑定、工具权限钩子、沙箱实例、审批回调、`build_private_agent/team` 与 `build_external_actor`）：

- 入口与嵌套 workflow 均构造 Agno `Workflow(telemetry=False, store_events=True)`，嵌套 Workflow 不带独立 `db`，由外层运行持有；入口声明 `inputs` 时编译 `input_schema`。
- `agent` / `team` 步骤包装为 `Step(name, agent=/team=, human_review=)`；嵌套 `workflow` 步骤包装为 `Step(name, workflow=, human_review=)`；`command` 为 `Step(executor=..., max_retries=0, human_review=)`；`parallel` 为 `Parallel`；`condition` 为 `Condition(evaluator=...)`；`loop` 为 `Loop(end_condition=...)`；`router` 为 `Router(selector=..., choices=[Steps...])`。
- **command 执行器**：检查父运行取消；`command` 经 `boundary.judge(..., approval=...)` 危险命令/策略门控；`script` 在受限模式无 OS 沙箱时硬拒；受限模式走注入 `Sandbox.run`，全权限走直接受控子进程（超时杀进程组）；环境注入 `AAA_WORKFLOW_NAME`/`AAA_STEP_NAME`/`AAA_SCRIPTS_DIR`；按 `tools.shell_output_bytes` / `tools.shell_tail` 截断输出；失败返回 `success=False, error=exit_code=..., stop=fail_fast`。后台固定 `APPROVAL_NEVER`；前台允许按审批偏好询问（拒绝记入 `reasons` 并停止该步骤）。
- 结果步骤树由 `step_result` 转为 `{name, success, content, error?, steps?}`；步骤事件由 Agno 原生事件流保存（`store_events=True`）并在前台按事件回显。

## 运行期（`runtime/workflow_runtime.py` 与 `runtime/workflow_tools.py`）

- `WorkflowRuntime` 组合 `WorkflowRegistry`、`DelegationRegistry`、`ActorFactory`、`ModelBinder` 与注入的 `tools_for_policy`：
  - `check_public` 校验保存的 Agent/Team（`delegation_registry.validate(..., parent_mode=...)`）与共享角色（角色仅可作为 agent）；
  - 私有 actor 与公开 Agent/Team 共用 `ActorFactory` 的工具权限钩子/模型绑定/沙箱收窄；
  - `prepare` 解析定义、校验、装配并收集 `reasons` / `channels` / `cleanup`；
  - `submit` 先校验输入与 `has_human_review`，再提交后台运行：使用 `BackgroundDelegation` 的 workflow 分支写入 `workflow-runs.db`，run metadata 带 `aaa_parent_session_id` 与 `aaa_model_channels`；结果含 `steps`、`refusals`、`changed_files`、预算截断与 `summary_spill`；终态用量从 `WorkflowMetrics.steps[*].metrics.details` 提取，账本同步按 `workflow_db` 归因主会话。
  - `run_foreground` 在调用方提供的 SQLite 上流式运行：消费 Agno 事件回调；暂停时读取持久化 `StepRequirement`，确认类步骤走审批回调，拒绝按 `on_reject` 处理；`requires_user_input` / 路由选择由调用方回调收集；使用 Agno 原生 `acontinue_run` 续跑直到终态；清理脚本 staging。
- 工具族：
  - `list_workflows`（只读）、`register_workflow`（临时注册）、`run_workflow`（结构化输入或文本输入的后台运行，回执只给 run_id）、`save_workflow`（强制 HITL 确认，独立 `workflow_save_approvals` 上下文变量，按精确 `signature` 放行）。
  - `delegate_task` 保留 `workflow:<name>`（文本输入）触发后台 Workflow；`wait_agent` 同时领取 Agent/Team 与 Workflow 后台结果。
  - `run_workflow` 与其他工具一样受 `boundary.judge` / `PASSIVE_BUILTIN_TOOLS` / `ALWAYS_ASK` 与主会话审批策略约束；`save_workflow` 在审批决议处展示定义摘要与脚本预览。

## 前台 CLI（`cli/commands/workflow.py`）

`/workflow [list | show <名> | run <名> [输入] | runs [名称|run_id]]`：
- `run` 解析结构化 JSON 输入或文本，构造继承当前主会话 sandbox policy / approval / sandbox 的 runtime 与交互式 emitter；在工作线程中执行事件循环避免阻塞 REPL 事件循环，步骤事件实时回显；暂停审批经 emitter `ask_approval` / 输入回调收集；结果直接打印并写入 `workflow-runs.db`；非交互模式使用 `PlainEmitter`（审批一律拒绝）。
- `runs` 查询当前会话拥有者的运行记录，显示状态、工作流、run_id、内容首行；带 run_id/前缀时展开内容与步骤树。

## 不变量与边界

- 后台/委派运行含任何会暂停的 `human_review`（含私有嵌套 workflow）在创建运行前拒绝；前台暂停使用 Agno 持久化 pause/continue 状态，不自行保存步骤状态。
- `public:` 不能引用旧 Workflow 委派包；旧 `.scripts` 可忽略但不删除。
- Workflow 注册发现不进入 `list_delegations` 条目；Agent/Team 委派发现不进入 `list_workflows` 条目。
- 运行脚本目录位于 `~/.aaa` 下（OS 沙箱只读保护区域），临时 staging 由运行结束清理；`.staging` 空目录可保留。
