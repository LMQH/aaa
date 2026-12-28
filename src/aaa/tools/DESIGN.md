# tools — 模块设计

## 边界与目标

`builtin/` 提供模型可调用的统一内置工具面（文件、检索、受管进程、PowerShell、任务清单与网页搜索）。`assemble.build_tools` 接受 `SandboxPolicy`、`Sandbox` 实例、工作目录 `cwd`、需确认工具名与数值上限，**三模式统一装配全部内置工具**（不再按权限模式裁剪能力）。工具失败一律变成可读 `Error: …` 文本回填给模型，不把异常抛穿进程。

## 目录

```text
tools/
├── assemble.py              # 统一装配入口：build_tools / workspace_tool / tool_names
└── builtin/
    ├── _sandbox_exec.py     # 命令类工具共享的沙箱准入、覆盖消费与结果整理辅助
    ├── files.py             # 文件与检索（基于 Agno Workspace，进程内 SandboxPolicy 写校验）
    ├── processes.py         # 受管进程：前台沙箱/超时执行 + 后台 job
    ├── powershell.py        # PowerShell，按可执行文件存在性条件装配
    ├── todos.py             # 任务清单（session_state）
    └── web_search.py        # 公开网页搜索（按配置开关装配）
```

## 工具清单（统一工具面）

### 文件与检索（`builtin/files.py`）

| 工具 | 作用 | 约束 |
|---|---|---|
| `read_file` | 读文件（文本带行号 / 图片走多模态通道） | 单文件上限 `tools.file_max_lines` 行 / `tools.file_max_length` 字节（默认 2000 / 200KB）；取消 `.env*`/`*.pem`/`.ssh` 等敏感读排除，与命令读语义一致 |
| `list_files` | 列目录，可按 `pattern` 递归 | 剪枝大目录与构建目录（`SEARCH_PRUNE_DIRS`） |
| `grep` | 正则检索，带行号 | Python 正则，不起子进程；默认从启动目录搜起；剪枝 `SEARCH_PRUNE_DIRS`，跳过二进制与超 1MB 文件，30 秒封顶 |
| `find` | 按 glob 模式找文件 | 默认从启动目录搜起；剪枝 `SEARCH_PRUNE_DIRS`，跳过符号链接 |
| `write_file` | 新建或整体覆盖 | 父目录自动创建；落盘前经 `realpath` 校验 `SandboxPolicy.can_write` |
| `edit_file` | 精确文本替换 | 仅唯一匹配生效；落盘前经 `realpath` 校验 `SandboxPolicy.can_write` |
| `move_file` | 移动或重命名 | 源与目标均校验 `SandboxPolicy.can_write` |
| `delete_file` | 删除文件 | 三档均装配；删前经 `realpath` 校验 `SandboxPolicy.can_write` |

- 所有写类方法在修改磁盘前均消费 `SandboxPolicy.can_write`；越界或命中顶层只读目录时，仅当本次调用持有 `boundary.consume_override` 一次性审批令牌才放行，否则返回结构化拒绝文本。
- `write_file` / `edit_file` / `move_file` / `delete_file` 走按 `realpath` 键的 per-file 串行队列，成功改动登记进共享 `changed` 集合（供委派汇总）。

### 受管进程（`builtin/processes.py`）

| 工具 | 作用 | 约束 |
|---|---|---|
| `run_shell_command(args, tail, background, escalate, justification)` | 以 argv 直接执行命令 | 受限模式默认经 `Sandbox` 写隔离执行；撞沙箱写拒返回 `denied` 文本与提示；传 `escalate=true` + `justification` 经调用前 HITL 批准后单次沙箱外执行；前台 `tools.shell_timeout` 秒超时（默认 120）杀整棵进程树，运行中通过 Agno 注入的 `run_context.run_id` + 公开 `is_cancelled` 协作取消并立即回收进程组；`background=true` 经 `Sandbox.wrap_argv` 包装后运行并返回 job id |
| `job_output(job_id, tail)` | 读后台任务状态与末尾输出 | 状态 `running` / `finished` + exit code |
| `job_kill(job_id)` | 终止后台任务 | 向进程组/Job Object 发强制终止 |

- 后台状态只在当前进程内（`_jobs` 字典 + 读线程缓冲），有界内存缓冲（默认 1MB，已结束保留 20 条），进程退出时 `atexit` 清理未结束进程组；不落盘。
- 前台命令（`run_shell_command` 与 `run_powershell`，含沙箱与非沙箱路径）在等待子进程期间通过 `sandbox._process.communicate_with_cancel` 短间隔检查取消，命中即终止整个进程组/进程树并返回「已取消」文本；工具入口的 `run_context` 参数由 Agno 注入且不进入模型可见 schema。停止当前主轮时 Controller 还会调用 `shutdown_all_managed_jobs()` 终止所有受管后台任务。
- 纵深防御：即使直接调用 `run_shell_command(..., escalate=True)` 或处于无沙箱降级态，若未持有一次性的 `consume_override` 审批令牌，工具层仍直接拒绝执行。

### PowerShell（`builtin/powershell.py`）

| 工具 | 作用 | 约束 |
|---|---|---|
| `run_powershell(command, tail, escalate, justification)` | 执行单条 PowerShell 命令 | 仅当系统存在 `pwsh`/`powershell` 时装配；`-NoProfile -NonInteractive -Command`；与 `run_shell_command` 共用 `_sandbox_exec` 沙箱准入、显式提权、超时/输出上限与前台取消回收 |

### 任务清单（`builtin/todos.py`）

`todo_add(items, phase)`、`todo_list()`、`todo_start(index)`、`todo_done(index)`：状态存于 `run_context.session_state["todos"]`，三档常驻。

### 网页搜索与原文抓取（`builtin/web_search.py`、`builtin/web_fetch.py`）

- `tools.web_search` 取 `off`（默认）或 12 家已接入服务（`keenable`、`baidu`、`exa`、`tavily`、`serply`、`searchapi`、`sofya`、`perplexity`、`parallel`、`valyu`、`oxylabs`、`deepseek`），运行时热生效（`APPLY_RUNTIME`）。结果收敛为标题、URL 和摘要。
- `tools.web_fetch`（默认 `true`，`APPLY_RUNTIME`）提供公开 HTTP(S) 网页与文档原文抓取，受 `tools.web_fetch_timeout`（默认 20s）、原始 2 MiB 字节上限与 `tools.web_fetch_max_chars`（默认 20,000 字符）约束；逐跳重定向均校验证实为公网 IP（阻断本机/内网/云元数据 SSRF），清洗 HTML 脚本/样式/标签输出可读正文，并经 `run_context.run_id` 响应协作式取消；小模型适配模式（`core_only=True`）不装配。
- `web_search` 与 `web_fetch` 均登记 `set_tool_meta(fn, read_only=True)`（同时保留 Agno `requires_confirmation=True`），使主会话受限 `on-request`/`never` 与委派子代理（`read-only` + `APPROVAL_NEVER`）均可安全放行联网调研，不再被子代理 `_unavailable` 硬拒。

## 读图

`read_file` 遇图片后缀（png/jpg/jpeg/gif/webp）且未给行区间时走图片分支：按 `tools.file_max_image_bytes` 校验后，模型具备视觉能力时返回 `ToolResult` 图片附件，否则返回元数据与说明。

## 拥有者与不变量

- 内置文件工具根统一为文件系统锚点（POSIX `/`、Windows 盘符根），相对路径按启动目录 `cwd` 解析；写边界由 `SandboxPolicy` 强制而非目录根裁剪。
- 子进程与信号只出现在 `builtin/processes.py` 与 `builtin/powershell.py`（以及 `sandbox/` 层）；其余工具禁止直接 `subprocess`。
- 输出解码前后台一致（按区域编码 `locale.getencoding()`），超限截断加 `[output truncated]`，返回前按 `tail` 取末尾行；非零退出优先返回 stderr，其次 stdout，皆空返回 `Error: exit code N`。
- 后台 job id 为 8 位十六进制，拼接路径前先校验。

## 对外接口

- `build_tools(policy, *, cwd=None, sandbox=None, confirm_tools=(), changed=None, file_caps=None, shell_timeout=None, shell_output_bytes=None, shell_tail=None, vision=False, web_search="off")`：本模块唯一装配入口。
- `workspace_tool(policy, file_caps=None, base=None, changed=None, vision=False)`：统一文件与检索工具对象。
- `tool_names(tools)`：从实际装配结果提取工具名，供提示词裁剪与测试使用。
