# Workflow 提交前自查

注册或保存前逐项核对：

- [ ] 所有步骤 `name`（含 `parallel` / `condition` 内）无重复；`condition.after` 指向它之前已执行的步骤。
- [ ] 每个 `command` 步骤只在 `command` 与 `script` 中选一项；每个 `condition` 只在 `status`、`contains`、`equals` 中选一项。
- [ ] 期望失败后进入修复分支的 `command` 步骤保持 `fail_fast: false`（默认）。
- [ ] 没有试图放宽父会话 `sandbox_mode`；需要写工作区的步骤没有被外层 `sandbox_mode: "read-only"` 锁死。
- [ ] 随包脚本不尝试修改自身目录（`AAA_SCRIPTS_DIR` 在沙箱内只读）。
- [ ] `save_delegation` 传入的是与 `register_delegation` 完全一致的原定义，且等待用户人工确认。
