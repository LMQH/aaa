# boundary — 模块设计

## 边界与目标

权限策略与调用前双轴判定。声明两条正交轴——权限约束轴（`SandboxPolicy`）与交互偏好轴（`ApprovalPolicy`），维护危险命令清单与调用前统一判定 `judge`，提供单次审批覆盖令牌（`approved_overrides`）与外部/扩展工具只读元数据表（`set_tool_meta` / `get_tool_meta`）。审批的**规则**在本模块，审批的**交互**在 `cli`，OS 级子进程隔离在 `sandbox`。本模块不装配工具、不读配置、不执行子进程。

## 拥有者与不变量

- **权限约束轴（`SandboxMode`）**：封闭三档——`read-only`、`workspace-write`（默认）、`danger-full-access`；`MODES` 与 `DEFAULT_MODE` 是唯一来源，`cli/args` 的 `--permission`、`/permissions` 与 `config.settings` 的 `boundary.default_mode` 均取自它。
- **交互偏好轴（`ApprovalPolicy`）**：封闭三档——`hitl`、`on-request`（交互默认）、`never`（非交互与后台委派子代理强制落此档）；`APPROVAL_POLICIES` 是唯一来源，`cli/args` 的 `--approval`、`/permissions` 与 `config.settings` 的 `boundary.default_approval` 均取自它。
  - **铁律**：静默绝不扩权。`never` 档只抑制人工弹窗，凡需拦截的越界、危险、提权、未声明只读外部工具或无沙箱降级命令一律返回 `deny`。
- **`SandboxPolicy`（不可变值对象）**：
  - `read-only`：`writable_roots = ()`，禁止一切文件写。
  - `workspace-write`：`writable_roots` 为工作区 + `/tmp` + `$TMPDIR`（`realpath` 规范化去重）；`readonly_subpaths` 为工作区顶层 `.git`、`.agents`、`.aws`、`.aaa`。
  - `danger-full-access`：文件写不受沙箱限制（命令不套 OS 沙箱），危险命令清单仍生效。
  - `narrow_sandbox_policy(parent, requested_mode)` 只允许保持或单向收窄（`danger-full-access` → `workspace-write` → `read-only`），尝试放宽抛 `ValueError`。
- **三态调用前判定 `judge`**：返回 `(allow | confirm | deny, reason)`：
  - `ALWAYS_ASK_TOOLS`（`create_plugin`、`create_skill`）或 `always_ask=True`：`never` 返回 `deny`，其余返回 `confirm`（不可进「本会话总是允许」缓存）。
  - 读类内置工具（`read_file`、`list_files`、`grep`、`find`）与任务清单/只读辅助工具：一律 `allow`。
  - 写类内置工具（`write_file`、`edit_file`、`move_file`、`delete_file`）：先用 `SandboxPolicy.can_write` 校验全部目标路径——任一越界则 `never` 返回 `deny`、其余返回 `confirm`；均在可写范围内时 `hitl` 返回 `confirm`、其余 `allow`。
  - 命令类工具（`run_shell_command`、`run_powershell`）：依次检查极薄危险命令清单（关键路径删除及包装穿透；全模式一致，`never` 返回 `deny`、`on-request`/`hitl` 返回 `confirm`）、显式提权标记（`escalate=True`）、受限模式下的无沙箱降级（`sandbox_available == False`）——命中任一则 `never` 返回 `deny`、其余返回 `confirm`；其余正常命令在 `hitl` 返回 `confirm`、其余 `allow`。
  - `delegate_task`：`hitl` 返回 `confirm`；`never` 返回 `allow`（后台子代理自身强制落 `never` 且单向收窄，降级时由子代理侧拒跑命令，不误伤纯只读/进程内文件受控子代理）；`on-request` 仅在受限模式且无沙箱降级时返回 `confirm`，否则 `allow`。
  - 外部工具（MCP 与 Python 扩展）：`danger-full-access` 下 `hitl` 返回 `confirm`、其余 `allow`；受限模式下显式声明 `read_only=True` 返回 `allow`，未声明或为 `False` 时 `never` 返回 `deny`、其余 `confirm`。
- **单次审批覆盖令牌**：`cli/run.py` 批准某次越界写、提权命令或无沙箱降级命令后，经 `grant_override(override_key(...))` 写入线程/上下文局部 `ContextVar`；工具层执行前经 `consume_override(...)` 一次性消费，用完即失效，防止模型绕过审批直接传 `escalate=True` 或越界写盘。
- **删除检查**：生产常开，先按装配目录、主目录、工作区及平台词法归一，三档一致。直接 argv 不执行 shell 展开，脚本经语法树区分引号、变量、通配与替换，穿透 sudo、env、trap 和 sh/bash/zsh -c。rm、rmdir、Windows 对应删除及 delete_file 命中根、顶层、临时根、家目录、工作区与祖先时只可逐次确认。整区清空、变量为空退化及纯命令替换递归删除也命中，普通子项、logs/* 放行。never、后台与无审批通道拒绝并回填。保留 Windows 外部程序启动规则。
- 这是词法防呆，不解析符号链接、不执行表达式，不覆盖脚本动态构造、find -delete 或 mv 覆盖。独立规格 [critical-path-design.md](critical-path-design.md) 留作复核。

## 对外接口

- 常量：`MODES`、`MODE_READ`、`MODE_WRITE`、`MODE_FULL`、`APPROVAL_POLICIES`、`APPROVAL_HITL`、`APPROVAL_ON_REQUEST`、`APPROVAL_NEVER`、`JUDGE_ALLOW`、`JUDGE_CONFIRM`、`JUDGE_DENY`、`READ_TOOLS`、`WRITE_TOOLS`、`SHELL_TOOLS`、`JUDGED_TOOLS`、`ALWAYS_ASK_TOOLS`、`READONLY_SUBDIRS`。
- 策略构造与判定：`SandboxPolicy`、`sandbox_policy(mode, base=None)`、`narrow_sandbox_policy(parent, requested_mode, base=None)`、`writable_roots(base)`、`can_write(target, base)`、`judge(...)`。
- 覆盖令牌与元数据：`override_key(name, args, base)`、`approved_overrides`、`grant_override(key)`、`consume_override(key)`、`set_tool_meta(fn, *, read_only=None, always_ask=False)`、`get_tool_meta(fn)`、`signature(tool_name, args)`。
- 危险命令识别：`dangerous_command(argv, *, cwd, home, workspace, windows)`、`dangerous_powershell_script(script)`、`set_powershell_executable(exe)`。

## 已知例外

- 内置记忆启用时 Agno 内部注册 `update_user_memory`；外置记忆与知识库插件为受信任进程内代码，其工具确认规则由引擎自行声明，不承诺 OS 沙箱。
