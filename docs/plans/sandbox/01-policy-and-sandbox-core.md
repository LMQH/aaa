# 01: 策略值对象与沙箱核心底座（macOS Seatbelt + Windows 占位）

**What to build:** 建立独立且可验证的权限策略与 OS 子进程写隔离底座：提供正交的沙箱写策略（三档写边界、工作区顶层受保护只读目录、规范化路径判定与单向收窄）与三档交互偏好枚举，以及独立的 `sandbox` 子进程执行模块——在 macOS 上通过系统内置 Seatbelt 实现真实内核级文件写隔离（不阻断读与网络），在 Windows 上显式上报不支持，并严格坚守本层 fail-closed 不变量。

**Blocked by:** None (can start immediately)

**Status:** ready-for-agent

- [ ] `boundary` 提供不可变 `SandboxPolicy`（`mode`、`writable_roots`、`readonly_subpaths`）及纯函数 `can_write(target)` 与 `narrow(parent, requested)`；支持 `read-only`、`workspace-write`（工作区 + `/tmp` + `$TMPDIR`，顶层 `.git` / `.agents` / `.aws` / `.aaa` 只读）、`danger-full-access`，尝试放宽父策略时显式拒绝。
- [ ] `boundary` 提供三档 `ApprovalPolicy`（`hitl`、`on-request`、`never`）值定义。
- [ ] `sandbox` 模块对外暴露 `Sandbox` Protocol（`probe`、`wrap_argv`、`run`）、`SandboxProbe` 与 `SandboxResult`（`ok` / `denied` / `failed` / `unavailable`），不依赖上层工具、运行时、CLI 与配置模块，不夹带文件工具 RPC。
- [ ] macOS Seatbelt 适配器在临时工作区通过真实内核写边界回归：`read-only` 禁止写工作区与临时目录但允许读文件与写 `/dev/null`；`workspace-write` 允许写工作区普通文件与临时目录，拒绝写区外路径、拒绝符号链接穿越写区外、拒绝修改或新建工作区顶层 `.git` / `.agents` / `.aws` / `.aaa`；受限模式下读系统工具链与常规网络访问不被沙箱阻断。
- [ ] macOS Seatbelt 适配器能稳定区分沙箱写拒绝（`denied`）与普通命令非零退出（`ok` 带非零退出码）；前台超时与后台进程组终止能回收整棵子进程树且不残留临时策略文件。
- [ ] Windows 占位适配器显式返回 `SandboxProbe(available=False)` 与清晰原因及指引；任何不可用场景均返回 `unavailable`，绝不静默放行裸跑。
