# Codex workspace-write 拦截语义（源码级）

**结论（置信度：高，全部为源码直读）**：Codex 在 workspace-write 下只拦两类动作，其余一律放行——①危险命令，②写操作的目标落在可写范围之外。命令侧**不解析参数判断是否越界**，越界交给操作系统沙箱强制；模型请求在沙箱外运行（提权）时才询问。危险命令清单在 POSIX 上只有一条：`rm` 带 force 选项，外加四种包装方式的穿透检查。没有内置的默认命令规则文件，也没有 `.env` 之类的密钥文件排除。

取证版本：`openai/codex` 提交 `f229915`（2026-11-26 18:05 UTC），浅克隆于 `/tmp/codex-src-1795717105`，路径均相对 `codex-rs/`。

## 1. 可读与可写范围

`protocol/src/permissions.rs`，`workspace_write_template`：

| 路径 | 访问 |
|---|---|
| 文件系统根 | 读 |
| 项目根（工作区） | 读写 |
| `/tmp`、`$TMPDIR` | 读写（可配置排除） |
| 用户追加的可写根 | 读写 |
| 项目根下的 `.git`、`.agents`、`.codex`、`.aws` | 只读（无显式规则时的默认） |

全盘可读；可写范围之外一律只读。没有针对 `.env`、密钥文件的规则。

## 2. 文件写的审批

`core/src/safety.rs`，`assess_patch_safety`，结果三档 `AutoApprove` / `AskUser` / `Reject`：

- 空补丁 → 拒绝。
- 补丁里每个写目标（新增、删除、修改及其移动目标）都在可写范围内 → **自动批准**。
- 任一目标在可写范围之外 → **询问用户**；策略禁用审批时 → 拒绝，理由 `writing outside of the project; rejected by user approval settings`。

一个补丁只要有一个目标越界，整个补丁走审批。

## 3. 命令的审批

`core/src/exec_policy.rs`，`render_decision_for_unmatched_command_for_platform`，结果三档 `Allow` / `Prompt` / `Forbidden`：

1. 命中危险命令 → **询问**；策略禁用审批时 → 拒绝。
2. 未命中危险：
   - 策略为 never → 放行，靠沙箱保护。
   - 策略为 on-request：沙箱无限制 → 放行；沙箱受限时，**模型请求在沙箱外运行才询问，否则放行**。

源码注释原文：`In restricted sandboxes, do not prompt for non-escalated, non-dangerous commands; let the sandbox enforce restrictions without a user prompt.`

判定输入只有四项：分词后的命令、审批策略、沙箱种类、是否请求提权。命令的参数形态（有无空格、是不是脚本、有没有绝对路径）不参与判定。

## 4. 危险命令清单

`shell-command/src/command_safety/is_dangerous_command.rs`：

| 规则 | 内容 |
|---|---|
| 强制删除 | `rm` 的参数含 `--force`，或单破折号旗标里含 `f`（`-f`、`-rf`、`-fr`），以 `--` 为止 |
| `sudo` | 对其后一条命令递归判定 |
| `env` | 跳过环境赋值与 `-i`，对实际命令递归判定 |
| `trap` | 把动作文本当作 `sh -c` 递归判定 |
| `sh` / `bash` / `zsh` 的 `-c`、`-lc` | 解析脚本文本，对其语法树里每个命令的静态词递归判定 |

后四条不是独立的危险动作，只为防止包装后藏住 `rm -f`。递归深度上限 8，超过按危险处理。脚本解析失败不触发任何拦截。

脚本解析的定位（`shell-command/src/bash.rs` 注释原文）：`suitable for identifying dangerous literal commands, but must not be used to prove that a command is safe`——只用来发现危险，不用来证明安全。

拒绝文案：`rm -f style commands are not permitted. Use a safer approach`；其余 `blocked by policy`。

Windows 另有一份清单（`windows_dangerous_commands.rs`，849 行含测试）：PowerShell 与 CMD 的强制删除类（`Remove-Item -Force` / `-Recurse` / `-Quiet`、`rd /s`、`del /f` 等）、直接拉起图形界面程序、词内嵌入的 cmd 操作符等。

## 5. 没有内置默认规则

`exec_policy.rs` 里的 `rules/default.rules` 是用户配置目录下的自定义规则文件，仓库内不随附；它是可选的命令前缀规则层，不是内置规定。

## 取证明细

- `protocol/src/permissions.rs`：`workspace_write_template`、`can_write_path`、`FileSystemSandboxPolicyContext`
- `core/src/safety.rs`：`assess_patch_safety`、`is_write_patch_constrained_to_writable_paths`
- `core/src/exec_policy.rs`：`render_decision_for_unmatched_command_for_platform`、`dangerous_command_rejection_reason`
- `shell-command/src/command_safety/is_dangerous_command.rs`：`dangerous_command_match_for_exec`、`rm_args_include_force_option`
- `shell-command/src/bash.rs`：`parse_shell_lc_literal_commands`、`parse_shell_lc_plain_commands`
