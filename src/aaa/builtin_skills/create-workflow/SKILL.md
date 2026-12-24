---
name: create-workflow
description: 创建独立 Workflow 资产（Agno Workflow）：编排私有/已保存 Agent 与 Team、嵌套子 Workflow、零 LLM 的沙箱命令与随包脚本、Parallel 并行、Condition 条件分支、Loop 循环、Router 路由、inputs JSON Schema 与步骤级 human_review；创建、解释或改造 aaa Workflow 时使用。
---
# 创建独立 Workflow

把可复用的多步流程写成独立 Workflow 定义（`{name, description?, inputs?, actors?, scripts?, sandbox_mode?, steps}`），在当前会话试跑验证后再交付；默认临时，有明确复用价值或用户要求时才保存。

## 1. 先判断流程边界

写清要解决的重复问题、每一步的输入输出和失败后怎么处理。步骤顺序固定、需要确定性执行或跨角色分派时用 Workflow；一次性简单任务直接用工具、Agent 或委派。

需要向用户解释执行边界时再读 `references/architecture.md`。安全边界只有一条：模型临场生成的代码不进入 aaa 主进程（禁 `exec` / `eval` / 动态导入）；确定性逻辑写成 `command` 步骤，在子进程中受 OS 沙箱与危险命令守卫约束。

## 2. 为每一步选对类型

- **确定性动作**（测试、lint、类型检查、构建、格式转换、日志抽取、仓库脚本）用 `kind: "command"`：零 LLM、顺序固定、模型不会跳步。需要仓库脚本时优先用私有 `scripts` 的直调模式，避免 shell 拼接。
- **需要判断或修改代码**的步骤用 `agent` / `team`（私有 actor 或 `public:<已保存名>` / 共享角色 ref），需要新子 Agent 或 Team 时先分别读 `create-agent` / `create-team`。私有 `actors` 支持嵌套 `workflow`，子 Workflow 只能引用私有 actor 名。
- **分支**用 `condition`（`status` / `contains` / `equals` 三选一）；**多路分支**用 `router`（`after` + 有序 `routes` 谓词，可选 `else`）；**重复直到条件满足**用 `loop`（必须提供 `max_iterations`，可选 `end_condition` 同谓词集）；**互不依赖的步骤**用 `parallel`。
- 需要结构化输入时声明 `inputs`（JSON Schema 子集：`type: "object"`、`properties`、`required`、`additionalProperties`、`default`/`enum`/`minimum`/`maxLength`/`pattern`/`items` 等），运行用 `run_workflow` 或 `/workflow run` 传 JSON 对象；不声明时输入是文本。
- 只有交互式前台 `/workflow run` 支持步骤级 `human_review`；后台/委派运行含 `human_review`（含嵌套）会在启动前拒绝。

## 3. 编写并核对定义

读 `references/schema.md` 核对包结构、字段互斥、随包脚本限制和输出合并规则；需要完整样例时读 `references/examples.md`。

- 顶层是单个 Workflow 定义，名称匹配 `[a-z0-9][a-z0-9_-]*`；私有依赖放 `actors`，`public:<名>` 只引用已保存 Agent/Team（角色可作 agent 回退），嵌套 Workflow 引用私有 actor 名。
- 每个 Workflow 的步骤 `name` 在整个步骤树（含嵌套分支/路由分支名）唯一；未引用的 actor 与循环引用拒绝；`sandbox_mode` 相对主会话只能单向收窄。
- `command` 在 `command` 与 `script` 二选一；`condition.after` / `router.after` 必须指向到此处已执行的前序步骤；`condition` 与 `router.when` / `loop.end_condition` 在 `status` / `contains` / `equals` 中恰好选一个谓词。
- `loop` 必须提供正整数 `max_iterations`；`parallel` 不支持暂停字段；细读 `references/checklist.md`。

## 4. 注册、试跑与交付

走完以下步骤才算完成：

1. 调用 `list_workflows` 查看已保存与本会话临时 Workflow；需要可用模型（优先 `fast` / `default` / `deep` 表名）与工具清单时调用 `list_delegations`。
2. 调用 `register_workflow(definition={...})` 注册临时定义；此时只在当前会话内存可见，重名直接拒绝。
3. 调用 `run_workflow(name=..., inputs=...)`（有 `inputs` schema 时传对象，否则传文本）启动后台运行，用 `wait_agent` 领取结果；或让用户用 `/workflow run <名> [输入]` 前台交互运行（仅此路径可暂停步骤级 `human_review`）。核对返回中的 `steps`（每步 `success` / `content` / `error` 与嵌套步骤）、`refusals` 与 `content`，并按 `references/checklist.md` 逐项复核。不满足预期就修订后重新试跑，通过后再交付。
4. 一次性任务保持临时。用户明确要求保存，或能说清下次何时复用时，调用 `save_workflow(definition=原定义)`——必须原样传入注册时的同一份对象。宿主会弹出强制人工确认并展示步骤、actors 与随包脚本正文；只有用户批准后才算保存到 `~/.aaa/data/workflows/<name>.json` 与只读脚本目录。已保存同名资产拒绝覆盖。
