# 备忘录

**产品定位（已确认）：AAA 是 Personal Agent（个人智能体），由个人拥有和掌控。** 目标是让 Agent 实例独立常驻，CLI 和 IM 都是控制入口。用户离开终端后，已获授权的任务仍可继续，用户可从其他获授权的入口接续。详见[常驻运行与多入口控制总设计](agent-runtime-design.md)（目标设计，待 owner 验收，尚未实施）。

以下记录暂不执行、但需要保持可见的计划与待决议项。产品战略总纲见 [`product-design.md`](product-design.md)，可选 Router 层的独立技术设计与进度见 [`router-design.md`](router-design.md)。

每条写清「状态 / 触发条件 / 做法 / 为什么现在不做」，决议并落地或淘汰后即删，不留变更痕迹。

---

## 一、长期目标与待实施设计

> **说明**：以下为已形成独立设计稿、但尚未实施或尚未通过验收的长期方向。产品分阶段路线（基础 Harness → 前后台并行 → 同仓库并行写）见 [`product-design.md`](product-design.md)；每条只留导航与判断，细节以链接的设计文档为准。

### 常驻运行与多入口控制

- 状态：目标设计，待 owner 验收，尚未实施（[`agent-runtime-design.md`](agent-runtime-design.md)）。
- 触发：owner 验收设计后启动下一大迭代；交付顺序为先运行、再入口、后渠道。
- 做法：Agent 实例独立常驻并拥有自己的会话、任务队列与待决事项；CLI 与 IM 共用一套控制与投递契约，一个任务可跨多个 Run，不因客户端断线重连而重复执行；首批用微信 ClawBot 验证闭环、飞书验证第二渠道扩展性。
- 为什么现在不做：当前重心仍是单机终端可用的基础 Harness，设计尚待 owner 验收；常驻生命周期、权限与数据迁移边界需要先明确再实施。

### 共享记忆引擎服务与通用外置记忆引擎协议

- 状态：设计已确认，尚未实施（[`memory-engine-design.md`](memory-engine-design.md)）。
- 触发：需要多个 aaa 实例共享同一份记忆模型/服务，或推进外置记忆引擎通用化接入时启动。
- 做法：多个 aaa 实例共用一份随包分发的 miniviking 引擎服务、索引与任务队列，按身份命名空间隔离记忆数据；共享只读资源与身份契约下沉为所有外置记忆引擎的通用能力，支持第三方服务化引擎接入；卸载时一并停止并清理。
- 为什么现在不做：实现、迁移与卸载方案尚未排期；当前仍可用内置或进程内外置引擎。

### 可选前置 Router 层（Super-agent 预研）

- 状态：定位与开关形态已拍板，技术方案处于预研与契约细化阶段，未进入实现（[`router-design.md`](router-design.md)）。本预研对应 DeepSeek 提出的 Super-agent 架构方向（Router / Worker 双层、System-1 静默决策 + System-2 主 Agent），当前只做可选接入方案，不改主执行路径。
- 触发：进入 [`product-design.md`](product-design.md) 第二阶段的多任务并行场景，且委派中途干预与状态快照接口定案时。
- 做法：默认关闭；配置开启后在主 Agent 入口前挂载独立静默决策层，按结构化决策原语（`Choice` / `Bool` / `Score` + 置信度）把请求分流到活跃 Worker 或已保存结构召回，低置信或异常时静默回退主 Agent；Router 只决定去向，不授予工具或权限，不进入 Agno 执行路径。
- 为什么现在不做：协议接口、状态快照裁剪、与委派中途干预的耦合及可观测方案都还待细化；当前主线仍是单机终端体验。

### ChatGPT Plan 订阅渠道

- 状态：设计草案待审阅，可行性未验证，未实施（[`chatgpt-plan-design.md`](chatgpt-plan-design.md)）；技术验证停在 C2。
- 触发：owner 准备好具备合格 ChatGPT 订阅的账号后继续 C2–C7 验证，验证通过并审阅设计后再排期。
- 做法：通过 OpenAI Sign in with ChatGPT（SIWC）本地应用流程接入独立模型渠道 `chatgpt-plan`，让用户用自己的订阅计划发起模型请求。
- 为什么现在不做：当前账号没有合格订阅，token exchange 返回 `400 invalid_grant`，无法完成真实登录验证；可行性未证实前不进入实现。

---

## 二、既有构想（临时 / 待决议）

> **说明**：以下条目均形成于产品终局切换为 Super-agent 之前，现统一设为「临时 / 待决议」，待结合 [`product-design.md`](product-design.md) 深入讨论后决定纳入新路线、改写或淘汰。

### 委派 worktree 写隔离

- 状态：临时 / 待决议（高概率纳入 Super-agent Phase 1 的 Worker 隔离基础设施）
- 触发：进入 Super-agent 多任务并行阶段，或批内并行写冲突成为真实事故时重审启动。
- 做法：`git worktree add` 从父 `HEAD` 为每个有写权限的子任务检出独立工作树与分支，子任务在工作树内改动，结果项报告分支与提交状态，由主会话审查合并；非 git 工作区静默跳过，与现有 per-file 队列并存（队列管交错写，worktree 管并发假设冲突）。git 支持从工作树内再建工作树，本项目常驻其他工具的工作树内运行，实施前先实测分支命名与清理无冲突。
- 为什么现在不做：待与 Super-agent 的 Worker 生命周期、Ticket 产物验收机制统一设计后再启动。

### Team 的队长／队员语义与受控递归

- 状态：临时 / 待决议（探索性）
- 触发：Super-agent 的 Router / Worker 编排层级与结构复用边界定案后，作为「Agent 与 Team 如何在委派机制中形成特色」的专题重审。
- 探索点：其他框架用「叶子不能派、编排者能派」的角色模型做受控递归，与 Agno Team 的队长派遣队员、队员不再派遣天然对应。差异在编制方式——Agno Team 的成员在构造时确定，没有运行时新增成员的接口，队长只能派遣已建制的队员；本项目的「创造队员」发生在定义层（`register_delegation` 注册成员定义，构建时实例化），即先建队后派遣的静态编制。待研究：是否让队长持有受深度限制的委派入口、定义层建队与运行时派遣如何配合、与 Workflow 的静态嵌套如何分工。
- 为什么现在不做：星形拓扑原则已定，且需先明确 Router 与 Team 队长的职责边界，避免多层编排叠床架屋。

### 类型检查（pyright / basedpyright）暂不上

- 状态：临时 / 待决议（纯工程质量项）
- 触发：需要全仓静态类型门时再评估。
- 做法：优先 `basedpyright`（pyright 1.1.414 的社区分支）；先只检查 `config`/`model`/`boundary`，basic 模式 + baseline，不阻断老代码。
- 为什么现在不做：`basedpyright src/aaa` 实测 65 个文件、448 errors / 3523 warnings；当前注解与 Agno 动态对象导致噪声远大于收益。

---

## 三、运维与依赖固定备忘

> **说明**：以下为 `AGENTS.md` 引用的工程运维约定，与产品战略切换无关，继续有效。

### 依赖升级时才开的新版本隔离期

- 触发：第一次 bump 任何一个 `pyproject.toml` 里的直接依赖（最可能是 agno）。
- 做法：加 `[tool.uv] exclude-newer = "14 days"`，让发布不满 14 天的版本不进解析；需要抢安全修复的包用 `exclude-newer-package` 单列豁免。针对的是「上游刚被投毒的版本在隔离期内无人复核就被装进来」。
- 为什么现在不做：它与「锁文件以当前实测版本为准」直接冲突——开启后解析会拒绝当前基线里的新包，锁结果偏离已验证环境。
- 升级动作一并约定：改 `pyproject.toml` 的 `==` → `uv lock` → `uv sync --frozen` → 重跑 `tests/e2e.py` 全套；重点确认 agno 的 `MemoryManager(model=, db=)`、`Workspace` 的 `_resolve`/`_is_excluded`/`_component_excluded`、`RunPausedEvent`/`continue_run` 三个面没变。
