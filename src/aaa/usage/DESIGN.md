# usage — 用量与花费

## 边界与目标

把 Agno 已写好的 run metrics 换算成「渠道 × 模型」的 token 与美元，并用独立账本
冻结历史花费。只读 `sessions.db` 与调用方显式传入的委派子任务库 `delegation-runs.db`，
只写自己的 `usage.db`；不进入运行路径（`docs/architecture.md` 铁律 2）：不做预算拦截、
不做在线估算。

## 拥有者与不变量

- **tokens 不重记**。来源只有 `agno_runs.run_data['metrics']`：顶层是 run 汇总，
  `details` 按 Agno 的 `ModelType`（`model` / `compaction_model` /
  `session_summary_model` / `memory_model` …）分组。没有 per-request 数据，也不去造。
- **单价归价目表，金额归账本**。价目表在 `secret.yaml` 的
  `providers.<id>.models[].cost`（美元 / 百万 token），是
  `(渠道, 模型)` 的属性；`usage` 通过注入的取价函数读取，不认识 `Catalog`。
- **成本在入账时算好并冻结**。改价不影响历史，也没有重算命令；只有未定价的行会
  在后续同步时被补算一次（只补空，从不改写已有金额）。例外是 run 后来又被更新的行
  （如 `/redo` 之后）：它会被整行重读，按重读那一刻的价目重算，冻结只对没被重读的行成立。
- **账本单独一个文件**（`~/.aaa/data/usage.db`）：它是派生数据，删掉能重建；
  与 Agno 的表不共享事务，也不在运行期争 `sessions.db` 的写锁。
- **只有终态 run 入账**：`COMPLETED` / `CANCELLED` / `ERROR` / `REGENERATED`。
  `PAUSED` / `RUNNING` 的 metrics 还在长，入账会得到半份数字。
- **幂等**：主键 `(run_id, model_type)`；同步时对同一 run 先删后插，并以
  `run_updated_at` 判断是否需要重放（`continue_run` 会更新同一 run 的 metrics）。
- **未知不猜**：渠道未知、模型没配价、缺少 metrics，一律记为未定价/未入账并计数，
  不用默认价兜底、不补零。
- **复制来的轮次不入账**：`forked_from_session_id` 指向别的会话的 run 是会话分叉的副本，用量已在原会话入账；分叉不重复计费。
- **子任务归主会话**：委派子任务的 run 落在独立库、挂在各自的随机会话下。派发时在 run
  metadata 写入 `aaa_parent_session_id` 与 `aaa_model_channels`（后者口径同主对话的渠道
  归因；带 `aaa_` 前缀的键不进返回给模型的行），账本按前者填 `parent_session_id`、按后者
  取价；会话合计 = 本会话的 run + 它派出的子任务。
- **分叉继承值单独落账**：复制来的轮次不入账，分叉会话的累计因此无法从 run 推出来；
  分叉时把状态条上的累计写进 `usage_bases`，之后切回或重启都按「继承值 + 自己的 run」回填。
- **缓存读只收一次**。Agno 报的输入 token 在 OpenAI 兼容协议与 Gemini 下已含缓存读，Anthropic 不含。
  计价用计费输入（`billable_input`：输入减缓存读，Anthropic 不减），token 列照原样入账；
  账本另存计费输入，供之后补价使用；升级前入账的行没有这个值，一律沿用旧算法。

## 渠道归因

Agno 的 run 只记 provider 类名（`"OpenAI"`），区分不了同一模型在两个渠道上的价。
因此运行路径（`stream_run` 正常轮次与 `stream_continue` 的 `/edit`、`/redo`）统一在 metadata 中写入 `channel`、`role_channels`（按角色记录独立渠道，如 `memory_model`）与 `model_channels`（主表 `[primary, *fallbacks]` 唯一归属渠道；跨渠道同名 `model_id` 显式写入 `None`）。账本入账时对 `memory_model` 等独立角色查 `role_channels`，对主对话查 `model_channels`——遇到 `None` 或未知来源严格按「未知不猜」记 `channel=NULL` 永久未定价，不为旧账本补归因。

## 数据

`usage_events`（主键 `(run_id, model_type)`）：渠道、模型、会话、cwd 快照、
`created_at`（UTC 秒）、`run_updated_at`、四类 token + reasoning、`cost_total`、
`parent_session_id`（子任务 run 指向派出它的主会话，其余为空；旧账本在同步时自动补列）、
`billable_input_tokens`（计费输入，即扣掉已含缓存读之后的输入；升级前入账的行为空）。

`usage_bases`（主键 `session_id`）：会话分叉那一刻继承自父会话的四类 token 与金额，
只在回填该分叉会话时加上，不进周期报表。

报表只从账本聚合，不回查 `sessions.db`；`cwd` 与 `created_at` 都是入账时的快照，
目录改名或会话删除不改变历史归属。

## 对外接口

- `cost.cost_of(cost, input, output, cache_read, cache_write, at) -> float | None`：
  纯函数；`input` 传 `billable_input` 的结果，`at` 为本地时间，用于峰谷乘数。
- `cost.billable_input(input_tokens, cache_read_tokens, provider) -> int`：按输入单价计费的输入，
  输入已含缓存读的协议先扣掉缓存读。
- `cost.multiplier(cost, at) -> float`：低谷窗口内返回 `off_peak.multiplier`。
- `ledger.sync(price, sessions_db, usage_db, delegation_db=None) -> SyncResult`：
  增量入账 + 补算；只重读账本里没有或入库后又更新过的 run。`delegation_db` 是委派
  子任务库，由调用方显式传入。
- `ledger.session_totals(session_id, usage_db) -> SessionTotals`：该会话及其派出子任务
  的用量与金额合计，加上分叉时继承的累计；账本或记录不存在时全为零。
- `ledger.cost_events(events, price, at) -> float | None`：逐条
  `(渠道, 模型, 输入, 输出, 缓存读, 缓存写, 协议)` 计价求和，供状态条即时计入子任务花费；
  全部未定价返回 `None`。
- `ledger.record_base(session_id, usage, cost, usage_db)`：记下分叉会话继承的累计，
  只供该会话回填，不进周期报表。
- `report.report` 与 `report.series`：按本地自然日窗口读取明细，按 `输入 + 输出` 降序；时序桶和明细同源、同截止时刻。命中率分母为缓存读与计费输入之和；无命中信息或旧记录缺少计费输入时不估算。
- `report.summary_all`：从账本读取累计明细、活跃日、日峰值和按主会话去重的会话数；使用记录数为 `(run_id, model_type)` 行数，不代表模型请求次数。

## 已定口径

- **金额单位**：美元。网关按人民币报价时由用户换算后填入。
- **合计 token**：`输入 + 输出`（与 Agno `total_tokens` 同义）；缓存读单列，
  不并入合计，避免与「prompt_tokens 已含缓存」的厂商口径重复计数。
- **周期**：本地时区，今天、含今天的近 3 / 7 / 30 个自然日、累计，均截至打开时刻。
- **峰谷价**：`cost.off_peak.{multiplier, windows}`，窗口写本地 `HH:MM`，允许跨午夜；
  窗口由用户按渠道声明，不内置任何厂商规则。
- **角色**：不单独成行，合并进 `(渠道, 模型)`；`model_type` 留在账本里，将来要分
  角色时不用重建表。

## 已知限制

- `cache_write_tokens` 只有部分厂商上报（OpenAI 兼容端点通常没有），该列可能恒为 0。
- 渠道字段上线前的历史 run 永久未定价，这是有意的——猜渠道会算错价。
- 账本删掉重建后，分叉继承值无法还原：它是分叉那一刻的内存快照，不是从 run 推出来的，
  这类会话会只剩分叉之后的用量。
- 2026-12-10 之前入账的行按旧算法计价：那时缓存读在输入单价之外又被收了一次。已有金额已冻结，
  不重算；这些行补价或因 run 更新被重读时也沿用旧算法（它们的计费输入一直留空，空就是旧算法的标记）。
- 金额精度按 `REAL` 存，单条小到 1e-6 美元级；展示时按量级自适应小数位。
