# 06: 沙箱外工具治理（禁用原生技能脚本 + MCP/扩展只读声明）

**What to build:** 收口 OS 沙箱无法覆盖的全部外部与扩展执行入口：三模式统一禁用 Agno 原生绕过沙箱的技能脚本执行器并引导经沙箱内命令工具运行；MCP 工具透传只读标注、Python 扩展支持显式只读声明，受限模式下仅显式只读放行、未声明只读统一按交互偏好轴走审批（彻底静默直拒，补齐 `read-only` 下 MCP 漏检）。

**Blocked by:** 03 (统一工具面、进程内文件写校验与双轴核心切换)

**Status:** ready-for-agent

- [ ] 主 Agent 与子代理在三模式下统一禁用 Agno 原生技能脚本执行器，消除绕过 `sandbox` 直接拉起子进程的旁路；系统提示词明确引导模型经受沙箱保护的 `run_shell_command` 执行技能附带脚本。
- [ ] MCP 工具装配透传工具的 `readOnlyHint` 元数据；Python 扩展工具注册接口支持可选只读声明，未显式声明只读的扩展与 MCP 工具一律按有副作用处理。
- [ ] 在 `read-only` 与 `workspace-write` 下，显式声明只读的 MCP/扩展工具按读类放行；未声明只读的 MCP/扩展工具统一按交互偏好轴判定（`hitl` 与 `on-request` 触发调用前审批，`never` 与非交互直接拒绝）；`danger-full-access` 下按常规放行（`hitl` 档仍询问）。
- [ ] `create_plugin`、`create_skill` 保持任何权限模式与交互偏好下必问（`never` 档拒绝）；外置记忆与知识库插件保持既有受信任进程内契约不变。
- [ ] 通过离线单测与假模型 Agent 循环验证：三档下均无 Agno 原生技能脚本执行工具、MCP 带与不带 `readOnlyHint` 在三模式 × 三交互偏好档下的精确行为、以及 Python 扩展只读/非只读分支。
