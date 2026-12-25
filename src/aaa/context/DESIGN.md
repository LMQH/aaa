# context — 模块设计

## 边界与目标

上下文压缩的参数与派生规则。只提供构造 Agno `Compaction` 所需的取值与函数，不持有会话、不执行压缩——压缩触发与折叠由 Agno 完成。

## 自动压缩与 handoff

- 上下文压缩始终由 Agno `Compaction` / `Agent.compact()` 执行；本模块只提供阈值与参数，不持有会话、不执行压缩。
- 宿主触发点（模型/会话/角色/续接/分叉切换 handoff、轮前预检、手动 `/compact`）由 `cli` 经 Agno 公开入口调用并显示进度与中文结果，设计见 [`docs/compaction-design.md`](../../../docs/compaction-design.md)。
- `context.auto_compact` 只控制宿主自动触发（切换 handoff 与轮前预检），不关闭 Agno 原生阈值压缩、溢出恢复与手动 `/compact`。
- 手动/宿主触发压缩的摘要用量经 `cli.compaction.record_result_usage` 写入 `aaa_aux_usage`（`model_type=chat`、`purpose=compaction`），由账本同步到 `/usage`，与运行内 `compaction_model` 同归 `chat` 分组；活动行与结果映射在 `cli/compaction.py`。

## 拥有者与不变量

- 所有取值来自 `config.toml`：`context.history_runs`、`context.compaction_budget`、`context.threshold_ratio`、`context.threshold_reserve`。
- 尾轮数的含义：设了压缩阈值后，压缩接管回放窗口，该值不再限制回放轮数，只决定折叠时保留多少尾轮原文；`history_runs(settings, window=W)` 对 ≤32k 窗口封顶 4 轮、≤64k 封顶 8 轮，>64k 保持配置原值。
- 压缩预算 `compaction_budget(settings, window=W)` 对小窗口封顶至窗口 20%（下限 1024），128k+ 保持配置原值。
- 阈值规则 `compact_threshold(window)`：`window - max((1-ratio)×window, min(reserve, 0.25×window))`，下限 1。固定 `reserve` 受窗口 25% 护栏约束，避免 8k/16k 小窗口退化为 1；128k+ 与原公式一致。
- 小模型适配与小窗口自适应档由 `resolve_small_model_profile(window, settings)` 统一派生，同时被 `runtime.build_agent`、`insight.collect` 与 `cli.state` 消费，保证界面展示与实际装配同源。
- 阈值只有一个来源：`runtime.build_agent` 用它装配 `Compaction`，`cli/app` 的状态条用同一个函数画预留标记。

## 对外接口

- `history_runs(settings, window=None)`、`compaction_budget(settings, window=None)`、`compact_threshold(window, settings)`、`resolve_small_model_profile(window, settings) -> SmallModelProfile`。
- `settings` 是只读接口（`get(path)`），本模块不 import `aaa.config` 的具体实现。


