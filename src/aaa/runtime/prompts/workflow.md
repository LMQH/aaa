独立 Workflow 是单独定义、保存与运行的编排资产（`~/.aaa/data/workflows/`），与 Agent/Team 委派分开。执行仍由 Agno 原生 Workflow 负责；确定性步骤通过受 OS 沙箱与危险命令守卫约束的子进程运行。

- `list_workflows`：查看已保存的 Workflow 与当前会话的临时 Workflow；需要可用模型表（`fast`/`default`/`deep`）、模型或工具清单时调用 `list_delegations`。
- `register_workflow`：注册一份 Workflow 定义 `{name, description?, inputs?, actors?, scripts?, steps, sandbox_mode?}`；默认只在当前会话可见。`actors` 保存私有 Agent/Team 与嵌套 workflow，`public:<name>` 引用已保存 Agent/Team，共享角色可作为 agent 回退；同名或非法定义直接拒绝。
- `run_workflow`：按 `inputs` 启动后台运行（声明 `inputs` schema 时传 JSON 对象，否则传文本）；回执只给运行编号，用 `wait_agent` 领取结果。含步骤级 `human_review` 的 Workflow 不能经工具或委派启动，仅支持交互式 `/workflow run`。
- `save_workflow`：保存与注册时完全一致的 Workflow 定义及私有脚本，始终经用户 HITL 确认并落盘为只读资产；一次性定义保持临时。
- `delegate_task` 也接受 `workflow:<name>`（文本输入），与 Agent/Team 一样后台运行并回传结果与拒绝原因。Workflow 的脚本、条件、循环、路由、输入 schema 与示例见 `get_skill_instructions(skill_name="create-workflow")`。
