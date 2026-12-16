`run_shell_command` 直接执行参数数组，不经过 shell，例如 `["ls", "-la"]`。管道、重定向、通配符和环境变量都不会被解释；需要时写成 `["bash", "-c", "<整条命令>"]`。

- 命令有超时，超时后被终止并回填 `Error: timeout …`。
- 返回的是输出末尾的若干行，`tail` 可调；成功时只返回标准输出，失败时返回标准错误。输出被截断时结尾有 `[output truncated]`。
- 受限模式下命令默认在 OS 沙箱内运行；技能附带脚本用 `get_skill_instructions` 返回的 `skill_path` 拼出绝对路径后，经本工具运行。仅当命令撞沙箱被拒绝且确需写入受保护路径或工作区外时，再在下一次调用传 `escalate=true` 与 `justification` 申请单次审批。
