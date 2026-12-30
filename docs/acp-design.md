# ACP 外部程序集成面设计（`aaa acp`）

**状态：目标设计已拍板（2026-12-30），放入后续排期，尚未实施（见 [`memo.md`](memo.md)）。** 本文维护 `aaa` 作为标准 **ACP（Agent Client Protocol）Server** 被外部程序调用的跨模块设计、协议映射与运行期不变量。产品总战略见 [`product-design.md`](product-design.md)，系统架构与运行期契约见 [`architecture.md`](architecture.md)，项目红线见 [`AGENTS.md`](../AGENTS.md)。

---

## 一、定位与目标

在 `aaa`「一核多面」总战略下，`aaa acp` 是同一套统一本地 Agent 核心面向**外部程序集成面**的标准协议入口。除终端直接交互外，通过新增 `aaa acp` 子命令提供标准 JSON-RPC 2.0 over stdio 接入协议，使支持 ACP 的外部编辑器与多 Agent 编排宿主（如 Orca、Zed、JetBrains、Neovim）无需为 `aaa` 编写专属插件，即可直接把 `aaa` 作为原生执行引擎调度。

### 与既有模式的职责分工

| 入口 | 目标场景 | 多轮状态与交互审批 |
|---|---|---|
| `aaa`（默认交互 REPL） | 人在终端内直接使用完整能力（`/insight`、`/usage`、`/config`、`/workflow` 前台交互等） | 完整交互 |
| `aaa -p` / `aaa --mode json` | 单轮脚本、管道与离线评测 | 单轮退出，固定 `ApprovalPolicy=never` |
| **`aaa acp`（本设计）** | **外部编排宿主与 IDE 长连接调用 `aaa` 本地 Agent 核心** | **多轮持久会话、流式事件、宿主侧审批弹窗与实时取消** |

### 明确边界（不做）

- **只做 ACP Server，不做 ACP Client**：`aaa` 是被调用的本地 Agent 核心，不通过 ACP 反向封装其他外部 Harness。
- **不自造协议轮子**：直接引入官方 `agent-client-protocol` Python SDK 承接协议模型与 stdio 传输，不手写平行 JSON-RPC 协议层；进入实施排期时同步更新 `pyproject.toml`、`uv.lock` 并按依赖升级约定执行真实渠道 e2e。
- **不引入常驻守护进程与远程网络监听**：首版只走标准 `stdio`（由宿主按需拉起、随宿主生命周期退出），不做 HTTP/WebSocket/IM 网关。
- **不委托宿主 `fs`/`terminal` 反向代理**：首版始终使用 `aaa` 自有统一工具面、OS 硬沙箱（Seatbelt / `bwrap`）与后台委派/Workflow，仅在需要人工确认时桥接宿主权限弹窗。
- **严守 YAGNI 与既有红线**：不增加在线预算/金额熔断，也不额外叠加冗余的无头时长或轮次硬熔断层；用量只在回合结束后归因入账 `usage.db`。
- **坦然接受能力分层**：ACP 只承接跨宿主标准公约数；终端专属的重度面板（`/insight`、`/usage`、`/config` 六页签）留在原生 REPL 中，不在 ACP 中勉强映射。

---

## 二、架构接入点与并发模型

`aaa acp` 作为独立协议适配层（拟落位 `src/aaa/acp/` 或 `src/aaa/cli/acp/`，不 import `prompt_toolkit` 或 `questionary`），经官方 ACP Python SDK 接入现有本地 Agent 核心，不自建 Agent 循环：

```text
外部宿主（编排器 / IDE）
   │  ACP over stdio（官方 agent-client-protocol SDK；stdout 仅输出协议帧）
   ▼
aaa acp 协议适配层（零 prompt_toolkit 依赖）
   ├─ initialize / session/* ──→ 会话管理（sessions/）+ AppState 装配（cli/state.py）
   ├─ session/prompt         ──→ stream_run / stream_continue（cli/run.py）+ Agno Agent.run()
   ├─ session/update         ◄── AcpEmitter（与 HumanEmitter / JsonEmitter 同级）
   ├─ session/request_permission ◄─→ approve_requirements 回调桥接（boundary.judge）
   └─ session/cancel         ──→ CancelScope（model/transport.py）+ kill_process_tree（sandbox/_process.py）
```

### 对现有核心的直接复用

1. **事件流与审批主循环**：复用 [`src/aaa/cli/run.py`](../src/aaa/cli/run.py) 中的 `stream_run`、`stream_continue`、`_RunContextScopes`、`_EventStreamReducer` 与 `approve_requirements`，新增 `AcpEmitter` 实现同一事件协议，不复制执行与暂停续跑逻辑。
2. **安全与硬隔离**：继续经 `boundary.judge`（`SandboxPolicy × ApprovalPolicy` + 危险命令清单 + 关键路径检查）与 `sandbox`（macOS Seatbelt / Linux `bwrap`）强制执行；宿主通过 `session/request_permission` 回复拒绝或超时，一律按拒绝回填模型，绝不绕过 `boundary` 扩权。
3. **可中止取消链路**：收到 `session/cancel` 后立即触发当前轮次的 `CancelScope`（同步传输层亚秒级唤醒）与前台子进程整树终止（`kill_process_tree`），以 `stopReason: "cancelled"` 收口。
4. **用量与记忆**：`usage.ledger` 仍只在每轮结束后归因入账 `usage.db`；若配置了共享记忆引擎（如 `miniviking`），沿用既有 `MemoryHost` 与 `MemoryIdentity` 自动召回与观察。

### 并发多进程与锁模型（已拍板）

现行交互入口 [`src/aaa/cli/app.py`](../src/aaa/cli/app.py#L1302) 对 Agent 实例加独占进程锁（`.agent.lock`），无法支持外部宿主并行拉起多个子进程。`aaa acp` 采用以下并发模型：

- **放开实例级独占锁**：多个 `aaa acp` 子进程允许并发共享同一 Agent 实例（默认 `amaterasu`）的配置、密钥、角色库与技能定义。
- **单进程单工作区**：每个 `aaa acp` 子进程绑定一个工作区 `cwd`（由 `session/new` 传入），避免同一进程内跨目录切换引入状态串扰。
- **会话级写锁**：依托 `sessions.db` / `usage.db` 的 SQLite WAL 与 5 秒锁等待支持多进程落盘，并改为按 `sessionId` 加会话级互斥锁防止同一会话被双写；删除实例与数据迁移等破坏性管理操作仍检活全部进程。

---

## 三、协议面规划

### 3.1 首版交付范围（已拍板）

首版覆盖核心执行闭环与会话续接，共 8 个核心方法/通知：

| ACP 方法 / 通知 | 方向 | 映射到 `aaa` 的行为 |
|---|---|---|
| `initialize` | Client → Agent | 协商 `protocolVersion`，返回 `agentInfo`（`aaa` 与当前版本）与 `agentCapabilities`（声明 `loadSession: true`、`sessionCapabilities.list`、`promptCapabilities.image` 等） |
| `session/new` | Client → Agent | 接收宿主工作区 `cwd` 与可选 `mcpServers`，将宿主传入的 MCP 与 `aaa` 既有 MCP 合并装配，生成并绑定 `sessionId` |
| `session/load` | Client → Agent | 按 `sessionId` 复用 [`src/aaa/sessions/`](../src/aaa/sessions/DESIGN.md) 恢复历史会话，按协议经 `session/update` 回放历史 |
| `session/list` | Client → Agent | 列出当前工作区或实例的历史会话清单，供宿主历史侧栏与续接入口消费 |
| `session/prompt` | Client → Agent | 接收文本与图片内容块，驱动一轮 `stream_run`（含暂停后 `stream_continue`），终态返回 `stopReason`（`end_turn` / `cancelled` / `max_tokens` / `refusal` 等） |
| `session/update` | Agent → Client（通知） | 实时流式推送助手文本块、思考块、工具调用开始与终态结果（脱敏摘要与变更路径） |
| `session/request_permission` | Agent → Client（请求） | 当 `boundary.judge` 判 `confirm`（越界写、危险命令、提权、无沙箱降级、未声明只读外部工具、`ALWAYS_ASK_TOOLS`）时暂停，向宿主发出审批请求并等待 `allow_once` / `allow_always` / `reject_once` / `reject_always` |
| `session/cancel` | Client → Agent（通知） | 触发活跃 `CancelScope` 与子进程取消，干净终止当前回合与未完成后台委派 |

### 3.2 仓库信任与后续增强

- **仓库信任策略（已拍板）**：`session/new` 绑定 `cwd` 遇到项目级 `.aaa/` 扩展（技能/模式/MCP）时，默认仅加载已信任仓库、绝不在无交互终端阻塞等待确认；提供 `aaa acp --trust-repo` 供受信任宿主显式放行。
- **第二批增强（不进首版）**：`session/set_mode` 或 Session Config Options（向宿主暴露权限档、`default`/`plan` 工作模式及模型档位切换，切换一律按红线重建执行体）。

---

## 四、运行期契约与不变量

1. **stdout 绝对纯净**：ACP 模式下，任何启动横幅、Agno 终端 handler、警告打印、扩展日志与依赖库输出**绝不能写入 stdout**；所有日志走 `~/.aaa/logs/aaa.log` 与按需 stderr，保证协议帧流零污染。
2. **依赖单向与无 UI 依赖**：ACP 入口与适配层不得 import `prompt_toolkit` 或 `questionary`，保证冷启动轻量、无 TTY 环境下稳定运行。
3. **Agno 拥有执行路径**：严禁覆写 `Model.response` 或自建工具循环；审批暂停与续跑严格走 Agno 原生 `RunPausedEvent` / `continue_run`。
4. **静默不扩权**：当宿主声明不支持权限弹窗或启动参数指定 `--approval never` 时，所有需确认动作一律返回 `deny` 回填模型，不静默放行。
5. **进程退出必清理**：收到 EOF、SIGTERM 或连接关闭时，依次取消在途请求、清理 `BackgroundDelegation`、关闭 MCP 连接、执行 `shutdown_all_managed_jobs()` 并释放会话锁，不留孤儿进程。
6. **成本治理不进运行路径**：不在运行中做在线预算/金额拦截，仅在回合结束后归因入账 `usage.db`。

---

## 五、实施门禁与验收标准（进入排期后生效）

1. **依赖引入与锁文件门禁**：在 `pyproject.toml` 加入官方 `agent-client-protocol` 依赖后，按 [`AGENTS.md`](../AGENTS.md) 显式更新 `uv.lock`（`AAA_ALLOW_LOCKFILE_CHANGE=1`）并执行完整真实渠道 e2e 验证既有主路径无回归。
2. **离线协议回归**：无网络、无 TTY、无 `prompt_toolkit` 环境下，通过真实子进程 `stdin/stdout` 走通 `initialize` → `session/new`（含 `mcpServers` 合并与仓库信任门控）→ `session/prompt`（流式文本/思考/工具调用）→ `session/request_permission`（允许/拒绝）→ `session/cancel`（亚秒中止）→ `session/list` / `session/load` → 并发双进程共享实例不冲突、同会话互斥 → 退出零残留进程；断言 stdout 无任何非协议杂散输出。
3. **安全边界不变量**：断言 `read-only` / `workspace-write` 下 OS 沙箱、越界写确认与危险命令拦截与 REPL 行为一致；`never` 档或宿主拒绝权限时绝不放行。
4. **外部宿主真机联调**：将 `aaa acp` 配入真实多 Agent 编排宿主（如 Orca）的自定义 ACP 执行器配置中，实机走通单工作区多轮编码、历史会话续接、权限审批弹窗、中途取消与并发多窗口调用。
5. **文档收口**：验收后将核心机制与不变量浓缩进对应模块 `DESIGN.md` 与 [`commands.md`](commands.md)，本设计稿留存用于复核。
