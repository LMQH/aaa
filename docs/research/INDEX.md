# 调研索引

**性质**：本目录是独立的调研仓库，只提供事实、候选评估与源码核查。

- **仅供参考，不承诺作为实现基线。** 这里的结论不构成对任何实现的约束；只有被转述或复制进设计文档的结论才生效。
- **设计文档不引用本目录。** 架构与模块设计文档里不出现本目录的链接或路径；需要用到结论时，把结论本身写进设计文档。
- **治理独立。** 本目录按主题维护，不代表产品状态；代码或设计变更时，不强制同步本目录。

| 文档 | 内容 | 依据 |
|---|---|---|
| `Agent-Harness与Workflow架构综述.md` | 五家 harness 的架构与 workflow 形态综述 | 源码/官方文档取证（2026-11-12） |
| `harness-common-features.md` | 七个 harness 的共性机制：信任分级、计划门、上下文注入、压缩、MCP、技能、子代理、会话、HITL | 源码/二进制/数据目录取证 |
| `Harness最小实现公式模型与闭环实现准则.md` | 五项公式 `Provider + Tools + AgentLoop + Context + Boundary` 与闭环准则 | 方法论提炼 |
| `模型上下文治理方案.md` | 上下文切片、公理/定理、记忆契约与引擎边界的治理设计 | 五家实现交集提炼 |
| `Agno-SDK原生覆盖能力调研.md` | Agno 3.1.12 在 Provider/Tools/AgentLoop/Context/Boundary/运维上的原生覆盖与缺口 | 本机 agno 3.1.12 源码 + 官方文档 |
| `Agno与Pi-Core对比调研.md` | Agno 与 Pi 的两条起点：配置 vs 接缝，工作量与可介入性对比 | 本机源码 |
| `PersonalAgent与BusinessAgent架构差异调研.md` | 两种形态的四条结构性差异与十维对照；Agno、Pi Core、Hermes 三条技术线的租户化距离与选型含义 | agno 3.1.12 源码复核 + Pi/omp/Hermes 资料（2026-11-19） |
| [`hermes-delegation.md`](hermes-delegation.md) | Hermes `delegate_task` 全景深读：spawn/list/steer/stop 四模式、子代理构造、批量并行、live transcript、摘要预算、worktree 写隔离与心跳；与 aaa 现状逐维对照 | 本地源码快照（2026-11-26） |
| [`Harness控制面与沙箱执行边界源码调研.md`](Harness控制面与沙箱执行边界源码调研.md) | 主流 Harness（Codex CLI、Claude Code/`srt`、Gemini CLI 一/二代、OpenHands、SWE-agent/SWE-ReX、DSH/Pi/Hermes）控制面与沙箱执行边界源码取证、工程哲学及 `aaa` 现状对照 | 公开仓库源码/官方文档 + 本仓库源码核验（2026-12-09） |
| [`Agno空响应与截断处理上游追踪.md`](Agno空响应与截断处理上游追踪.md) | 模型上游空响应/截断在 Agno 3.1.12 被静默完成的机制定位、AAA 非交互空终态兜底（重试 + `EmptyFinalResponse`）、owner 对不子类化 provider 的红线裁决、上游 PR #11837 追踪与残留缺口 | 本机 agno 3.1.12 源码 + 2026-12-11 评测原始数据 + GitHub 查证（2026-12-13） |

新增调研：按主题建文件，开头一段写结论与置信度，并把条目补进本表。
