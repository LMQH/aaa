# 03: 统一工具面、进程内文件写校验与双轴核心切换

**What to build:** 一次性彻底完成工具装配与权限核心切换并退役旧能力裁剪层：三模式下内置文件与命令工具统一常驻；文件工具取消 `.env*` / `*.pem` 等敏感读排除（仅留大目录检索剪枝）并在进程内消费 `SandboxPolicy` 校验写入；前后台命令经 `sandbox` 执行并保留进程组回收；`boundary` 调用前判定升级为 `SandboxPolicy` × `ApprovalPolicy` 正交模型，全模式统一危险命令防呆，交互默认落 `on-request`、非交互自动落 `never`。

**Blocked by:** 01 (策略值对象与沙箱核心底座)

**Status:** ready-for-agent

- [ ] 彻底退役旧按模式能力裁剪层（不再按权限模式过滤工具目录，不保留双轨兼容开关），三模式下内置文件、检索、受管进程与任务清单工具统一装配，PowerShell 仍按系统存在性装配，网页搜索/记忆/知识库仍按功能开关启停。
- [ ] 内置文件工具取消 `.env*`、`*.pem`、`.ssh` 等敏感文件读排除（仅保留 `grep`/`find` 对 `node_modules`、`.git` 等大目录的检索剪枝）；所有写类操作落盘前按规范化路径消费 `SandboxPolicy` 校验，写工作区外（含 `~/.aaa/*` 底层配置）或顶层只读目录时按交互偏好轴触发调用前审批或拒绝。
- [ ] 前台命令、后台任务与 PowerShell 在受限模式下经 `sandbox` 执行（`danger-full-access` 跳过沙箱），保留既有输出截断、编码解码、超时与整棵进程组回收语义；`read-only` 下可正常运行只读命令而写操作被内核拦下。
- [ ] `boundary` 调用前判定支持 `SandboxPolicy` × `ApprovalPolicy`（`hitl` / `on-request` / `never`）正交输出 `allow` / `confirm` / `deny`：守住「静默绝不扩权」铁律，危险命令清单在全模式（含 `danger-full-access`）统一按交互偏好轴生效，`never` 档与非交互模式对一切需审批动作直接拒绝并回填模型。
- [ ] 通过假模型驱动的 Agent 循环、工具范围、CLI 非交互生命周期及全量离线回归测试，验证全部既有受保护行为无回归。
