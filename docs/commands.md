# CLI 命令手册

本文只讲命令与启动参数的用法：怎么用、有什么用。

## 启动

```bash
PYTHONPATH=src python -m aaa            # 交互 REPL
PYTHONPATH=src python -m aaa -p "..."   # 单轮，只输出正文
echo "..." | PYTHONPATH=src python -m aaa --mode json
```

- 首次启动（没有任何渠道）进入渠道配置向导；非交互模式下改为报错退出。
- 已有配置则进入 REPL。状态行紧贴输入框上方，依次显示标识、模型、目录、Git、花费与上下文；输入框右侧在有空间时提示当前可用按键。TODO 树有内容时出现在输入区上方。

### 交互键位

| 操作 | 行为 |
|---|---|
| `Enter` | 空闲提交；运行中提交 = 温和插话（当前工具结束后打断并发送，带打断前现场，见 `cli/DESIGN.md`「插话与打断」）；补全菜单中先用 ↑↓ 选中才接受并执行命令名，参数与 `@` 文件只插入 |
| `↑` / `↓` | 补全菜单打开时移动选择，不碰历史；否则浏览历史 |
| `Tab` | 接受补全但不提交 |
| `Shift+Enter` | 插入换行，不发送；iTerm2/WezTerm/ghostty/VS Code 由 CLI 自动开启修饰键上报，无需配置。tmux 内默认会把 Shift+Enter 压成回车，需在 `~/.tmux.conf` 加 `set -s extended-keys on` 与 `set -as terminal-features "xterm*:extkeys"`（未配置时启动会提示）；kitty 与 macOS Terminal 不支持，需自行映射或改用 `Ctrl-J`。经 ssh 直连远端时终端类型不会传过去，Shift+Enter 不可用：改用 `Ctrl-J` 换行，或在远端套一层 tmux |
| `Ctrl-J` | 兼容换行 |
| `Alt+Enter` | 运行中把草稿排队，等当前轮结束后自动执行（与 Up 取回历史、Alt+Up 取回队列并列的业内惯例键位） |
| `Esc` | 补全菜单打开时关闭；审批待决时若详情抽屉已展开先收起抽屉，否则拒绝；普通态收起详情抽屉或立即打断运行（温和插话挂起时升级为立即打断） |
| `Ctrl-C` | 清空草稿（Up 取回）；窗口期内再次按下退出；审批时草稿为空则拒绝 |
| `Ctrl-D` | 空草稿空闲时退出 |
| `Ctrl-G` | `$VISUAL`/`$EDITOR` 编辑草稿，失败保留原稿 |
| `Alt+Up` | 从当前会话的暂停队列取回最近一条 |
| `Ctrl-O` | 展开/收起本轮完整思考段与全部工具调用详情（打开后 `←`/`→` 切条目、`↑`/`↓` 逐行滚动、`Esc` 关闭），不抢草稿焦点 |
| `PgUp` / `PgDn` | 补全菜单打开时按页移动；详情抽屉展开时按页滚动（静默兼容）；报告面板内滚动内容；都不覆盖草稿 |
| 报告面板 | `/help`、`/todos`、`/skills`、`/insight`、`/trust`、`/usage` 以带边框和标题的全屏面板显示；`Esc` 关闭返回输入区，内容不写入滚动历史 |
| `Shift+Tab` | 空闲时循环协作模式（`default → plan → 自定义`，按注册表 `order`）；运行、审批或停止期间拒绝。权限与审批改用 `/permissions` |

审批无需额外聚焦键：出现后 `↑`/`↓` 在「批准 / 拒绝」间移动，`Enter` 确认，`Esc` 拒绝；挂载后 500ms 内不接受确认，避免误放行。
打断并发出：运行中草稿非空时按 `Esc`，或先按 `Esc` 取消再提交消息，这条消息都会在运行确认取消后立即发出，不需要 `Alt+Up` 取回。发出时会附上打断前的请求与打断前已发生的工具调用，模型据此知道之前要做什么。运行没被取消（正常跑完）时按普通消息发出；取消未确认时消息留在队首，用 `Alt+Up` 取回。审批待决时 `Enter` 仍是「拒绝并排队」。

### 启动参数

| 参数 | 作用 |
|---|---|
| `message` | 位置参数，首条消息；非交互模式省略则从 stdin 读 |
| `-p`、`--print` | 单轮执行，只把助手正文写到 stdout 后退出 |
| `--mode interactive\|print\|json` | 输出形态；`json` 每行一个事件 |
| `-m`、`--model <引用>` | 本次运行使用的 `chat` 档位表（`fast` / `default` / `deep`）或模型（`<渠道>/<模型>[:思考档]`）；歧义时报候选 |
| `--permission <模式>` | 本次运行的写权限边界（`read-only` / `workspace-write` / `danger-full-access`，单次覆盖不写盘） |
| `--approval <档位>` | 本次运行的审批偏好（`hitl` / `on-request` / `never`，单次覆盖不写盘）；非交互模式固定按 `never` 处理 |
| `-c`、`--continue` | 续接当前目录最近可续聊的 Agent 会话 |
| `-r`、`--resume <ID>` | 按 id 或前缀续接 Agent 会话 |
| `--trust-repo` | 始终信任当前仓库的项目级可执行扩展（启动动画、记忆引擎、MCP 扩展），跳过交互确认 |

- `--model` 只影响本次运行，不改写默认模型。
- `-c` 与 `-r` 互斥。
- 退出码：`0` 成功，`1` 运行失败或被中断，`2` 用法/配置问题，`130` 本轮被取消（Ctrl-C，或需要确认的动作被拒绝）。

### JSON 事件

`--mode json` 逐行输出，类型为 `model_start`、`content`、`tool_start`、`tool_done`、`tool_error`、`error`、`cancelled`、`confirm_required`，末行 `result`（含 `session_id`、`content`、`tokens`、`duration_s`、`error`、`cancelled`、`error_type`、`error_id`）。每个事件带对应字段（`tool`、`args`、`duration_s`、`text`、`message`）。`error` 事件与 `result` 另带 `error_type`、`error_id`，缺失时为 `null`；标识沿用 Agno 的失败分类或异常类名，属诊断字段，不承诺跨版本稳定。启动阶段的致命错误（配置损坏、记忆引擎选择失败）也先输出一行 `error`，再以退出码 2 结束。

### 委派

让主 Agent 创建并试跑 Agent、Team 或 Workflow 即可使用委派。Workflow 除编排 Agent、Team 与子 Workflow 外，支持受 OS 沙箱与危险命令守卫约束的确定性 `command` 步骤（shell 命令或私有随包脚本 `scripts`）及按成功/失败、包含、相等分流的 `condition`。任务统一后台执行；主 Agent 如果本轮用得上结果，可以调用 `wait_agent`，否则结果回来会在会话空闲后交还。等待超时不取消任务。非交互模式会处理本次未领取的委派结果再退出。定义默认临时，经你人工审阅确认（含随包脚本预览）保存后新会话可复用；需要审批的子任务动作直接拒绝，不弹出子任务审批。

## 命令一览

| 命令 | 作用 |
|---|---|
| `/help` | 打印命令表 |
| `/provide` | 渠道编辑器：选渠道、新增或删除，改协议、地址、Key、模型、种类（`chat`/`embedding`）与维度；先试构再写盘 |
| `/config` | 配置：无参打开设置面板（6 页签；`←→` 切页、`Enter` 修改、`Space` 开关、直接输入即搜索、`Esc` 逐级返回）；`/config <键>` 查看；`/config <键> <值>` 修改；`/config start <动画名>` 切换启动动画 |
| `/model` | 模型统一入口：切主对话表（`fast`/`default`/`deep`）或具体模型（选后设思考档，跨会话持久生效）；`/model list [show]` 管第 2 层清单表；`/model roles [show]` 管第 3 层角色绑定；`/model info` / `refresh` 查刷能力字典 |
| `/permissions` | 统一权限与沙箱面板：顶部展示 OS 沙箱实况，提供 3 档快捷预设与「沙箱写边界 / 审批偏好」独立微调，切换即持久化为启动默认（切入 `danger-full-access` 需二次确认）；支持 `/permissions <写边界|审批偏好>` 直达 |
| `/default` | 切回默认协作模式 |
| `/plan` | 进入规划模式（协作模式，见「协作模式」节）；再敲一次切回 `default` |
| `/<自定义模式>` | 已注册的自定义协作模式（`~/.aaa/modes/`、`.aaa/modes/` 或扩展注册），用法同 `/plan` |
| `/compact` | 立即压缩当前 Agent 会话 |
| `/usage` | 用量与花费：默认今天，`/usage week` / `/usage month` |
| `/insight` | 上下文分段占用（只读估算；运行中可查看） |
| `/memory` | 查看当前记忆引擎并切换（空闲时弹菜单，重启生效） |
| `/memory engine [引擎]` | 直达切换：关闭、内置或一个外置引擎，重启生效 |
| `/memory config [键] [值]` | 当前外置引擎的配置面：无参进菜单，键＋值直达修改（重启生效） |
| `/memory embedding [install]` | 嵌入增强安装与状态：install 后台安装增强包，权重下次启动自动下载 |
| `/knowledge` | 查看知识库引擎并切换（空闲时弹菜单，重启生效） |
| `/knowledge engine [引擎]` | 直达切换：关闭、内置或一个外置知识引擎，重启生效 |
| `/knowledge add <路径>` | 入库文件或目录：确认一次，交给当前引擎处理（内置走 Agno，外置交插件） |
| `/session` | 直接打开可筛选会话列表，`Enter` 切换；`/session <id>` 直达，`/session rename [标题]`、`/session delete [id]`、`/session results [批次 ID]` |
| `/todos` | 按阶段展示完整任务清单（全局编号） |
| `/export [路径]` | 导出当前会话为 Markdown（无参时确认预填路径） |
| `/redo` | 重新生成最后一轮已完成的回复 |
| `/edit <新消息>` | 从上一条用户消息分叉重发，原轮保留 |
| `/fork [轮次] [新消息]` | 回到某一轮之前：当前会话分叉成新会话并切过去，原句预填进草稿；带新消息则直接发送 |
| `/image <路径>` | 发送本地图片；支持的终端（iTerm2/WezTerm/kitty/Ghostty）里同时内联预览，其余终端打一行占位 |
| `/plugin [名称]` | 无参打开分组勾选列表，`Space` 连续启停技能包、MCP 插件与协作模式，`Enter`/`Esc` 完成（重启生效）；带名称直接切换，同名时先匹配插件 |
| `/mcp` | 管理 MCP 插件：裸命令或 `list` 列表；`add <名> <命令>`（或 `add <名> --url <地址>`）写用户级声明、`remove <名>` 删除（仅用户级，需确认）、`test [名]` 当场测连通性；add/remove/test 裸命令走菜单或输入。add/remove 重启生效 |
| `/skills` | 列出发现的技能（带来源、所属技能包与当前用户级目录/开关状态；用户级发现可在 `/config` 调整 `skills.user_enabled` 与 `skills.user_dirs`） |
| `/new` | 新建会话（旧会话仍可从 `/session` 找回） |
| `/exit` | 退出；空输入处 Ctrl-D 等价 |

非斜杠输入交给模型；发送前对消息做两类展开（都只扫你的原始输入，附件正文不参与扫描）：`@路径` 附加文件——图片走图片通道，文本以 `<file>` 块拼进消息（上限 10 万字符，超出截断），目录与读不了的路径原样保留并提示；`$技能名` 命中已发现技能时把该技能的 SKILL.md 正文以 `<skill>` 块追加到本轮消息尾部（`$HOME`、`$100` 等未命中的写法静默原样保留），输入 `$` 可弹出技能补全。运行中的取消用 Esc，Ctrl-C 不清行外不终止运行。排队命令在下一轮重走同一分派器，不会被当作普通文本发给模型。命令清单（本表与补全菜单）按你的使用频次排序——次数多在前，同次数按字母 A→Z；频次记在本地 `~/.aaa/command_usage.json`，缺失或损坏时回退字母序。

## 协作模式

协作模式是当前对话的工作姿态，与权限边界和审批偏好（`/permissions`）正交：进入或切换不改变权限与审批，也不增删工具，只注入一段协作提示词。内置 `default`（默认态）与 `plan`（规划）；自定义模式放 `~/.aaa/modes/<id>.md`（项目级 `.aaa/modes/` 随仓库信任加载），机制见 `docs/extending/collaboration-modes.md`。

- `/<id>`：切入；已在该模式时再敲一次切回 `default`（toggle）。`/<id> <正文>`：切入并把正文直发。`/default`：显式回默认。跨模式直切无需先回 `default`；运行中切换被拒绝。
- `plan` 闭环：模型产出 `<proposed_plan>…</proposed_plan>` 完整计划时，轮末弹出四选一面板——执行当前会话（保留上下文发执行指令）/ 清空上下文并执行（新会话只带计划正文）/ 留在 Plan 继续规划（`Esc`）/ 退出但不执行。面板优先于排队消息；面板挂起时直接输入新消息会关闭面板并按该输入处理。
- 协作模式是交互主会话的内存运行态：`/new`、`/session`、重启、`-c`/`-r` 回 `default`，`/fork` 保留当前模式；非交互模式与委派子代理固定 `default`。

## 网页搜索

默认关闭。用 `/config tools.web_search <服务>` 选择一家，重启生效；改回 `off` 可关闭。

可选 12 家：`keenable`、`baidu`（免密钥）、`exa`、`tavily`、`serply`、`searchapi`、`sofya`、`perplexity`、`parallel`、`valyu`、`oxylabs`、`deepseek`（需各自密钥，见 `src/aaa/tools/DESIGN.md`）。

开启后可让主 Agent 搜索公开网页，结果包含标题、链接和摘要。查询经现有工具审批后才会发给所选服务；不要在搜索词里放项目机密。非交互模式不能批准搜索，失败也不会自动换服务。

## `/memory`：记忆引擎查看、切换与配置

- `/memory`：空闲时显示当前引擎与条目数并弹出引擎菜单；关闭时显示「记忆已关闭」＋菜单。Esc/Ctrl-C 取消不改动；运行中只显示状态。
- `/memory engine [引擎]`：直达切换，跳过菜单。可用 `off`、`builtin` 或 `external:<id>`；未知引擎拒绝且不改动。
- `/memory config [键] [值]`：当前外置引擎的配置面（分组 → 键 → 新值，密钥遮蔽显示）；键＋值直达修改。保存写进引擎自己的配置文件，重启生效。
- `/memory embedding [install]`：嵌入增强的安装与状态；install 后台执行（约 50MB，需要网络），模型权重在下次启动自动经镜像下载。
- 选择与配置只保存，重启后生效。运行中可以查看，修改需空闲；不迁移数据。

## `/knowledge`：知识库查看与切换

- `/knowledge`：空闲时显示当前来源与内置索引路径，并弹出引擎菜单（关闭 / 内置 / 外置引擎）。Esc/Ctrl-C 取消不改动；运行中只显示状态。
- `/knowledge engine [引擎]`：直达切换，可用 `off`、`builtin` 或 `external:<id>`；未知引擎拒绝且不改动。
- `/knowledge add <文件或目录>`：确认一次后交给当前引擎。内置调用第 3 层 `knowledge_embed` 角色绑定的嵌入模型（经 `/provide` 接入、`/model list` 配 `embedding` 表）并写入索引，重复入库按内容去重；外置把路径原样转给插件的 `insert`，切块、嵌入与去重由插件自管。
- 知识库是主动检索面：模型按需调用 `search_knowledge_base`，结果带出处；没有每轮自动注入，也不会写入会话历史。
- 内置引擎用 LanceDB + OpenAI 兼容嵌入端点，索引按（渠道、嵌入模型、维度）隔离分目录；换渠道或模型即换目录，旧向量不迁移也不自动删除。未配置 `knowledge_embed` 角色或协议不兼容时启动即关闭并提示。
- `knowledge.vector_db` 可选择内置 lancedb 或已安装的知识库存储后端，换库即换索引目录。
- 选择只保存，重启后生效；切换不迁移数据。

## `/provide`：渠道编辑

交互顺序固定：

1. 选择渠道（已有渠道列表 +「＋ 新增渠道」）。
2. 新增时输入渠道 id，只允许小写字母、数字、连字符；它同时是 `/model` 的前缀。
3. 选协议：`deepseek`（DeepSeek 原生）或 `openai-completions`（通用 OpenAI 兼容端点）。
4. Base URL。
5. API Key：留空沿用已保存的 Key。
6. 用 `GET /models` 探查模型；探查失败或返回空时改手输，逗号分隔。
7. 勾选启用的模型。
8. 逐个确认上下文窗口（tokens）。
9. 默认模型：现有默认仍有效则保留，否则从全部渠道的模型里选。

中途取消（Ctrl-C / 空输入）不写文件；保存后立即生效并切到默认模型。

## `/model`：四层模型切换与治理

统一收口主对话切换、第 2 层清单表（`fast`/`default`/`deep`/`embedding`）、第 3 层角色绑定（`main`/`subagent`/`memory`/`tiny`/`knowledge_embed`/`memory_embed`）与能力字典；均不进 `/config` 二次管理。

| 输入 | 行为 |
|---|---|
| `/model` | 列表选择：顶部三张 `chat` 表，中部可切换 `chat` 模型（选中具体模型后第二步选思考档），底部快捷进入 `list`/`roles` |
| `/model fast\|default\|deep` | 切主对话至对应档位表（跨会话持久更新 `main` 角色，不改动 `default` 表） |
| `/model gw/gpt-4o [high]` | 精确直绑主对话至具体 `chat` 模型与可选思考档（跨会话持久生效） |
| `/model next`、`/model prev` | 在可切换 `chat` 范围内循环；不足两个时提示 |
| `/model list [show]` | 查看或交互管理第 2 层清单表（`chat` 三表有序跨渠道容灾；`embedding` 单表不跨模型 fallback、重启生效） |
| `/model roles [show]` | 查看或交互管理第 3 层 6 个角色绑定（显式分组 `Agent · chat`、`AI 服务 · chat`、`AI 服务 · embedding`） |
| `/model info` / `/model refresh` | 查看当前模型能力来源 / 从 models.dev 刷新能力字典并重建执行体 |

交互切换先试构再落盘并跨会话持久保持（`--model` 仅影响本次进程不写盘）；会话不变，历史继续可用。`enabled_models` 目前只能手改 `secret.yaml`，空值表示全部 `chat` 模型可切换。

## `/permissions`：沙箱权限与审批偏好

`/permissions` 是写权限边界与审批偏好的唯一控制面（默认开箱为 `workspace-write` + `on-request`）；切换后立即生效并自动写盘为后续启动默认。三档写边界均暴露统一工具面：

| 模式 | 文件写边界 | 命令与子进程（OS 沙箱） |
|---|---|---|
| `read-only`（默认） | 禁止一切写入（进程内校验） | 允许执行，OS 沙箱内全局禁写（仅保留 `/dev/null` 等无副作用设备） |
| `workspace-write` | 仅工作区 + `/tmp` + `$TMPDIR`，顶层 `.git`/`.agents`/`.aws`/`.aaa` 只读 | 允许执行，OS 沙箱限制写范围并保护顶层只读目录 |
| `danger-full-access` | 不限 | 不套 OS 沙箱直接执行；危险命令清单仍按交互偏好生效 |

| 交互偏好 | 行为 |
|---|---|
| `hitl` | 人主导：写操作、命令执行、越界写、危险命令、提权、未声明只读外部工具与委派前均询问确认 |
| `on-request`（交互默认） | 边界内静默直跑；仅在越界写、危险命令、显式提权、未声明只读外部工具或无沙箱降级时询问一次 |
| `never` | 彻底静默：边界内直跑，任何需审批的动作不弹窗直接拒绝并回填理由（非交互模式与后台委派子代理强制落此档） |

`/permissions` 不带参数时打开一体化面板（顶部展示当前平台沙箱实况、3 档快捷预设与双轴微调），带参数时支持直接传写边界或审批偏好（如 `/permissions workspace-write`、`/permissions hitl`）；切入 `danger-full-access` 前需经一次二次确认。若当前平台无可用 OS 沙箱（如 Linux 未装 `bwrap`、嵌套沙箱或 Windows），面板顶部与启动提示显式标示「无沙箱降级」及修复指引：内置文件工具照常受进程内策略保护，受限模式下的命令退回逐条确认（`never`/非交互/子代理直接拒绝）。

### 执行确认与显式提权

- 命令在受限模式下默认先在 OS 沙箱内运行；被沙箱拒绝写入时返回结构化原因与可写范围提示。模型确需沙箱外写入（如改 `.git`）时，可在下一次调用显式携带 `escalate=true` 与 `justification` 理由，在**调用前**触发 HITL 审批；批准后仅本次沙箱外执行，`never` 档直接拒绝。
- 危险命令（如带强制选项的 `rm -f` 及包装形式）在**所有模式（含 `danger-full-access`）**下均按交互偏好轴生效。
- 审批出现后 `↑`/`↓`/`Enter`/`Esc` 直接作用于审批，挂载 500ms 后确认键才生效，防止误放行；草稿非空时按 `Enter` 表示「拒绝并发送这条消息」。
- 越界写、危险命令、显式提权、降级命令与 `create_plugin`/`create_skill` 每次都问，不提供「本会话总是允许」；用户拒绝即中止本轮。
- 委派批确认并入交互偏好轴：沙箱可用时 `on-request` / `never` 直接派发不弹窗，`hitl` 或无沙箱降级（受限模式 `on-request`）时保留批确认，确认内容分概览/详情两档（`/config cli.confirm_detail`）。

## `/todos`：任务清单

工具写入的清单按阶段分组展示；`[x]` 完成、`[>]` 进行中、`[ ]` 待办，编号为全局编号。同一会话最多一个进行中任务。

## `/usage`：用量与花费

`/usage` 展示今天、`/usage week` 本周、`/usage month` 本月；周期按自然日/周（周一起）/月，本地时区。

```
今天 2026-11-18 · 用量与花费
  渠道      模型              输入   输出  缓存读    合计    金额
  --------  --------------  ------  -----  ------  ------  ------
  deepseek  deepseek-flash  128.0k  42.0k  980.0k  170.0k  $0.095
  --------  --------------  ------  -----  ------  ------  ------
  合计                      146.9k  48.5k  980.0k  195.4k  $0.116
```

- 行是 `(渠道, 模型)`，按 `输入 + 输出` 从高到低；没用过的模型不出现。
- 金额按价目表在入账时算好冻结；改价不影响历史。未定价的记录金额显示 `?`，不计入合计。

## `/insight`：上下文洞察

只读展示当前模型窗口、自动压缩线与十类上下文估算，分为「固定开销（每轮发送）」与「对话历史（随轮次增长）」两区，按固定语义顺序呈现中英文类目名：

- **固定开销**：基础提示词（`Base Prompt`）、内置工具（`Built-in Tools`）、自定义工具（`Custom Tools`）、技能索引（`Skill Injections`）。
- **对话历史**：注入上下文（`Injected Context`）、用户消息（`User Messages`）、工具调用（`Tool Calls`）、工具结果（`Tool Results`）、思考推理（`Reasoning`）、助手回复（`Answers`）。
- 同时给出「占已用」与「占窗口」两列比例；0 轮会话时对话历史折叠为一行提示，有轮次时仅展开非零项并将空项收拢为单行灰字。
- 计数与自动压缩阈值同源（Agno 选择链：HF tokenizer → tiktoken → 字符启发式）；单段触发超长/降级粗估时标 `*`。最近一轮权威 `usage` 单列，不与估算混算；记忆状态与附件说明在脚注呈现。
- 运行中可查看，不弹菜单、不改状态。

## `/session` 与 `/new`

- `/session` 空闲时直接打开按更新时间倒序的 Agent 会话列表，输入即筛选，`Enter` 切换。直达路径：`/session <id 或前缀>` 续聊；`/session rename` 无参弹输入框（预填当前标题），`/session delete` 无参弹可删会话列表并二次确认；子命令在补全菜单中可见（运行中不可用）。
- `/session results [批次 ID]` 查看当前会话的后台委派结果，运行中也可查看。已由 `wait_agent` 交回本轮的结果不再自动开启后续轮；未领取的结果在正常空闲时开启新一轮，主动打断后不自动唤醒。切换会话会请求取消旧任务，已完成结果重启后仍可查看。
- `/new` 新建 Agent 会话，不修改已有记录。
- `-c` 续聊当前目录最近的会话；`-r <id 或前缀>` 续聊指定会话。

## `/fork`：回到某一轮之前

- `/fork` 列出当前会话里已完成、带用户输入的轮次；选中某一轮即回到那一轮之前。
- 当前会话被整份复制成新会话，新会话只保留那一轮之前的对话，并切换过去；原会话不动，仍可从 `/session` 找回。被放弃的分支不会进入新会话的上下文。
- 不带新消息时，原句预填进草稿，改完回车发送；`/fork <轮次> <新消息>` 直接发送。
- 回到第 1 轮之前等同 `/new`。只针对最后一轮时，`/edit` 与 `/redo` 更轻。

## 平台

- macOS 与 Linux：表中键位均经实测。
- Windows：已实测可启动、跑完一轮对话、使用文件与命令工具、后台任务与打包；界面符号与图标与 macOS 一致，缺字时由终端字体决定显示。限制：真实终端里的按键未验证（CI 无法模拟按键），键位仍以 macOS 实测为准。后台任务停掉的是整棵进程树（Windows 用 Job Object，失败退回 `taskkill`）。
