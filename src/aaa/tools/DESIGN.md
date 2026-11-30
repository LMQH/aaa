# tools — 模块设计

## 边界与目标

`builtin/` 提供模型可调用的文件、检索、进程与任务清单工具。`assemble.build_tools` 只接受「能力名清单 + 文件根 + 需确认工具名 + 数值上限」与三个装配参数（`changed` 改动收集器、`unrestricted`、`readonly_dirs`），**不 import `boundary`**——权限模式与能力清单的合并由 `runtime.tools_for_mode` 完成。工具失败必须变成可读结果回填给模型，不能把异常抛穿进程。

能力名是本模块与调用方唯一的共享词汇：`read` / `list` / `write` / `edit` / `move` / `delete` / `grep` / `find` / `shell` / `powershell` / `web_search`。新增能力就在这里加一个键，不在 `boundary` 里写分支。

## 目录

```text
tools/
├── assemble.py          # 装配：能力名 → 工具列表；tool_names 与平台提示
└── builtin/             # 通用 agent 能力
    ├── files.py         # 文件与检索（在 Agno Workspace 上加 aaa 的路径与检索语义）
    ├── processes.py     # 受管进程：前台执行 + 后台 job
    ├── powershell.py    # PowerShell，条件装配
    ├── todos.py         # 任务清单（session_state）
    └── web_search.py    # 公开网页搜索（Agno 工具适配）
```

## 工具清单

### 文件与检索（`builtin/files.py`）

| 工具 | 作用 | 约束 |
|---|---|---|
| `read_file` | 读文件，带行号 | 单文件上限 `tools.file_max_lines` 行 / `tools.file_max_length` 字节（默认 2000 / 200KB） |
| `list_files` | 列目录，可按 `pattern` 递归 | 剪枝 `.git`、`node_modules` 等 |
| `grep` | 正则检索，带行号 | 与文件工具是同一个 `WorkspaceTools`：共用排除规则，默认从启动目录搜起；Python 正则，不起子进程 |
| `find` | 按 glob 模式找文件，如 `**/*.json` | 与文件工具是同一个 `WorkspaceTools`：共用排除规则与豁免项，默认从启动目录找起 |
| `write_file` | 新建或整体覆盖 | 父目录自动创建 |
| `edit_file` | 精确文本替换 | 只允许唯一匹配，多处匹配报错 |
| `move_file` | 移动或重命名 | 源与目标都经同一路径解析 |
| `delete_file` | 删除 | 仅 `danger-full-access` 可见 |

三个写类工具不判权限：能不能写由宿主在调用前的暂停处决定（规则见 `src/aaa/boundary/DESIGN.md`），工具层只执行排除规则。

### 受管进程（`builtin/processes.py`）

| 工具 | 作用 | 约束 |
|---|---|---|
| `run_shell_command(args, tail, background)` | 以 argv 直接执行命令 | 前台 `tools.shell_timeout` 秒超时（默认 120）后杀整个进程组；`background=true` 返回 job id |
| `job_output(job_id, tail)` | 读后台任务状态与末尾输出 | 状态 `running` / `finished` + exit code |
| `job_kill(job_id)` | 终止后台任务 | 向进程组发 `SIGKILL` |

后台状态只在当前进程内（`_jobs` 字典 + 读线程缓冲），轮询制、无守护进程：`job_output` 读有界内存缓冲（默认 1MB，超出丢最旧字节），已结束 job 保留 20 条，进程退出时 `atexit` 杀掉未结束的进程组。**不落盘**——跨 `-p` 调用查不到上一次的 job，要跨进程持久必须改 `docs/architecture.md` 的运行期契约。

### PowerShell（`builtin/powershell.py`）

| 工具 | 作用 | 约束 |
|---|---|---|
| `run_powershell(command, tail)` | 执行单条 PowerShell 命令 | 仅当系统存在 `pwsh`/`powershell` 时装配；`-NoProfile -NonInteractive -Command`；超时与输出上限同 shell |

### 任务清单（`builtin/todos.py`）

| 工具 | 作用 |
|---|---|
| `todo_add(items, phase)` | 追加任务，换行或分号分隔多条；`phase` 指定所属阶段 |
| `todo_list()` | 列出任务与完成状态 |
| `todo_start(index)` | 按 1 基编号标记为进行中；原来的进行中项退回待办 |
| `todo_done(index)` | 按 1 基编号标记完成；越界只提示，不改状态 |

## 可见性（由 boundary 声明，runtime 合并）

| 模式 | 可见工具 |
|---|---|
| `read-only` | 任务清单 4 个、`read_file`、`list_files`、`grep`、`find`；选择搜索服务时加 `web_search` |
| `workspace-write` | 上一档 + `write_file`、`edit_file`、`move_file`、`run_shell_command`、`job_output`、`job_kill`；系统有 PowerShell 时加 `run_powershell` |
| `danger-full-access` | 上一档 + `delete_file` |

`job_output` / `job_kill` 与 `run_shell_command` 同属 `shell` 能力，开关联动；`find` 与任务清单随三档装配；`web_search` 属 `web_search` 能力，三档都声明，但默认 `off`，未选服务时不装配。

## 网页搜索

`tools.web_search` 取 `off` 或任一已接入服务，默认关闭，重启生效。开启后经 `web_search` 能力给主 Agent 装配 `web_search(query)`（子代理装配后因无审批通道被拒）；该工具经 Agno 原生确认暂停，在现有交互审批通过后才发送查询，非交互不能批准。

宿主调用 Agno 的公开搜索方法，只把结果统一为标题、URL 和摘要，不抓取正文、不跨服务重试。已接入：`keenable`、`baidu`（均免密钥）、`exa`（`EXA_API_KEY`）、`tavily`（`TAVILY_API_KEY`）、`serply`（`SERPLY_API_KEY`）、`searchapi`（`SEARCHAPI_API_KEY`）、`sofya`（`SOFYA_API_KEY`）、`perplexity`（`PERPLEXITY_API_KEY`）、`parallel`（`PARALLEL_API_KEY`）、`valyu`（`VALYU_API_KEY`）、`oxylabs`（`OXYLABS_USERNAME`、`OXYLABS_PASSWORD`）、`deepseek`（`DEEPSEEK_API_KEY`）。前十一项调用 Agno 提供的客户端；`deepseek` 没有对应 Agno 工具包，按官方 Search API 直接实现：`POST /v1/tools/search`，`need_content=false`，单次 10 条，只取标题、链接与短摘要。密钥按各客户端既有约定从环境变量读取。

选择性排除：`brave` 的客户端依赖 `httpx<0.26`，与 Agno 3.1.12 要求的 `httpx>=0.28.1` 冲突；`ddg`、`firecrawl`、`spider`、`anakin`、`scavio`、`serpapi`、`jina` 的返回字段未在 Agno 源码中固定（来自依赖库或服务原始响应），不按猜测接入；`linkup` 返回 SDK 对象而非字符串；`searxng` 需要自管实例地址，当前没有对应配置项；`scrapegraph` 返回抽取结果而非链接列表。

## 读图

`read_file` 带图片后缀（png/jpg/jpeg/gif/webp）且未给行区间时走图片分支：先过与文本相同的 `_resolve` 与排除规则，再按字节上限 `tools.file_max_image_bytes` 判定。模型能看图时返回 `ToolResult`——一行元数据加图片附件，由 Agno 原生媒体通路送给模型；看不到（`vision` 为 False 或未知）时只回元数据与一句说明，不发图也不报错。能力取值顺序见 `model/DESIGN.md`「能力字典」。

## 拥有者与不变量

- **工作区根、排除规则与 per-file 变更队列**：文件与检索类工具的根由装配给出——`read-only` 是启动目录，其余两档是文件系统锚点。根放开时（`unrestricted`）工具层只执行排除规则，能不能写由宿主在调用前的暂停处判定；排除规则在任何档都生效，放开根时唯一的例外是工作区顶层的只读子目录可读（`readonly_dirs`）。`write_file` / `edit_file` / `move_file` 走按 realpath 键的 per-file 串行队列（shell 改文件绕过队列，属固有边界），成功改动登记进批内共享的改动收集器（委派汇总用）。

- `todos`：状态存在 `run_context.session_state["todos"]`，随会话写库；条目形如 `{"text", "done"}`。
- 子进程与信号只出现在 `builtin/processes.py` 与 `builtin/powershell.py` 两个文件；其他工具不允许直接 `subprocess`。`ProcessTools` 继承 Agno `ShellTools`，保持工具名 `run_shell_command` 以使 `requires_confirmation_tools` 生效。
- 前台命令超时、输出上限、默认尾行由 `config.toml` 的 `tools.shell_*` 传入。整树回收两端一致：POSIX 以新 session 建进程组、`killpg(SIGKILL)`；Windows 建独立进程组，超时与停止都用 Job Object（`KILL_ON_JOB_CLOSE`）终止整棵进程树，Job Object 建不起来时退回 `taskkill /T /F`。
- 后台任务两端可用：每个 job 一个独立 Job Object（Windows）或独立进程组（POSIX），`job_kill`、超时与退出时回收都作用于整棵树，不留下孤儿进程。job 状态只活在当前进程，不落盘。
- 子进程输出解码前后台一致：都按区域编码（`locale.getencoding()`）解码，后台按最后字节有界保留。
- 输出超出上限时截断并加 `[output truncated]`；返回前按 `tail` 取末尾行。默认上限高于 Agno 卸载阈值，让超限结果以「信封 + 可回读全文」的形态进上下文。
- 退出码非零时优先返回 stderr，其次 stdout，两者皆空时返回 `Error: exit code N`。
- 后台 job id 必须是 8 位十六进制，直接用于路径拼接前先校验，防穿越。
- 相对路径按启动目录解析，命令也在启动目录执行；根决定文件工具能触达的范围——`read-only` 的根是启动目录，其余两档是文件系统锚点（POSIX 的 `/`、Windows 的盘符根），Windows 上这两档接受带盘符的绝对路径与其他盘符。`build_tools(cwd=…)` 把根与启动目录分开传。
- `grep` 与 `find` 和文件工具共用 Workspace 的排除规则与豁免项，并跳过符号链接；`grep` 另跳过二进制与超过 1 MB 的文件，单次检索 30 秒封顶。`WorkspaceTools` 依赖 Agno `Workspace._resolve`、`_is_excluded` 与 `_component_excluded`，Agno 升级时由 `tests/test_tools_scope.py` 拦截变化。

## 对外接口

- `todo_add / todo_start / todo_list / todo_done` 依赖 `run_context` 注入。
- `ProcessTools(base_dir, requires_confirmation_tools=[...], …上限)`；`PowerShellTools(requires_confirmation_tools=[...])` 仅在存在可执行文件时由装配点创建。
- `build_tools(capabilities, *, root, cwd=None, confirm_tools=(), changed=None, file_caps=None, shell_timeout=None, shell_output_bytes=None, shell_tail=None, unrestricted=False, readonly_dirs=())`：本模块唯一对外装配入口；`cwd` 省略时同 `root`。
- `workspace_tool(root, capabilities, file_caps=None, base=None, changed=None, unrestricted=False, readonly_dirs=())`：文件类与检索类工具，`grep`、`find` 随各自能力装配在同一个工具对象上。Workspace 在装配 `edit` 时强制附带一句英文 edit 说明，构造参数覆盖不了，与中文指引并存。
- `tool_names(tools)`：用于判断哪些命令提示适用；提示词资源由 `runtime` 维护。
- 失败语义：所有工具都以文本返回错误，不抛异常——模型据此自行继续或说明。


