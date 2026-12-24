# 总架构 — aaa Harness

定位：运行在终端里的 agent harness，底层是 Agno 3.1.12。本文维护系统结构、模块关系与运行期契约；项目要求、核心红线与固定流程见 `AGENTS.md`，用法见 `README.md` 与 `docs/commands.md`，单个模块的机制见各模块 `DESIGN.md`。

**主 Agent 是 aaa 的执行基座。** CLI 启动时装配主 Agent；新建或续聊只选择会话，不切换执行体类型。交互和非交互请求都由 Agno 原生 `Agent.run()` 执行，审批暂停后用原生 `Agent.continue_run()` 续跑。主模型在自己的循环里决定何时调用工具、何时答复用户，CLI 不接管模型决策。

**委派统一走 Agno 原生后台。** 主 Agent 调用工具派活，不切换主会话执行体；模型自行决定是否调用 `wait_agent` 等待结果。未在本轮领取的结果由宿主在回合边界交还，已领取的结果不重复开启新轮。[委派机制](delegation-design.md)维护 Agent/Team 委派工具和交付契约；独立 Workflow 资产见 [`src/aaa/workflow/DESIGN.md`](../src/aaa/workflow/DESIGN.md)。

## 一、五层职责与 Agno 的边界

| 层 | 由谁实现 | 本项目的落点 |
|---|---|---|
| Provider | Agno `models/` | 只提供渠道与模型元数据（`context_window`、`api` 协议名）；`model` 模块构造实例 |
| Tools | Agno + 本项目工具 | `tools` 模块按统一工具面装配全部内置工具；命令经 `sandbox` 执行 OS 级写隔离，文件工具进程内消费 `boundary.SandboxPolicy` |
| AgentLoop | Agno `Agent` | 主 Agent 负责对话与按需调用工具；aaa 不另建循环 |
| Context | Agno compaction / offload | `context` 持有主会话的历史轮数与压缩参数；`memory` 提供记忆引擎 |
| Boundary | Agno HITL / hooks | `boundary` 声明正交的 `SandboxPolicy` 与 `ApprovalPolicy`、危险命令清单与三态判定 `judge`；`cli` 在暂停处判定并询问、发单次覆盖令牌与非交互拒绝 |
| Usage | 本项目账本 | `usage` 只读 Agno 的 metrics，把 `(渠道, 模型)` 的 token 与金额写进独立 `usage.db`；不介入任何执行点 |

Agno 拥有全部**执行点**：消息拼装、工具循环、压缩触发、会话写入。本项目只在**装配点**（构造参数、工具、run 级钩子、事件）与**数据**（数据库、文件系统）上扩展。具体禁止：不覆写 `Model.response` / `response_stream`，不修改 `Agent` 内部实现，不自建循环；装配点表达不了的能力宁可不做，不侵入执行点。

**扩展协议（已实现）**：扩展只挂两类位置——Agno 的公开装配点（工具、运行前后钩子、工具中间件、事件流、提示词与会话数据接口）和 aaa 自有层（CLI、配置、`boundary.PolicySource`、`model.API_CLASSES`、插件发现）。不开放改写 Agno 执行路径的扩展：两次模型请求之间没有注入点，运行中改上下文、换压缩算法、同一会话内切换路径都不做。协议归 aaa：扩展只看到 aaa 的接口，由 aaa 翻译到装配点，Agno 升级只改这一层。扩展注册的工具必须声明能力名与确认规则，才进入 `boundary` 的权限模型。现行协议与不变量见 [`src/aaa/extensions/DESIGN.md`](../src/aaa/extensions/DESIGN.md) 与 [`docs/extending/extensions.md`](extending/extensions.md)。

**成本治理只在运行之外**：`usage` 只做 run 与辅助调用结束后的用量归因；金额入账时冻结，改价不改历史。不做在线预算、阶梯降级与条目流。

**运行底座与 CLI 分别设计**：底座深度使用 Agno 原生能力，内核极简、职责解耦、扩展在装配边界完成；CLI 面向用户体验，交互逻辑简单明确、视觉呈现丰富精美。CLI 的主屏内联呈现不改变 Agno 执行所有权，也不因内核极简而退化为纯文本。owner 决议原则，实现者在原则内选机制并反馈；新原则与跨模块取舍先获批准。CLI 当前机制与不变量见 [`src/aaa/cli/DESIGN.md`](../src/aaa/cli/DESIGN.md)，验证证据与未覆盖范围见 `HANDOFF.md`。

## 二、模块划分

```text
src/aaa/
├── config/      # secret.yaml（渠道/密钥）+ config.toml（可调设置）：IO、归一、探查
├── model/       # 模型身份与构造：provider 值对象 + catalog 解析
├── runtime/     # Agent 装配、委派工具与独立 Workflow 运行装配
├── workflow/    # 独立 Workflow 定义、注册表与 Agno 装配
├── context/     # 上下文参数（压缩阈值、保留尾轮数、摘要预算）
├── boundary/    # 权限策略：正交的 SandboxPolicy / ApprovalPolicy、危险清单与三态 judge；不执行、不装配工具
├── sandbox/     # OS 级子进程写隔离：macOS Seatbelt / Linux bwrap / Windows 占位，严格 fail closed
├── tools/       # 统一内置工具面：builtin/（文件、检索、受管进程、PowerShell、待办、搜索）
├── memory/      # 外置记忆协议、插件发现、召回/观察/工具；内置记忆只读投影
├── knowledge/   # 知识库：内置 Agno Knowledge（LanceDB + 兼容嵌入端点）与外置检索协议
├── usage/       # 用量与花费：读 Agno metrics 与辅助调用记录，写独立账本 usage.db
├── sessions/    # 会话查询、命名、标题、分叉、目录→会话索引、辅助用量原始表
└── cli/         # 入口、参数、命令、状态、渲染、事件消费

src/miniviking/  # 随 aaa 分发的外置记忆引擎：文件树事实源 + SQLite 派生索引 + LLM 蒸馏
```

依赖方向单向，下层不 import 上层：

```text
cli     → runtime, workflow, model, boundary, sandbox, config, context, sessions, usage, memory, knowledge
runtime → workflow, model, boundary, sandbox, config, context, tools, memory, knowledge
workflow → agno, boundary, sandbox, config
sessions→ model, config
usage   → config, model
config  → model, boundary
memory  → config.paths
knowledge → config.paths
model / context / boundary → 本包内无依赖
tools → sandbox, boundary
sandbox → boundary
todo_contract → 本包内无依赖（TODO 条目契约；tools 与 cli 共用）
```

`sandbox` 与 `boundary` 分立不合并：`sandbox` 只负责 OS 级子进程写隔离并消费 `boundary.SandboxPolicy`，不感知配置、审批、工具装配与 Plan 模式；`tools` 经 `sandbox` 执行命令并在进程内消费 `boundary.SandboxPolicy` 与单次覆盖令牌校验文件写入。`memory` 定义外置记忆协议、发现与召回/观察宿主。应用启动时选定记忆引擎，外置实例由应用持有，执行体装配和 `/memory` 复用，不向插件传入 Agno 对象。`miniviking` 是与 `aaa` 并列、同一 wheel 分发的记忆引擎：`miniviking serve` 以本地共享服务提供能力（默认 engine root `~/.aaa/engine/`），`aaa` 通过共享客户端按需拉起并连接；`aaa` 核心不 import 其内部实现。旧 `aaa.memory_engines` 进程内 miniviking 入口点已退役，`external:miniviking` 只路由共享服务客户端。`knowledge` 与 `memory` 按数据来源与权威分立：记忆是对话中涌现、被动召回的事实；知识是用户语料、只能主动检索并带出处。内置知识库直接装配 Agno `Knowledge`（向量库与嵌入端点均可切换），外置引擎由 `knowledge.KnowledgeHost` 适配成 `KnowledgeProtocol`，不建立轮前注入通路。`usage` 只读 Agno db 与 metrics、只写独立 `usage.db`，不参与执行路径。

模型构造入口是 `model.catalog.build`；主 Agent 构造入口是 `runtime.agent.build_agent`。主 Agent 接入当前记忆引擎：内置使用 Agno 原生 `MemoryManager`，外置不启用内置记忆。默认关闭；外置加载失败也以关闭启动。

**单包、包内分层是既定形态。** `aaa` 是一个包（记忆引擎 `miniviking` 因插件契约独立成包），上文模块分层与依赖单向就是本项目的解耦方式，不拆分多包。把模型层、执行层拆成可独立发布的包，是为外部 SDK 消费者与独立发版服务的（Pi 的 `pi-ai` / `pi-agent-core` 就是这种形态）；aaa 暂无此类需求。仅当出现对外 SDK、独立发布节奏或多团队协作时，才沿已验证的接缝（记忆引擎先例）考虑拆包。

## 三、运行期契约

**配置分层**

| 文件 | 内容 | 写入方 | 权限 |
|---|---|---|---|
| `~/.aaa/secret.yaml` | 渠道、密钥、默认模型、可切换范围、模型价目（`cost`，可选） | 程序（`/provide` 向导），原子写入 | 0600 |
| `~/.aaa/config.toml` | 渠道凭据之外的可调项 | `/config`；记忆引擎仅经 `/memory` 菜单保存，重启生效 | 用户不手改 |

越界、类型错误与未知键：回落默认值并在 `Settings.warnings` 里记录，由 `cli` 提示，不静默采用。

**错误与退出码**

| 码 | 含义 |
|---|---|
| 0 | 成功 |
| 1 | 运行失败（模型/工具/未捕获异常） |
| 2 | 用法或配置问题（含损坏的 `secret.yaml`：报错退出且不覆盖原文件） |
| 130 | 本轮被取消：Ctrl-C |

运行错误沿用 Agno 事件的 `error_type` / `error_id`，配置与插件错误用异常类名；不新建码表。标识只进日志与 `--mode json`（`error` 事件和末行 `result`），属诊断字段，不承诺跨 Agno 版本稳定；界面按标识显示中文结论。启动阶段的致命错误在 json 模式下同样输出一行 `error`，然后以退出码 2 结束。非交互模式收到完成终态但输出为空时先原样重发同一轮一次，仍为空才按运行失败（退出码 1，`error_type=EmptyFinalResponse`）处理，不把空结果当成功；交互模式不做此检查。

工具失败一律变成 `Error: …` 文本回填给模型，不抛穿进程；非交互模式与后台委派子代理固定落入 `ApprovalPolicy=never`（彻底静默·越界硬拒）。调用前统一经 `boundary.judge` 按 `SandboxPolicy` × `ApprovalPolicy` 双轴判定。外置记忆与知识库引擎为受信任进程内插件，自行声明工具确认规则。

> 工作模式（2026-12-16 已实施）：协作模式更名为工作模式并采用完整生命周期协议，宿主掌握调度且阶段约束只收窄不放宽，用户控制立即使旧授权与在途结果失效；`goal` 回到内置模式并进入 `Shift+Tab`，`/work` 统一管理当前实例任务、独立斜杠命令保留；`judge` 为通用判定模型类型；运行状态按当前实例进程的会话与模式隔离；一个 Agent 实例对应一个独立进程，不搞进程内多实例或前台/后台实例切换，跨实例并行由独立进程承载；共享写入冲突检测由实例/工具线配合，不设全局用量硬上限。见 [`work-mode-design.md`](work-mode-design.md) 与 [`plans/work-mode-spec.md`](plans/work-mode-spec.md)。本节现行描述实施前不变。

**协作模式（第三正交维度）**

执行控制拆成三条彼此独立的正交轴：权限约束轴（`SandboxPolicy`，物理文件写底线）、交互偏好轴（`ApprovalPolicy`，何时打断确认）与协作模式（`CollaborationMode`，对话的工作姿态）。协作模式只把一段提示词注入系统提示词：进入、切换或退出不改变权限与审批，不增删、不隐藏任何工具，工具装配与权限判定对它零感知；仅限交互主会话（REPL），非交互与委派子代理固定 `default`。内置 `default` 与 `plan`，自定义经 `~/.aaa/modes/<id>.md`、项目级 `.aaa/modes/`（随仓库信任）与 `ExtensionContext.register_collaboration_mode` 开放。目标模式不是协作模式：它是会话级完成条件契约（`/goal` 设定），每轮结束后由独立判定器判定并自动续跑，直到达成、预算/轮次耗尽或失败停止；条件以 `<active_goal>` 块注入系统提示词，同样不改权限与工具面；机制见 [`collaboration-mode-design.md`](collaboration-mode-design.md)。

**隔离能力**

命令与子进程在受限模式（`read-only` / `workspace-write`）下经 `sandbox` 执行 **OS 级文件写硬隔离**（首版已实现 macOS Seatbelt 与 Linux `bubblewrap`；Windows OS 沙箱列为后置专项，显式上报不可用并由外层降级为逐条确认或硬拒）。内置文件工具留在进程内消费同一份 `SandboxPolicy` 按 `realpath` 强校验写入，并取消 `.env*`/`*.pem`/`.ssh` 等敏感读排除以与命令读语义统一（`grep`/`find` 仅保留大目录剪枝）。OS 沙箱专注文件写隔离，读与网络不在沙箱层拦截；完整机制见 [`sandbox-design.md`](sandbox-design.md) 与 [`src/aaa/sandbox/DESIGN.md`](../src/aaa/sandbox/DESIGN.md)。

**独立 Workflow 资产边界**

Workflow 与 Agent/Team 委派分属不同资产与运行库：定义使用 `{name, description?, inputs?, actors?, scripts?, sandbox_mode?, steps}`，`actors` 中是私有 Agent/Team 与嵌套 workflow，`public:<name>` 只引用已保存 Agent/Team（共享角色可作为 agent 回退）；`inputs` 的 JSON Schema 子集编译为 Agno `Workflow.input_schema`；`loop` / `router` / `condition` 均使用零依赖 callable 谓词。确定性步骤只允许受 OS 沙箱与危险命令守卫约束的 `command` / `scripts` 子进程；不开放任意 Python executor、`Step(executor=fn)`、CEL 或模型临场代码进主进程。后台与委派运行固定 `APPROVAL_NEVER` 并在启动前拒绝任何 `human_review`（含嵌套）；步骤级 HITL 仅交互式前台 `/workflow run` 可用，经 Agno 原生 `continue_run` / `acontinue_run` 续跑。详细机制与不变量见 [`src/aaa/workflow/DESIGN.md`](../src/aaa/workflow/DESIGN.md)。

**数据位置与生命周期**

| 路径 | 内容 | 生命周期 |
|---|---|---|
| `~/.aaa/data/sessions.db` | 会话、消息、`session_state`、内置记忆、目录索引 | 超过 `log.db_warn_bytes` 只告警，不自动清理 |
| `~/.aaa/memory/<id>/` | 其他 in-process 外置引擎的数据目录（根目录可配置） | 引擎自管；切换不迁移 |
| `~/.aaa/engine/` | 共享 miniviking 引擎根（`engine-client.toml` 可覆盖）：`vault/`、`models/`、`state.sqlite3`、`config.toml`、`policy.toml`、`logs/`、`run/` | aaa 管理；`aaa uninstall` 停止并清理；旧 per-Agent miniviking 数据迁移至此 |
| `~/.aaa/engine-client.toml` | 共享 miniviking engine root / auto_start 与第三方服务记录（含脱敏凭据） | aaa 管理；0600；卸载随主目录清理，不停止外部服务 |
| `~/.aaa/memory_services/` | `aaa.memory_services` 插件本地文件与可选静态 sidecar | aaa 卸载随主目录清理；entry point 插件由包管理器处理 |
| `~/.aaa/data/workflows/` | 独立 Workflow 定义 `<name>.json` 与只读随包脚本 `<name>.scripts/<workflow>/<file>` | 经 HITL 保存后持久；临时定义仅在会话内存 |
| `~/.aaa/data/workflow-runs.db` | 独立 Workflow 运行记录（Agno Workflow run 与步骤事件） | 与委派运行库分开，供运行记录与用量归因同步 |
| `~/.aaa/data/usage.db` | 用量账本：终态 run 与辅助调用的模型类型 × 渠道 × 模型 token 与冻结金额 | 派生数据，可删除重建 |
| `~/.aaa/logs/aaa.log` | 运行日志 | 超过 `log.max_bytes` 轮转，保留 `.1`、`.2` |
| `~/.aaa/history` | 输入历史 | 由 prompt-toolkit 维护 |

**验证入口**

```bash
./tests/run.sh                       # 模块回归，零网络
./tests/run.sh e2e [--pty]           # 真实渠道闭环（P0 + P1，`--pty` 追加交互面）
```

`tests/README.md` 维护用例清单与“已知测不了”；验证记录方式见 `AGENTS.md`。

## 四、依赖与可复现性

- `pyproject.toml` 声明直接依赖与 Python 版本范围，`uv.lock` 记录完整解析；`[tool.uv] constraint-dependencies` 约束传递依赖基线。安装与升级流程见 `AGENTS.md`。
- Python 下限由 `import tomllib` 决定；上限表示未验证版本不被自动选中，实测基线为 3.13.12。
- 锁保证解析结果与已验证环境逐包一致，不保证跨平台行为已验证；Windows 已有实测（GitHub `windows-latest`，含启动、工具、后台任务、假模型对话与打包），真实终端按键仍不在覆盖内，见 `tests/README.md`。

## 五、开发准则

- **文档只写当前结论，定期清理“已否决、决策记录、修改历史”残留。** 总架构、模块 `DESIGN.md` 与使用说明在每次收口和发布前检查；历史由版本控制保留，不进入正文。

## 六、开放边界：三处刻意不开放

扩展只加“数据”与“装配点”，不改“谁在执行、执行体是谁、工具从哪来”。以下三类因此不开放，不是遗漏：

- **原生工具与主进程任意代码**：原生工具是没有发现机制、契约与信任分级的进程内代码。允许 agent 自建原生工具，或把模型临场生成的任意代码放进 `aaa` 主进程执行（如 `exec` / 动态导入），都会直接绕过 OS 沙箱与权限边界、暴露宿主密钥与内部状态。新增进程内能力走 `tools` 模块或受信任的编程式扩展；模型生成的确定性脚本若要作为可复用资产运行，一律落入受 OS 沙箱与危险命令守卫约束的子进程执行，保存落盘须经 HITL 人工确认。
- **执行循环**：循环的所有权决定提示词、工具调用顺序、审批插入点与计量口径。覆写 `Model.response` 会让上游升级与本地行为互相污染，并让上述控制点外流。
- **运行期换模型**：模型身份是 `(渠道, 模型名)`，构造时与执行体绑定上下文窗口、工具调用格式、消息序列化与计价。换模型一律重建执行体、沿用会话 id；不做同一实例内的热替换，避免历史混排与用量、缓存归因失真。

代价是灵活性：要新增一类能力，正确路径是新装配点或新插件类别（先例：记忆引擎、知识引擎、知识库存储后端），不是接管执行点。

## 七、待定

- 记忆引擎生态：巩固、导出导入、异步队列、参考引擎与多租户尚未实现。
- **Windows OS 级沙箱（后置专项）**：macOS Seatbelt 与 Linux `bwrap` 已落地，Windows OS 沙箱（Restricted Token + 目录 ACL + MIC）列为独立后置专项；当前 Windows 显式上报不可用并由外层降级承接。见 [`sandbox-design.md`](sandbox-design.md)。
- **数据保留策略**：会话库只增不减；清理方式（TTL、按大小、手动命令）未定。后台任务状态在进程内，不涉及磁盘保留。
- **配置键增改流程**：新增可调项是否必须先在 `config/DESIGN.md` 记录并评审，未定。
