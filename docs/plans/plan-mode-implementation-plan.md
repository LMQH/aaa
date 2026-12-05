# Plan 模式实施计划

状态：执行中。实现并验收后删除本文件；不归档、不备份、不留历史版本。

规格：`docs/plan-mode-design.md`。本文件只排执行顺序与验收，不重复规格内容。

## 已定

- Plan 模式与权限模式分离：进入/退出不改变权限档、不增删工具；只换 Plan 提示词。
- 计划文件：`docs/plans/<slug>-plan.md`；项目内、跟踪；实现验收即删。
- 计划文件内容：只存正文，不加 frontmatter。
- 非变更命令：支持 `git status` 这类不产生变更的命令；落点待定。

## 待定

1. 非变更命令的落点：独立非变更命令工具 / 依赖当前权限档的 shell。
2. Plan 模式是否额外过滤工具：默认不过滤；是否对 MCP/记忆/委派做 Plan 专属限制。
3. D3 审查与执行：默认动作；执行消息（路径 + 正文 / 只带路径 / 只带正文）。
4. D4 模式与集成：非交互/JSON；`/new`；`-c`/`-r`；`/fork`；快捷键；会话元数据。
5. MCP/记忆的声明字段（若决定做 Plan 专属过滤）。

## 执行顺序

### P0 收口

- 确认上述待定项。
- 更新 `docs/plan-mode-design.md` 的待决策项。
- 验收：无待定项影响 P1。

### P1 模式与提示词

- `cli/state.py`：`PlanState`、`enter_plan_mode`、`exit_plan_mode`；只改 Plan 状态与提示词，不改权限。
- `cli/commands/dispatch.py`：`/plan`、`/plan status`、`/plan off`、`/plan done`。
- `runtime/prompts/plan-mode.md`；`runtime/prompt.py`、`runtime/agent.py` 增加 `plan_file` 参数。
- 普通文本收尾；打断结束回合；无结算守卫。
- 验收：进入/退出前后 `state.mode` 与工具清单不变；普通文本可结束；无 `ask` 循环。

### P2 计划块与文件

- `cli/plan.py`：`<proposed_plan>` 解析、标题/slug、路径、原子写入、失败语义。
- 回合结束解析；`plan_proposed` 事件；审查面板；继续规划。
- `/plan done` 删除计划文件；不归档、不备份、不留历史版本。
- 验收：完整计划写 `docs/plans/<slug>-plan.md`；继续讨论不重写；未完成/打断不写；写入失败可见；验收后删除。

### P3 执行动作

- 执行当前会话：退出 Plan 模式、发送“路径 + 正文”；权限模式不变。
- 新会话执行：新会话、只带计划、执行；权限模式不变。
- 验收：两种执行路径可用；当前会话保留上下文；新会话不继承讨论历史。

### P4 非变更引导

- Plan 提示词的非变更引导落地；不新增权限层。
- 按待定项决定是否提供独立非变更命令能力。
- 验收：提示词存在且生效；权限模式未被 Plan 模式改动；非变更命令按决定可用或明确不可用。

### P5 会话、非交互与文档

- 会话元数据（若定）、`/session`、分叉/恢复行为。
- 非交互/JSON 契约（若支持）。
- `docs/architecture.md`、`docs/commands.md`、各模块 `DESIGN.md`。
- 验收：文档与行为一致；回归全绿。

## 验证

- `./tests/run.sh`
- `uvx --offline ruff check src tests`
- 定向用例：解析、文件、模式、审查、执行、打断、非变更命令、权限不变性。
- PTY：`/plan` 进入、普通文本、计划块、审查、继续、执行、退出、打断。
- 真实渠道：最小计划流程一次。

## 删除条件

- 实现并通过验收后，删除本文件；`docs/plans/` 回到空目录。
- 不移动到 `docs/research/`，不建 `archive/`，不保留历史版本。
