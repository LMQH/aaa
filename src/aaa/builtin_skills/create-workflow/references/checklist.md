# Workflow 提交前自查

注册或保存前逐项核对：

- [ ] 顶层是单个 `{name, description?, inputs?, actors?, scripts?, sandbox_mode?, steps}` 定义；名称匹配 `[a-z0-9][a-z0-9_-]*`；没有多余字段、未引用 actor 或循环引用。
- [ ] 所有步骤 `name`（含嵌套分支、循环体、路由分支名与合成的 `<router>__else`）无重复；`condition.after` / `router.after` 指向到此处之前已出现的步骤。
- [ ] 每个 `command` 只在 `command` 与 `script` 中选一项；脚本已在当前 Workflow `scripts` 中声明且文件名合法；每个 `condition`、`router.when`、`loop.end_condition` 只在 `status`、`contains`、`equals` 中选一项。
- [ ] `loop` 提供了正整数 `max_iterations`；`parallel` 不含 `human_review`；需要确认的步骤只用于交互式前台 `/workflow run`，不要在会由工具/委派后台运行的 Workflow 中声明 `human_review`。
- [ ] 期望失败后进入修复分支的 `command` 步骤保持 `fail_fast: false`（默认）。
- [ ] 没有试图放宽父会话 `sandbox_mode`；需要写工作区的步骤没有被外层 `sandbox_mode: "read-only"` 锁死。
- [ ] 声明 `inputs` 时顶层 `type: "object"`，只使用受支持的关键字；调用 `run_workflow` / `/workflow run` 时传 JSON 对象。
- [ ] `public:<名>` 只引用已保存 Agent/Team（角色可作 agent 回退）；子 workflow 使用私有 `actors` 中的 `workflow` 名。
- [ ] 随包脚本不尝试修改自身目录（`AAA_SCRIPTS_DIR` 在沙箱内只读）。
- [ ] 保存时 `save_workflow` 传入的是与 `register_workflow` 完全一致的原定义，并等待用户人工确认。
