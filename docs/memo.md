# 备忘录

产品战略总纲与分阶段路线见 [`product-design.md`](product-design.md)；已移出主线或已被取代的历史设计归档于 [`archive/`](archive/README.md)。

以下只记录**暂未进入编码实施、但需要保持可见**的后续排期项、事件触发项与固定运维约定。每条写清「状态 / 触发条件 / 做法 / 为什么现在不做」，决议并落地或淘汰后即删，不留变更痕迹。

---

## 一、后续排期规划项

### `aaa acp` 外部程序集成入口（采用官方 ACP SDK）

- 状态：目标设计已拍板，放入后续排期，尚未实施（[`acp-design.md`](acp-design.md)）。
- 触发：终端默认面流畅度与低门槛体验打磨完成后，或需要接入外部编排宿主与编辑器时启动排期。
- 做法：引入官方 `agent-client-protocol` Python SDK（不自造 JSON-RPC 轮子），新增 `aaa acp` 子命令（仅做 ACP Server），复用现有 `cli/run.py` 事件与审批循环及 `CancelScope` 中止链路；首版覆盖核心 6 方法 + `session/load`/`session/list`、宿主 `mcpServers` 合并与 `--trust-repo`，放开实例级独占锁改为会话级互斥锁以支持多窗口并发；只使用 `aaa` 自有工具与 OS 硬沙箱，不委托宿主 `fs`/`terminal`。
- 为什么现在不做：引入官方 SDK 涉及新增直接依赖、更新 `uv.lock` 与完整真实渠道 e2e 回归，已明确列为后续实现项；当前优先打磨终端默认面流畅度与低门槛体验。

### `miniviking` 轻量 MCP 记忆服务出口

- 状态：方向已确认，放入后续排期，尚未起草接口规格。
- 触发：推进外部程序集成面或需要多宿主/多执行器共享同一本地记忆库时启动。
- 做法：在物理隔离的 `src/miniviking/` 包内提供极薄的 `miniviking mcp` stdio 入口（复用现有本地共享服务 IPC 与 `fastmcp` 依赖），定位为轻量化本地纯文本记忆服务，不反向耦合 `aaa` 核心。
- 为什么现在不做：当前优先打磨终端默认面流畅度与低门槛体验。

### 后台委派透明写隔离

- 状态：已纳入后续阶段，待与委派中途干预联合细化设计。
- 触发：启动委派中途干预（[`delegation-design.md`](delegation-design.md) 待完成缺口 #1）时一并设计并实施，或批内并行写冲突成为高频事故时提前启动。
- 做法：遵循「低上手门槛、不要求用户管理或理解 Git / 分支 / 工作树概念」的产品原则，仅在需要防并发写冲突时把隔离机制（如底层副本或工作树隔离）完全隐藏为内部实现与自动收口，非 Git 目录照常顺畅运行，不向用户暴露手工分支审阅或合并负担。
- 为什么现在不做：需与委派中途干预的生命周期控制和自动收口语义一并定案，避免增加用户心智负担或重复返工。

---

## 二、事件触发与暂缓项

### ChatGPT Plan 订阅渠道

- 状态：设计草案待审阅，可行性未验证，未实施（[`chatgpt-plan-design.md`](chatgpt-plan-design.md)）；技术验证停在 C2。
- 触发：owner 准备好具备合格 ChatGPT 订阅的账号后继续 C2–C7 验证，验证通过并审阅设计后再排期。
- 做法：通过 OpenAI Sign in with ChatGPT（SIWC）本地应用流程接入独立模型渠道 `chatgpt-plan`，让用户用自己的订阅计划发起模型请求。
- 为什么现在不做：当前账号没有合格订阅，token exchange 返回 `400 invalid_grant`，无法完成真实登录验证；可行性未证实前不进入实现。

### Team 的队长／队员语义与受控递归

- 状态：探索性备忘，待评估。
- 触发：后续阶段委派中途干预与结构复用实践积累充分后，按真实协作痛点决定是否立项。
- 探索点：Agno Team 的成员在构造时确定，没有运行时新增成员的接口，队长只能派遣已建制队员；本项目的「创造队员」发生在定义层（`register_delegation` 注册成员定义，构建时实例化）。待评估：是否让队长持有受深度限制的委派入口、定义层建队与运行时派遣如何配合、以及与独立 Workflow 静态嵌套的分工。
- 为什么现在不做：星形拓扑原则已定，且当前无明确业务痛点需要增加多层编排复杂度。

### 类型检查（pyright / basedpyright）暂不上

- 状态：纯工程质量暂缓项。
- 触发：需要全仓静态类型门时再评估。
- 做法：优先 `basedpyright`（pyright 1.1.414 的社区分支）；先只检查 `config`/`model`/`boundary`，basic 模式 + baseline，不阻断老代码。
- 为什么现在不做：`basedpyright src/aaa` 实测 65 个文件、448 errors / 3523 warnings；当前注解与 Agno 动态对象导致噪声远大于收益。

---

## 三、运维与依赖固定备忘

> **说明**：以下为 `AGENTS.md` 引用的工程运维约定，长期有效。

### 依赖升级时才开的新版本隔离期

- 触发：第一次 bump 任何一个 `pyproject.toml` 里的直接依赖（最可能是 agno）。
- 做法：加 `[tool.uv] exclude-newer = "14 days"`，让发布不满 14 天的版本不进解析；需要抢安全修复的包用 `exclude-newer-package` 单列豁免。针对的是「上游刚被投毒的版本在隔离期内无人复核就被装进来」。
- 为什么现在不做：它与「锁文件以当前实测版本为准」直接冲突——开启后解析会拒绝当前基线里的新包，锁结果偏离已验证环境。
- 升级动作一并约定：改 `pyproject.toml` 的 `==` → `uv lock` → `uv sync --frozen` → 重跑 `tests/e2e.py` 全套；重点确认 agno 的 `MemoryManager(model=, db=)`、`Workspace` 的 `_resolve`/`_is_excluded`/`_component_excluded`、`RunPausedEvent`/`continue_run` 三个面没变。
