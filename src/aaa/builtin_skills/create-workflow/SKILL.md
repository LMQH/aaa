---
name: create-workflow
description: 创建工作流（Agno Workflow）：编排 Agent、Team、子 Workflow、零 LLM 的沙箱命令与随包脚本、Parallel 并行与 Condition 条件分支；创建、解释或改造 aaa Workflow 时使用。
---
# 创建工作流

把可复用的多步流程写成 Agno Workflow 定义，在当前会话试跑验证后再交付；默认临时，有明确复用价值或用户要求时才保存。

## 1. 先判断流程边界

写清要解决的重复问题、每一步的输入输出和失败后怎么处理。步骤顺序固定、需要确定性执行或跨角色分派时用 Workflow；一次性简单任务直接用工具或 Agent。

需要向用户解释执行边界时再读 `references/architecture.md`。安全边界只有一条：模型临场生成的代码不进入 aaa 主进程（禁 `exec` / `eval` / 动态导入）；确定性逻辑写成 `command` 步骤，在子进程中受 OS 沙箱与危险命令守卫约束。

## 2. 为每一步选对类型

- **确定性动作**（测试、lint、类型检查、构建、格式转换、日志抽取、仓库脚本）用 `kind: "command"`：零 LLM、顺序固定、模型不会跳步。需要仓库脚本时优先用私有 `scripts` 的直调模式，避免 shell 拼接。
- **需要判断或修改代码**的步骤用 `agent` / `team`；需要新子 Agent 或 Team 时，先分别读 `create-agent` / `create-team`。
- **分支**用 `condition`：按前序成功/失败、包含字面文本或精确相等分流；**互不依赖的步骤**用 `parallel`。
- 常见闭环：确定性检查 → `condition(status="failed")` → 修复 Agent → 确定性复验。检查一遍通过时零 LLM 收工。

## 3. 编写并核对定义

读 `references/schema.md` 核对包结构、字段互斥、随包脚本限制和输出合并规则；需要完整样例时读 `references/examples.md`。

- 顶层结构 `{"entry": "<入口名>", "definitions": {"<名>": <定义>, ...}}`；名称匹配 `[a-z0-9][a-z0-9_-]*`，引用已保存资产写 `"public:<名>"`，同包依赖直接写 `"<名>"`；入口必须覆盖全部定义，不能有孤立定义或循环引用。
- `steps` 支持 `agent` / `team` / `workflow`（均需 `ref`）、`command`、`condition`、`parallel`；所有步骤的 `name` 在整个 Workflow 内唯一。
- `command` 只在 `command` 与 `script` 中选一种写法；`condition.after` 必须指向到此处已执行的前序步骤，且在 `status` / `contains` / `equals` 中恰好选一个谓词。
- `workflow` 可设 `sandbox_mode`（相对主会话只能单向收窄，向下传播）与私有 `scripts`；需要写工作区的步骤不能被外层 `read-only` 锁死。

## 4. 注册、试跑与交付

走完以下步骤才算完成：

1. 调用 `list_delegations` 查看已保存入口（`public:<名>`）、可用模型（优先 `fast` / `default` / `deep` 表名）和可用工具清单。
2. 调用 `register_delegation(definition={"entry": ..., "definitions": {...}})` 注册临时定义；此时只在当前会话内存可见。
3. 调用 `delegate_task(tasks=[{"ref": "<入口名>", "input": "..."}])`，用 `wait_agent` 取回结果；核对返回中的 `steps`（每步 `success` / `content` / `error`）与 `refusals`，并按 `references/checklist.md` 逐项复核。不满足预期就修订后重新试跑，通过后再交付。
4. 一次性任务保持临时。用户明确要求保存，或能说清下次何时复用时，调用 `save_delegation(definition=原定义)`——必须原样传入注册时的同一份对象。宿主会弹出强制人工确认并展示命令步骤与随包脚本正文；只有用户批准后才算保存到 `~/.aaa/data/delegations/<entry>.json` 与只读脚本目录。
