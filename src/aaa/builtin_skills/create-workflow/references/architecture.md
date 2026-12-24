# 架构与安全边界

向用户解释执行边界或核对设计约束时阅读。

1. **Agno 3.1.12 拥有执行推进**：
   - `Workflow` 由 Agno 原生推进 `Step`、`Parallel`、`Condition`、`Loop`、`Router`、嵌套 Workflow 与 `HumanReview` 暂停/续跑（`continue_run` / `acontinue_run`），步骤输入输出经 Agno 原生 `StepInput` / `StepOutput` 流转。
   - Agno 原生 `Step(executor=fn)` 支持纯 Python 函数步骤；`Loop`/`Router`/`Condition` 原生支持 callable 或 CEL 字符串。
2. **aaa 拥有安全装配与资产治理**：
   - **核心红线**：模型临场生成的任意代码不进入 `aaa` 主进程执行（禁 `exec` / `eval` / 动态导入、禁用任意 Python executor、禁用 CEL 字符串与 callable 字符串），避免绕过 OS 沙箱、读取 `~/.aaa/secret.yaml` 或破坏主进程状态。
   - **确定性步骤的落地方式**：声明式 Workflow 的 `kind: "command"` 步骤执行命令行或私有随包脚本 `scripts`。aaa 在装配点把它翻译成 Agno 原生 `Step(executor=..., max_retries=0)`，在独立子进程中运行：
     - 受限模式（`read-only` / `workspace-write`）下强制走 OS 沙箱（macOS Seatbelt / Linux bwrap）与危险命令守卫；
     - 后台/委派固定 `ApprovalPolicy=never`（不弹交互审批，越界写、危险命令或无沙箱降级直接拒绝并写入 `refusals`）；只有交互式前台 `/workflow run` 继承主会话沙箱与审批偏好；
     - 显式 `max_retries=0`，失败命令只执行一次并把非零退出码（`success=False`）与完整日志交给后续 `Condition` 处理。
   - **谓词全部在 aaa 侧编译为零依赖 callable**：`condition`、`loop.end_condition` 与 `router` 的选择/结束谓词都只接受声明式 `status`/`contains`/`equals`，不接受代码或字符串表达式。
   - **独立资产**：定义与只读脚本保存在 `~/.aaa/data/workflows/`，运行记录在 `workflow-runs.db`，与 `~/.aaa/data/delegations/` 的 Agent/Team 委派资产分开；旧 `kind: "workflow"` 委派包直接拒绝。
   - **后台拒绝步骤 HITL**：后台运行器与委派入口在启动前调用 `has_human_review`（含私有嵌套 workflow），含 `human_review` 直接拒绝；步骤级审批只由交互式前台 `/workflow run` 经 Agno 原生暂停/续跑处理。
   - 向用户解释「为何不能直接嵌主进程 Python 函数」时如实说明：Agno 原生支持 `Step(executor=fn)`，aaa 出于进程内安全边界，把确定性逻辑统一落到受 OS 沙箱保护的 `command` / 随包脚本步骤中执行。
