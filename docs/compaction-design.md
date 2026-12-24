# 上下文自动压缩、handoff 与生成提示文案

状态：**已实现（2026-12-24）**。owner 确认：备忘第 14 项（自动 handoff 与压缩）、第 17 项（上下文超限无压缩显示）与第 20 项（生成时提示信息文案优化）一并解决；触发覆盖多场景、优先保证体验完整与功能可用；复用 Agno 原生压缩机制；摘要模型使用切换后的新模型（Agno 默认 `Compaction.model = agent.model`）；不做中断，只显示「正在压缩上下文…」；增加配置开关 `context.auto_compact`（默认 `true`）；触发范围包含模型切换/会话/角色/续接/分叉与轮前预检；宿主压缩期间普通输入排队；场景 E（Agno 溢出恢复）按 Agno 自身行为不修改、不挂钩、不额外探测；外部压缩引擎暂不立项。3.2 文案表已按 owner 复核结果定稿（工具结果压缩用「正在压缩工具结果…」）。

现行机制见 [`src/aaa/context/DESIGN.md`](../src/aaa/context/DESIGN.md)、[`src/aaa/runtime/DESIGN.md`](../src/aaa/runtime/DESIGN.md)、[`src/aaa/cli/DESIGN.md`](../src/aaa/cli/DESIGN.md) 与 [`docs/memory.md`](memory.md)。本文维护跨模块方案与边界，不改变 Agno 执行路径；实现与不变量已同步到相关模块 `DESIGN.md`。

## 一、现状与缺口

| 机制 | 现状 | 缺口 |
|---|---|---|
| 轮首自动压缩 | `runtime.build_agent` 装配 Agno `Compaction(compact_at_tokens=compact_threshold(window, settings), uncompacted_runs=history_runs, compacted_token_budget=compaction_budget, on_context_overflow=True, enforce_min_fold_ratio=True)`；Agno 在轮首按本地估算触发压缩并发 `CompactionStartedEvent` / `CompactionCompletedEvent`，CLI 映射为活动行 `会话消息压缩中…` | 文案与「正在压缩上下文…」不统一；触发依据是本地估算，和服务端实际 `input_tokens` 可能不一致，出现状态条已 100% 但未触发轮首压缩、随后被上游拒绝的情况 |
| `/compact` | `dispatch` 直接同步调用 `state.runnable.compact(session_id=...)`，原样打印 Agno 返回的英文 `message` | 阻塞交互线程、无进度显示；失败/拒绝原因未本地化（例如摘要器返回空时的英文提示） |
| 溢出恢复（场景 E） | Agno 在请求被上游以超长拒绝后走 `_recompact_after_overflow` → `_finish_overflow_fold` 折叠并重试，全程**不发压缩事件**，失败只写日志 | 属 Agno 自身行为，aaa 不改执行路径；按 owner 决定不额外探测，期间沿用既有「等待模型响应…」+计时，由轮前预检降低发生概率 |
| 模型切换 handoff | `cli/state.set_model`、`set_model_table`、`apply_governance` 等重建 Agent 时只把 `context_tokens` 置空，不检查新模型窗口，不主动压缩 | 切到窗口更小的模型后历史仍原样保留，首轮请求可能超限；截图中“切模型自动 handoff + token 前后变化”的能力不存在 |
| 中断 | Agno `Compaction._summarize` / `_asummarize` 直接调用 `model.response` / `model.aresponse`，`Agent.compact` / `acompact` 与压缩流程中没有 `cancel_run` / `is_cancelled` 检查 | 无法中途取消一次正在进行的摘要调用；按 owner 决定不提供中断，只显示进度 |
| 生成时提示文案 | 阶段文案在 `cli/app.py`，事件活动标签在 `cli/run.py`，`cli/DESIGN.md` 记录同一份映射 | 术语偏技术或生硬、风格不统一（如“等待模型响应…”/“流式输出中…”/“记忆整理记录中…”）；见 3.2 |

## 二、已确认决策

- 触发覆盖多场景，优先保证用户体验完整、功能正常可用。
- 复用 Agno 原生压缩：不另造摘要存储、切分算法、归档与回放；宿主只在公开入口（`agent.compact()`）与事件/数据上协作。
- 摘要模型为切换后的新模型：切模型后重建的 Agent 默认把 `Compaction.model` 指向新的 `agent.model`，不新增摘要模型角色。
- 不做中断：经评估 Agno 3.1.12 不支持压缩中断，界面只显示进度与耗时，不展示“可取消”提示，也不做假取消。
- 活动行统一使用文案「正在压缩上下文…」；新增配置开关 `context.auto_compact`（默认 `true`）。
- 场景 E 按 Agno 自身行为：不修改 Agno、不包装模型、不解析日志、不读取数据做额外探测；期间保持既有等待状态，未来 Agno 补发压缩事件时自动消费。
- 纳入备忘第 20 项，统一优化生成时提示文案（见 3.2），与 14、17 同批实现与验收。
- 外部压缩引擎仅做可行性分析，纳入本文件「外部压缩引擎可行性评估」一节，未立项（owner 已确认暂不立项）。

## 三、机制设计

### 3.1 统一展示与结果映射

- 所有压缩/折叠活动在运行态活动行显示「正在压缩上下文…」+ 秒级耗时；替换现行 `会话消息压缩中…`（涉及 `cli/run.py`、`cli/DESIGN.md`）。其余阶段与活动标签按 3.2 统一。
- 压缩完成/被拒绝的结果由同一个映射函数从 Agno `CompactionResult`（`status`、`message`、`record`、`metrics`）转换为中文单行，供 `/compact`、切模型 handoff、轮前预检与轮首自动压缩共用；原始 `message` 只进日志（必要时 `verbose` 详情），界面不直接打印英文原话。
- 初始文案映射（具体措辞实现时按界面风格定稿）：

| `CompactionStatus` | 界面结论 |
|---|---|
| `compacted` | 已压缩上下文 · N 条消息 · before → after tokens |
| `not_enabled` | 当前未启用压缩 |
| `no_history` | 当前会话没有可压缩的历史 |
| `nothing_to_fold` | 没有需要压缩的历史（全部位于保留尾轮内） |
| `already_compacted` | 当前历史已压缩，无需重复压缩 |
| `not_worth_it` | 无需压缩：摘要成本高于可回收的上下文 |
| `summary_failed` | 压缩未完成：摘要模型未返回内容（原因见日志） |

未登记的 `status` 回退到通用中文结论；`record.tokens_before/tokens_after` 缺失时省略数字部分。轮首自动压缩的完成行沿用现有 `已压缩上下文 · N 条消息 · before → after tokens` 风格，与上表一致。

### 3.2 生成时提示信息文案（备忘第 20 项）

- 原则：提示文案描述“系统当前在做什么”，不暴露内部事件名或生硬技术术语；短语 + 省略号，与活动行 `图标 · 文案 · Ns` 匹配；同类状态统一前缀/语序。
- 阶段文案（`cli/app.py` 活动行映射）：

| 阶段/位置 | 现状 | 拟改 | 说明 |
|---|---|---|---|
| `starting` | 启动中… | 正在准备… | 轮次开始、尚未发出模型请求的准备阶段；“启动中”容易误解为应用启动 |
| `prefill` | 等待模型响应… | 模型预填充… | owner 本次点名修改；请求已发出至首个流式块的 TTFT 窗口 |
| `thinking` | 思考中… | 思考中…（保持） | 已是清晰通用表述；`ui.thinking_detail=summary` 的 `思考中… · 已思考 N 词元` 保持 |
| `streaming` | 流式输出中… | 正在输出… | “流式”偏实现术语，界面统一用用户可理解的输出状态 |
| `tooling` 兜底 | 执行工具… | 正在执行工具… | 正常路径显示具体工具名，仅兜底文案统一“正在…”语序 |
| `wrapping` / `activity` 兜底 | 正在收尾… / 正在收尾… | 保持 | 已清晰 |
| `phase=stopping` | 正在停止… | 保持 | 已清晰 |

- 事件活动标签（`cli/run.py`）：

| 事件/活动类别 | 现状 | 拟改 | 说明 |
|---|---|---|---|
| 上下文压缩（`Compaction*`） | 会话消息压缩中… | 正在压缩上下文… | 已按 14/17 决定；与 `/compact`、handoff 共用 |
| 记忆更新（`MemoryUpdate*`） | 记忆整理记录中… | 正在整理记忆… | 现文案“整理记录中”语序生硬 |
| 工具结果压缩（`Compression*`） | 压缩工具结果中… | 正在压缩工具结果… | 与上下文压缩区分（明确是工具结果而非对话上下文） |
| 会话摘要（`SessionSummary*`） | 生成会话摘要中… | 正在生成会话摘要… | 统一“正在…”前缀 |
| 前后置钩子（`Pre/PostHook*`） | 前置钩子 <名>… / 后置钩子 <名>… | 保持 | 扩展钩子名由用户/插件定义，保留原意 |

- 审计不改：`HumanEmitter` 中的英文状态 `Working…` 在交互模式被 `AppRenderer` 跳过，非交互由 `PlainEmitter` / `JsonEmitter` 走既有输出契约，不在本轮改名范围；审批、权限、错误等其他提示不在第 20 项范围。
- 同步更新 `cli/DESIGN.md` 活动行文案映射与相关测试断言；非交互 `PlainEmitter` / `JsonEmitter` 输出契约保持不变。

### 3.3 触发场景

配置开关开启时覆盖以下场景；关闭后只保留 Agno 原生阈值压缩、溢出兜底与手动 `/compact`（见 3.6）。

| 场景 | 触发条件 | 入口/位置 | 行为 |
|---|---|---|---|
| A 轮首自动压缩（Agno 原生） | Agno 本地估算达到 `compact_at_tokens` | `runtime.build_agent` 现有装配；事件在 `cli/run.py` | 保持 Agno 触发、切分、归档与存储；活动行改用「正在压缩上下文…」；完成事件继续输出压缩条数与 token 变化 |
| B 模型切换 handoff | 当前会话主模型身份变化，且可取得该会话最近一次真实 `input_tokens`，`input_tokens >= compact_threshold(新模型窗口, settings)`；无历史或取不到真实 token 时不猜测、不触发 | `/model` 直选、`/model next|prev`、表切换（`/model fast|default|deep` 等）、`/model types` 修改绑定导致当前 `chat` 主模型变化；会话切换、角色切换、重启续接后解析出的主模型与切换前不同且可取得最近真实 token 时同样检查 | 先按现有试构与持久化语义完成切换（失败不落盘）；切换成功后用新 Agent 调用 Agno `agent.compact(session_id=当前会话)`，摘要模型为新模型；成功/失败都只追加反馈，不回滚切换 |
| C 轮前预检 | 配置开启，用户提交新一轮前，上一轮真实 `input_tokens >= compact_threshold(当前窗口, settings)` | 提交消息进入 worker 前（空闲到运行之间） | 用 Agno `agent.compact()` 先压缩一次并显示「正在压缩上下文…」；成功后继续本轮，失败则提示并继续本轮（不重复重试）；同一真实 token 值只尝试一次，避免每轮重复开销；用于弥补本地估算与服务端实际 token 的偏差，覆盖第 17 项“100% 后长时间无响应”路径 |
| D 手动 `/compact` | 用户显式输入 `/compact`，空闲时 | `cli/commands/dispatch.py` | 放入后台前台任务执行，活动行显示「正在压缩上下文…」；完成后按 3.1 输出中文结果；成功时按现有约定把 `state.context_tokens` 置空，等待下一轮真实统计刷新 |
| E 溢出恢复（Agno 内部） | 上游以超长拒绝，Agno 折叠并重试 | Agno 内部 `_recompact_after_overflow` / `_finish_overflow_fold` | 不修改、不挂钩、不额外探测（Agno 自身行为）。期间界面沿用既有「等待模型响应…」+计时；重试成功后按真实 `input_tokens` 刷新上下文条；失败走既有错误/fallback 路径；由场景 C 降低发生概率；若 Agno 未来补发压缩事件，现有事件消费自动呈现 |

**模型切换 handoff 的范围说明**：所有导致当前会话主模型身份变化且会话空闲的入口都走同一个检查点，不把触发逻辑分散在单个命令里；试构/持久化失败时保持现状，不触发 handoff。`/new` 无历史不触发；`/fork` 继承的历史按新会话当前模型同样走检查；只改思考档位或同模型重建不触发。

### 3.4 摘要模型与用量

- 摘要调用使用切换后的新模型：切模型重建的 Agent 的 `Compaction.model` 由 Agno 初始化为 `agent.model`；轮前预检、`/compact` 与轮首压缩使用当前 Agent 的主模型。不新增模型角色，不改变模型治理面。
- 摘要用量由 Agno 以 `compaction_model` 指标累加到 run/session；运行内压缩沿用现有归组（`usage/report.py` 把 `compaction_model` 归入 `chat`）与主渠道 `model_channels` 归因。手动/宿主触发压缩（无 run metrics）由 `cli.compaction.record_result_usage` 从 `CompactionResult.metrics` 提取用量写入 `aaa_aux_usage`（`model_type=chat`、`purpose=compaction`），随账本同步进入会话统计与 `/usage` 的 `chat` 分组。
- 摘要失败（空摘要、超时、窗口不足等）由 Agno 返回 `summary_failed`，不修改历史、不生成压缩记录；界面按 3.1 提示，不改变模型切换结果。

### 3.5 执行与交互

- 宿主发起的压缩（B/C/D）在 worker 线程执行，不阻塞 UI 事件循环；复用现有运行活动行/计时器机制（或等价的单一前台任务状态），期间显示「正在压缩上下文… · Ns」；同一时间只允许一个压缩任务。压缩期间普通用户输入按现有队列排队，压缩结束后按序派发；`/exit`、`/restart`、`>` 透传等特殊命令沿用既有运行中规则处理，不排队。
- 不提供取消入口，不显示 Enter/Esc 可取消提示；Esc/Enter 在压缩期间的按键按普通空闲前不可用处理或忽略，不产生“已取消但实际仍在执行”的假象。
- 成功后：B/D/C 都把 `state.context_tokens` 置空（或等待下一轮真实统计刷新），状态条不把本地估算当实际占用显示；输出一行压缩结果。
- 失败后：模型切换已生效的不回滚；历史保持原样；只输出中文原因；不自动循环重压；下一轮仍由 Agno 原生阈值压缩与溢出恢复兜底。
- 轮首自动压缩（A）沿用 Agno 事件驱动，不增加宿主阻塞；其完成提示与 3.1 共用映射，是否输出沿用 `ui.activity_detail` 档位。

### 3.6 配置开关

- 新增布尔键 `context.auto_compact`（默认 `true`，归「模型与上下文」页，经 `/config` 修改、立即生效）：控制宿主自动触发的压缩（场景 B 模型切换 handoff、场景 C 轮前预检）。
- 关闭后：不发生切模型 handoff 与轮前预检；Agno 原生轮首阈值压缩与溢出恢复仍作为上下文安全底线保留，手动 `/compact` 始终可用。如需完全关闭 Agno 自动压缩，另行讨论，不在本项范围。
- 键进入 `config/settings.py` 键表、`/config` 设置视图与测试覆盖检查；生效方式 `immediate`（宿主读取设置即可，无需重建 Agent）。

### 3.7 模块边界与改动落点

- `context`：保持参数与阈值函数为唯一来源；必要时补纯函数判定（如是否达到阈值），不持有会话、不执行压缩。
- `runtime`：`build_agent` 继续用同一入口装配 Agno `Compaction`；本项不改执行路径，摘要模型沿用 Agno 默认（新模型）。若未来外部摘要提供者立项，只从 `Compaction(model=...)` 装配点接入。
- `cli`：`cli/compaction.py` 承载文案常量、`CompactionResult` 中文映射、阈值判断与摘要用量补记；`cli/app.py` 统一模型/会话切换 handoff 检查点、轮前预检、`/compact` 后台执行与 `context.auto_compact` 读取，`cli/controller.py` 提供不可取消的后台压缩任务与输入排队，`cli/run.py` 按 3.2 统一提示文案；状态条/活动行不显示假取消。
- `config`：新增 `context.auto_compact` 键、设置页映射与校验测试。
- `usage`：新增 `ledger.latest_session_request(session_id)` 只读最近主模型真实 `input_tokens/model_id` 供会话切换判断；手动/宿主压缩摘要用量写入 `aaa_aux_usage` 并随账本同步进入 `/usage` 的 `chat` 分组。

### 3.8 不变量

- 压缩的触发校验可由宿主在公开入口调用，但摘要、切分、归档、记录、回放始终由 Agno `Compaction` 完成；aaa 不自建压缩循环、不复制压缩算法、不改写 Agno 执行点。
- 模型切换成功与否只由现有试构/持久化决定；handoff 失败不回滚切换、不改历史。
- 压缩成功后的下一次真实请求前不重复触发同一 token 值的自动压缩；不因压缩失败自动循环重试。
- 活动文案统一为「正在压缩上下文…」，其余提示文案按 3.2 映射；不展示不存在的取消能力。
- 场景 E 不新增宿主探测或特殊提示，保持 Agno 既有行为。
- 开关关闭只关闭宿主自动触发，不破坏 Agno 原生压缩与手动压缩。
- 压缩归档、原文可检索能力与现有 `search_compacted_history` 工具语义不变。

### 3.9 验收与测试

- 新增/扩展离线测试（临时 HOME、临时 sessions.db、假模型）：
  - 3.1 状态映射：全部 `CompactionStatus` 值有中文结论，`summary_failed` 不泄露英文原话到界面。
  - 3.2 文案：阶段文案与活动标签按映射表输出（含 `模型预填充…`、`正在输出…`、`正在准备…`、`正在压缩上下文…`、`正在整理记忆…` 等），`cli/DESIGN.md` 与现有 `test_cli_disclosure` 断言同步更新；非交互 `PlainEmitter` / `JsonEmitter` 契约不变。
  - 场景 B：目标窗口更小且真实 token 达阈值时触发一次、摘要使用新模型、切换成功输出 token 变化；窗口更大、同模型、无历史、真实 token 未知、开关关闭、摘要失败时不触发/不回滚；覆盖 `/model` 直选、next/prev、表切换、`/model types` 绑定变化，以及会话/角色切换路径。
  - 场景 C：真实 token 达阈值时轮前压缩一次并继续本轮；失败只提示不阻塞；同一 token 值不重复尝试；`context_tokens` 置空。
  - 场景 D：`/compact` 走后台任务显示「正在压缩上下文…」；各状态中文输出；成功清空 `context_tokens`。
  - 场景 E：不新增检测逻辑与专属提示；回归既有等待状态与错误/fallback 路径，确认不改执行点。
  - 配置键：默认值、开关关闭行为、`/config` 可见与校验、设置覆盖测试。
  - 用量：新模型摘要的 `compaction_model` 用量进入会话账本与 `/usage` 归因。
- 回归：现有 `tests/test_cli_disclosure.py` 活动行断言、`tests/test_units.py` 阈值与配置测试、`tests/e2e.py` P1.7/P1.8 压缩与归档检索用例保持通过；`./tests/run.sh` 全量通过；`uvx ruff check` 通过。
- 人工/PTY 走查：切小窗口模型出现「正在压缩上下文…」并输出结果；上下文接近 100% 时轮前预检有可见反馈；`/compact` 有进度与中文结果；确认界面不出现假取消提示；活动行/活动标签新文案符合 3.2 映射表。

## 四、Agno 中断能力评估

- `Agent.compact()` / `Agent.acompact()`（`agno/agent/agent.py`）直接调用 `_messages.compact_session` / `acompact_session` → `compact_now` / `acompact_now`。
- `Compaction._summarize` 调用 `model.response(messages=...)`，`_asummarize` 调用 `await model.aresponse(messages=...)`；`agno/compaction/*.py` 中没有取消标志或 `is_cancelled` / `raise_if_cancelled` 检查，`compact` / `acompact` 也不接收取消令牌。
- Agno 的 `cancel_run` 仅登记被取消的 run id，只有 `Agent.run()` 流程中的检查点会消费；压缩是独立于 run 检查点的同步/异步调用。
- 结论：Agno 3.1.12 不支持中断正在进行的压缩摘要调用。按 owner 决定：界面只显示进度，不提供中断；若未来 Agno 提供取消能力再评估。

## 五、外部压缩引擎可行性评估（只分析，未立项）

目标设问：像记忆引擎一样把「压缩口」开放给外部引擎是否可行。

**结论：只能把外部引擎做成“外置摘要提供者”，不能做成替换 Agno 压缩编排的完整压缩引擎。** `Compaction` 唯一适合扩展的装配点是 `model`（摘要模型）；触发阈值、切分边界、归档、记录持久化、摘要消息注入与归档检索都由 Agno 执行路径内部完成，aaa 不得覆写，外部引擎也没有可挂的切分/归档钩子。因此外部引擎可接管的是“给定待压缩消息与预算，返回摘要文本”，其他语义仍归 Agno。

可行形态与工作量评估：

1. **进程内摘要插件（推荐先评估的形态）**：新增类似记忆引擎的 aaa 插件发现（本地文件/entry point，发现阶段不执行代码），协议只接收渲染后的待压缩消息、上一份摘要、目标预算与归档提示，返回摘要文本；aaa 在 `model`/`context` 适配层提供一个符合 Agno `Model` 调用契约的包装器，经 `Compaction(model=...)` 装配。需要定义插件信任边界、超时、失败语义（返回空摘要会让 Agno 报告 `summary_failed`，不产生压缩记录）、用量统计（外部调用无 Agno `metrics`，只能记账或标未定价）与配置选择面。工作量中等，不触碰 Agno 执行点。
2. **服务化外部引擎（HTTP/IPC）**：可复用记忆服务已有的服务记录、通用 HTTP/IPC 客户端、握手与凭证管理模式；但压缩发生在关键路径上，必须新增超时/失败降级策略、不可中断的等待说明、会话内容离开本进程的隐私与信任边界、外部模型用量与计费归属（与项目“模型身份是 `(provider, model_id)`”的治理口径冲突，需要单独定义），以及卸载清理约定。工作量与运维成本明显更高。
3. **替换压缩触发/切分/归档存储/检索**：与“Agno 拥有执行路径”“扩展只挂公开装配点”的红线冲突，不可行；不建议。
4. **替代现成能力**：若只是想换一个更便宜/更强的摘要模型，现有模型治理已可通过 `fast`/`tiny` 等模型类型或 `Compaction.model` 指定模型，无需外部引擎；当前已确认摘要用新模型，外部引擎只针对“希望第三方/本地专用压缩服务”这一额外需求。

推进前需要先讨论的问题：是否真的需要外部摘要服务、目标是进程内插件还是服务化、是否允许会话内容发给外部进程、失败时是保留 Agno 原始摘要（主模型）作为回退还是直接提示失败、外部用量如何记账、配置入口放 `/config` 还是独立命令（语义值不进 `/config` 的现有口径）、插件与服务的卸载和生命周期边界。该方向不影响 14/17 先用内置 Agno 机制落地。owner 已确认本项**暂不立项**。

## 六、边界与后续

- 本项范围：备忘第 14、17、20 项；不覆盖 Agno 内部溢出恢复的实时事件（不修改 Agno，期间沿用既有等待状态）、压缩中断、外部压缩引擎实现、模型摘要角色治理调整。
- 已实现：配置键 `context.auto_compact` 只控制宿主自动触发；触发范围含 `/model` 各入口、`/model types`、会话/角色/续接/分叉切换；轮前预检纳入首批；宿主压缩期间普通输入排队；外部压缩引擎暂不立项；场景 E 按 Agno 自身行为不做额外处理；3.2 文案映射表及中文结果映射已落地。
- 验证证据见 `HANDOFF.md`；后续如推进外部压缩引擎或上游 Agno 事件补齐，另行设计。
