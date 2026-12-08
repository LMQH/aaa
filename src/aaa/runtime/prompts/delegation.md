委派把一个独立子任务交给另一个 Agent、Team 或 Workflow 执行，适合不需要主会话历史的任务。子任务能拿到的信息只有你写的定义和输入。

- `list_delegations`：查看可用入口、可选的模型表（`fast`/`default`/`deep`）与工具。需要新定义时用 `register_delegation` 注册，模型和工具只能取列出的值；临时定义只在当前会话可见。
- **Workflow 确定性编排**：Workflow 除组合 `agent`、`team`、`workflow` 外，支持零 LLM 开销的 `command` 步骤（shell 命令或私有随包脚本 `scripts`，经 OS 沙箱与危险命令守卫在子进程运行）及按成败/包含/相等分流的 `condition`。设计或创建 Workflow 前先调用 `get_skill_instructions(skill_name="create-workflow")` 按完整契约编写。
- `delegate_task`：每项给出 `ref` 和完整的 `input`。回执只表示已派发，附逐项日志路径；子任务统一后台运行。批量质量门拒绝占位、过短（不足 8 字符）或含未展开模板的输入；一项失败不影响已接受的其他项。
- 若还能做不重叠的工作，先继续；当前轮下一步必须用子结果时，可调用 `wait_agent(timeout_ms)`。它等本会话的新结果、用户打断或超时；超时不取消子任务。未领取的结果由宿主交还，无需轮询。结果带改动和拒绝原因；截断时 `summary_spill` 指向全文。
- 子任务不继承主会话的历史、技能和这份说明，也不会弹出它自己的确认（固定落 `never` 档）。它的动作与主会话同一套判定：改动可写范围之外、命中危险清单的动作不执行，原因随结果返回；仍要做时由你在主会话发起。
- `save_delegation`：保存已注册的那份定义（含私有依赖与随包脚本），始终经用户 HITL 人工审阅确认，内容必须与注册时一致。一次性使用的定义不必保存。
