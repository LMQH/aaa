# boundary — 模块设计

## 边界与目标

权限与边界声明。把「模型能做什么」表达成能力名集合，把「隔离到哪」表达成 `Isolation(file_root, command_cwd)`，再交给 `runtime.tools_for_mode` 合并、`tools.assemble` 装配。审批的**规则**在本模块（哪些工具需确认、什么算同一次批准），审批的**交互**在 `cli`。本模块不装配工具、不读配置、不认识具体实现。

## 拥有者与不变量

- 模式是封闭三档：`read-only`（默认）、`workspace-write`、`danger-full-access`；`MODES` 是唯一来源，`cli/args` 的 `--permission` 与 `/mode` 都从它取值。
- 能力名（`read` / `list` / `grep` / `find` / `write` / `edit` / `move` / `delete` / `shell` / `powershell` / `web_search`）的词汇与实现归 `tools`；本模块只做「模式 → 能力」授权。
- `read-only`：`read`/`list`/`grep`/`find`，没有写与命令。
- `workspace-write`：再加 `write`/`edit`/`move`/`shell`/`powershell`；写类与命令类先挂确认暂停，由宿主在暂停处逐调用判定（见「拦截规则」），其余自动放行。
- `danger-full-access`：再加 `delete`；命令类仍先暂停，只为拦下危险命令，其余动作不拦。
- 文件根：`read-only` 是 cwd，其余两档是文件系统锚点（POSIX 的 `/`、Windows 的盘符根）；能不能写由判定决定。
- 命令工作目录与相对路径的解析起点三档都是启动目录（`Isolation.command_cwd`，由 `runtime.tools_for_mode` 交给工具装配）；根只决定文件工具能触达的范围。
- 默认模式来自配置 `boundary.default_mode`（`restart` 生效）；模块内不保留默认模式常量。
- 提示词描述的能力由 `tool_names()` 从实际装配结果展开，不手写工具清单。

## 对外接口

- `resolve_policy(mode, base=None) -> ModePolicy`：完整声明（能力、确认名单、隔离范围），是默认实现。
- `PolicySource = Callable[[str, Path], ModePolicy]`：替换点；沙箱或插件给出自己的实现，工具与运行时都不用改。
- `Isolation(file_root, command_cwd)`：只描述隔离范围，不描述执行方式。
- `capabilities(mode)`、`confirm_tools(mode)`、`root(mode)`、`isolation(mode)`：薄访问器。
- `signature(tool_name, args) -> str`：审批签名键（工具名 + 键序无关的参数），决定「什么算同一次批准」。
- `judge(name, args, base, mode) -> (判定, 理由)`、`can_write(target, base)`、`writable_roots(base)`：拦截规则的判定，见「拦截规则」。
- `MODES`：模式名单的唯一来源，`config.settings` 的 `boundary.default_mode` 可选项也取自它。
- 调用方是 `runtime.tools_for_mode`：它把能力集合、根、确认工具名与数值上限交给 `tools.assemble.build_tools`。

## 已知例外

使用内置记忆时，Agno 注册 `update_user_memory`，不经过 aaa 的工具能力清单；使用外置或关闭时不注册该工具。外置记忆插件为受信任的进程内代码；其声明的工具按下一段走 aaa 的确认路径，不注册 Agno 原生记忆工具。

外置引擎声明哪些工具需要确认，不由全局权限清单或拦截判定推断。显式请求确认的工具经 Agno HITL 进入现有确认流程，可复用已批准签名；非交互模式默认拒绝。不承诺沙箱。

## 拦截规则

规格见 `docs/permissions-design.md`。原则：只拦两类动作——危险动作、改动可写范围之外；其余一律放行，不询问。

- 参与判定的工具是写类（`write_file`/`edit_file`/`move_file`/`delete_file`）与命令类（`run_shell_command`/`run_powershell`），合称 `JUDGED_TOOLS`。它们在主会话里都先挂 Agno 确认暂停，宿主在暂停处逐调用 `judge`：放行的直接续跑，需要拦截的问用户。工具层没有审批通道。
- `judge` 是纯规则层，返回 `allow` 或 `confirm`：
  - 读类工具一律放行，不参与判定。
  - 写类：所有目标路径都可直接写入才放行。可直接写入 = 落在可写范围内（工作区、`/tmp`、系统临时目录），且不是工作区顶层的只读子目录（`.git`、`.agents`、`.aws`）。`danger-full-access` 下写类不拦。
  - 命令类：命中危险清单才拦。`run_shell_command` 以 argv 判定，`run_powershell` 以脚本判定；解析不了的不触发。解析 PowerShell 脚本用的是宿主装配的那个可执行文件（`pwsh` 或 `powershell`，由 `runtime` 装配时告知），本机没有就不解析。
  - 没有判定规则的工具按需要拦截处理。
- 危险清单（`dangerous_command.py`）：POSIX 上只有 `rm` 带 force 选项一条实质规则，`sudo`、`env`、`trap` 与脚本解释器只用于穿透包装；Windows 另有一份（强制删除类与拉起外部程序类）。`sh`、`bash`、`zsh`（含按路径调用）带 `-c` 时——`-c` 可以合并进短选项、前后可以有别的选项、脚本之后可以带参数——第一个非选项参数按脚本解析，对其中的字面命令递归判定；`--` 之后的 `-c`、作为别的选项取值的 `-c`、执行脚本文件的调用都不算。清单只用来发现危险，不用来证明安全。
- 需要拦截的动作每次都问，只给批准或中止，不进审批缓存，也没有「本会话总是允许」。`danger-full-access` 不问：危险命令直接拒绝，理由回填给模型，本轮继续。
- 排除规则（环境与密钥文件、私钥、凭据目录等）不属于判定，由工具层执行；`workspace-write` 与 `danger-full-access` 的唯一例外是工作区顶层的只读子目录可读（`runtime` 把 `READONLY_SUBDIRS` 交给工具装配，两档都走放开根的分支）。
- 强度如实表述：不解析命令去判断它是否越界，判定不是沙箱；排除规则只约束文件工具，命令（如 `cat .env`）不受其约束。对外不宣称 OS 级隔离。


