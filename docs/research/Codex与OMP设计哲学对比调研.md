# Codex 与 OMP 计划模式设计对照

日期：2026-12-01
对象与版本：

- Codex：`github.com/openai/codex`，提交 `092fc09d9a5cfa67a512b4af673cc0ba7dc4402a`（2026-12-01）。
- OMP：`github.com/can1357/oh-my-pi`，提交 `aa144e7187bab4a84050dd257e2864914e011d56`（2026-12-01），`packages/coding-agent` 版本 19.4.0。
- 方法：源码直读。本机 OMP 19.3.0 仅用于复现行为，不作为取证依据。

结论：**两者对计划模式的控制权分配不同，不存在价值高低。** Codex 把计划模式做成可对话的协作模式，普通文本、提问、计划块与“继续规划”都在同一模式内；OMP 把计划模式做成工作流门，回合必须以 `ask` 或 `propose` 结束，讨论入口以反馈为条件。两者都不把用户一句“停止”当作退出计划模式的信号；差别在模式内能否用普通文本收尾、是否有显式的“继续规划”路径、讨论入口是否可见。

置信度：高。以下判断均有源码路径；未找到的部分明确标注。

## 一、控制面

**Codex** 把执行控制拆成两个用户可选参数：

- `AskForApproval`：`UnlessTrusted`、`OnRequest`（默认）、`Granular`、`Never`（`codex-rs/protocol/src/protocol.rs:1181`）。
- `SandboxMode`：`read-only`、`workspace-write`、`danger-full-access`（`codex-rs/protocol/src/config_types.rs:116`）。

计划模式是另一个维度：协作模式 `ModeKind::Plan`（`codex-rs/protocol/src/config_types.rs:686`）。审批策略决定“何时暂停”，协作模式决定“当前在计划还是执行”。

**OMP** 同样有运行模式与审批门，但计划模式本身参与回合结算：模式决定一个回合能否以普通文本结束。控制面因此不止“何时暂停”，还包括“回合如何收尾”。

## 二、回合结算

### Codex

计划模式允许普通文本，计划用 `<proposed_plan>` 块标记：

- 计划模式模板要求模型在计划模式内持续规划，允许用 `request_user_input` 提问（`codex-rs/collaboration-mode-templates/templates/plan.md:64-75`）。
- 计划以 `<proposed_plan>` 块呈现，客户端单独渲染（同文件 `:96-108`）。
- 计划提出后，TUI 提供三选一（`codex-rs/tui/src/chatwidget/plan_implementation.rs`）：

```text
Implement this plan?
› 1. Yes, implement this plan          Switch to Default and start coding
  2. Yes, clear context and implement  Fresh thread with this plan
  3. No, stay in Plan mode             Continue planning with the model
```

第 3 项的 `actions` 为空，只关闭弹窗，计划会话继续。模板也写明用户可以选择留在计划模式继续修改计划（`plan.md:124,128`）。

- 源码中未发现 OMP 式“回合必须调用指定工具、禁止普通文本”的结算守卫。

### OMP

计划模式在回合结束时执行结算检查：

- 守卫原文（`packages/coding-agent/src/prompts/system/plan-mode-tool-decision-reminder.md`）：

```text
Plan mode turn ended without a required tool call.
You MUST choose exactly one next action now:
1. Call `ask` to gather required clarification, OR
2. Submit the plan ... to finish planning and request approval
You NEVER output plain text in this turn.
```

- 强制逻辑在 `session/agent-session.ts:14090-14158`：`#isPlanDecisionTool` 只认 `ask` 与 `propose`；普通文本会触发提醒；`PLAN_MODE_REMINDER_MAX = 3`（同文件 `:679`）。
- 计划模式提示词规定 `ask` 只用于澄清，计划批准只能经 `propose`：

> NEVER ask user to exit plan mode or request approval in prose/with `ask`; approval ONLY through `propose`.

（`prompts/system/plan-mode-active.md`）

因此 OMP 的合法回合收尾只有两类：提问，或提交计划。普通文本不是合法收尾。

## 三、讨论入口与退出路径

**Codex**：计划提出后，三选一里的“No, stay in Plan mode”就是继续讨论的显式入口；用户在计划模式内继续提问或要求修改，模型可以只回答并继续规划，不必重新提交计划。退出计划模式需要显式切换协作模式。

**OMP**：计划审批的选项行按条件构造（`ui/overlays/panels/plan-review-model.ts:651-656`）：

```ts
entries(): PlanOption[] {
  const entries: PlanOption[] = [];
  if (this.hasFeedback && this.refine) entries.push({ kind: "refine", ...this.refine });
  for (const choice of this.choices) entries.push({ kind: "approve", choice });
  if (this.callbacks.onSave) entries.push({ kind: "save" });
  return entries;
}
```

- `Refine plan` 只在 `hasFeedback` 为真时成为一行；没有反馈时只剩执行、压缩、保留与 Save。
- 审批校验同样要求反馈非空（`modes/interactive-mode.ts:4747`）。
- 退出计划模式由用户切换模式完成（`app.plan.toggle`，默认 `Alt+Shift+P`）；切换时若有计划草稿，会提示“Exit plan mode? This exits plan mode without approving a plan.”（`modes/interactive-mode.ts:5184`）。
- 计划模式提示词禁止模型用 `ask` 或文字请求退出与批准，退出动作只在用户侧。

## 四、用户消息的语义

OMP 的 `ask` 在计划模式下：

- 超时被禁用：`timeout = planModeEnabled ? undefined : askTimeoutMs(...)`（`tools/ask.ts:614-616`）。
- 用户消息打断表单时返回 `ToolAbortError("Ask interrupted by message")`，关闭表单但不取消回合（`tools/ask.ts:620-632`）。

Codex 没有对应的“回合必须由工具收尾”的规则；计划模式内的普通文本、`request_user_input` 与计划块都可以构成一次正常回合。

## 五、取舍对照

| 维度 | Codex | OMP |
|---|---|---|
| 计划模式内的对话 | 普通文本可收尾；`request_user_input` 可选 | 普通文本触发提醒；收尾必须是 `ask` 或 `propose` |
| 计划标记 | `<proposed_plan>` 块 | `propose` 工具/命令 |
| 计划提出后 | 三选一，含“留在计划模式继续规划” | 审批选项 + Save；`Refine` 需先有反馈 |
| 退出计划模式 | 显式切换协作模式 | 显式切换模式（`Alt+Shift+P`） |
| 设计目标 | 让计划模式内的讨论可持续 | 保证计划模式产出可审批的计划 |
| 代价 | 即时执行意图会被模式覆盖，需切模式 | 讨论入口条件化；回合收尾受限；退出依赖用户操作 |

两种取舍都自洽：前者优先“计划模式内可继续对话”，后者优先“计划模式有明确产出动作”。差异不在价值，而在目标与代价的分配。

## 六、机制根源

- Codex 的 Plan 是**协作模式**：模式边界明确，但边界内保留对话式规划、提问与修改。
- OMP 的 Plan 是**工作流门**：模式边界与回合结算绑定，讨论被放在审批前的反馈环节。
- 两者都让计划模式高于即时的执行意图；Codex 在模板中直接写明这一点（`plan.md:7-9`），OMP 通过结算守卫实现这一点。

## 七、对 aaa 的启示

以下为设计选项，不是价值判断：

- 若目标是“计划模式内持续讨论”，采用对话式计划模式：允许普通文本收尾，计划只是标记；计划后提供“留在当前模式继续改”的一等选项。
- 若目标是“计划模式必须产出可审批计划”，保留结算守卫，但应同时满足：讨论入口可见、退出动作显式、用户消息打断可中止当前回合。
- 无论哪种，模式退出与“停止”应作为运行时信号，而不是只交给模型理解。
- 不要把讨论入口放在隐藏的前置条件后；需要反馈的动作应单独标注。

## 八、证据路径

**OMP（`can1357/oh-my-pi` @ `aa144e7`）**

- `packages/coding-agent/src/prompts/system/plan-mode-tool-decision-reminder.md`：结算守卫原文。
- `packages/coding-agent/src/prompts/system/plan-mode-active.md`：`ask` 仅用于澄清、批准只经 `propose`。
- `packages/coding-agent/src/session/agent-session.ts:679,14090-14158`：`PLAN_MODE_REMINDER_MAX`、`ask`/`propose` 决策判定与提醒注入。
- `packages/coding-agent/src/tools/ask.ts:614-632`：计划模式禁用超时、消息打断不取消回合。
- `packages/coding-agent/src/ui/overlays/panels/plan-review-model.ts:651-656`：`Refine` 仅在 `hasFeedback` 时成为选项行。
- `packages/coding-agent/src/modes/interactive-mode.ts:4747,5184,5743-5760`：`Refine` 需反馈、退出计划模式提示、审批选项构造。
- `packages/coding-agent/src/config/keybindings/app-keybindings.ts:346`：`app.plan.toggle` 默认键位。

**Codex（`openai/codex` @ `092fc09`）**

- `codex-rs/collaboration-mode-templates/templates/plan.md:7-9,64-75,96-128`：计划模式不受即时祈使影响、`request_user_input`、`<proposed_plan>`、继续修改计划。
- `codex-rs/tui/src/chatwidget/plan_implementation.rs`：三选一，含“No, stay in Plan mode — Continue planning with the model”。
- `codex-rs/protocol/src/protocol.rs:1181`：`AskForApproval` 枚举与默认值。
- `codex-rs/protocol/src/config_types.rs:116,686`：`SandboxMode` 与 `ModeKind`。
- `codex-rs/core/src/tools/handlers/plan.rs:87`：`update_plan` 在 Plan mode 中禁用，计划模式与 TODO 工具分离。

## 九、边界

- 本文只对照计划模式的控制权、回合结算、讨论入口与退出路径，不是功能清单。
- “未发现 OMP 式结算守卫”指在指定 Codex 提交的源码中未找到；不等于所有版本都没有。
- OMP 本机运行版本为 19.3.0，源码核对版本为 19.4.0；两者在本文涉及的行为上一致，版本差异仍需注意。
- 两个产品都在演进，结论只对上述提交有效。
