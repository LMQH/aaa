# 架构与安全边界

向用户解释执行边界或核对设计约束时阅读。

1. **Agno 3.1.12 拥有执行推进**：
   - `Workflow` 由 Agno 原生推进 `Step`、`Parallel`、`Condition`，步骤间通过 Agno 原生 `StepInput` / `StepOutput` 流转（前序文本在 `previous_step_content`，按名读取在 `get_step_output(step_name)`，成败状态在 `StepOutput.success`）。
   - Agno 原生 `Step(executor=fn)` 支持纯 Python 函数步骤。
2. **aaa 拥有安全装配与资产治理**：
   - **核心红线**：模型临场生成的任意代码不进入 `aaa` 主进程执行（禁 `exec` / `eval` / 动态导入），避免绕过 OS 沙箱、读取 `~/.aaa/secret.yaml` 或破坏主进程状态。
   - **确定性步骤的落地方式**：声明式 Workflow 的 `kind: "command"` 步骤执行命令行或私有随包脚本 `scripts`。aaa 在装配点把它翻译成 Agno 原生 `Step(executor=..., max_retries=0)`，在独立子进程中运行：
     - 受限模式（`read-only` / `workspace-write`）下强制走 OS 沙箱（macOS Seatbelt / Linux bwrap）与危险命令守卫；
     - 固定落入 `ApprovalPolicy=never`（子任务不弹交互审批，越界写、危险命令或无沙箱降级直接拒绝并写入 `refusals`）；
     - 显式设置 `max_retries=0`，让失败命令只执行一次并把非零退出码（`success=False`）与完整报错日志交给后续 `Condition` 分支处理。
   - 向用户解释「为何不能直接嵌主进程 Python 函数」时如实说明：Agno 原生支持 `Step(executor=fn)`，aaa 出于进程内安全边界，把确定性逻辑统一落到受 OS 沙箱保护的 `command` / 随包脚本步骤中执行。
