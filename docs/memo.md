# 备忘录

**产品定位（已确认）：AAA 是 Personal Agent（个人智能体），由个人拥有和掌控。** 目标是让 Agent 实例独立常驻，CLI 和 IM 都是控制入口。用户离开终端后，已获授权的任务仍可继续，用户可从其他获授权的入口接续。详见[常驻运行与多入口控制总设计](agent-runtime-design.md)（待实施）。

以下记录暂不执行、但需要保持可见的计划与待决议项。产品战略总纲见 [`product-design.md`](product-design.md)，可选 Router 层的独立技术设计与进度见 [`router-design.md`](router-design.md)。

每条写清「状态 / 触发条件 / 做法 / 为什么现在不做」，决议并落地或淘汰后即删，不留变更痕迹。

---

## 一、既有构想（临时 / 待决议）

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

## 二、运维与依赖固定备忘

> **说明**：以下为 `AGENTS.md` 引用的工程运维约定，与产品战略切换无关，继续有效。

### 依赖升级时才开的新版本隔离期

- 触发：第一次 bump 任何一个 `pyproject.toml` 里的直接依赖（最可能是 agno）。
- 做法：加 `[tool.uv] exclude-newer = "14 days"`，让发布不满 14 天的版本不进解析；需要抢安全修复的包用 `exclude-newer-package` 单列豁免。针对的是「上游刚被投毒的版本在隔离期内无人复核就被装进来」。
- 为什么现在不做：它与「锁文件以当前实测版本为准」直接冲突——开启后解析会拒绝当前基线里的新包，锁结果偏离已验证环境。
- 升级动作一并约定：改 `pyproject.toml` 的 `==` → `uv lock` → `uv sync --frozen` → 重跑 `tests/e2e.py` 全套；重点确认 agno 的 `MemoryManager(model=, db=)`、`Workspace` 的 `_resolve`/`_is_excluded`/`_component_excluded`、`RunPausedEvent`/`continue_run` 三个面没变。
