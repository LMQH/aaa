# 独立 Workflow 声明式 Schema

编写或修改 Workflow 定义前阅读，按本页核对顶层结构、字段互斥与执行规则。

## 顶层定义

```json
{
  "name": "test_fix_verify",
  "description": "可选：一句话说明用途与触发场景",
  "inputs": {
    "type": "object",
    "required": ["target"],
    "additionalProperties": false,
    "properties": {
      "target": {"type": "string", "minLength": 1},
      "mode": {"type": "string", "enum": ["fast", "full"], "default": "fast"}
    }
  },
  "actors": {
    "fixer": { "kind": "agent", "description": "修复者", "model": "default", "tools": ["read_file", "edit_file"], "instructions": "..." },
    "ops": { "kind": "team", "mode": "coordinate", "members": ["fixer"], "model": "fast", "instructions": "..." },
    "sub": { "kind": "workflow", "scripts": { "inner.py": "print('INNER')" }, "steps": [ ... ] }
  },
  "scripts": {
    "filter.py": "import sys\n..."
  },
  "sandbox_mode": "workspace-write",
  "steps": [ ... ]
}
```

- 名称正则 `[a-z0-9][a-z0-9_-]*`；字段只允许上面列出的（未知字段、缺失字段、未引用的 actor 与循环引用均拒绝）。`actors` 可省略，视为空对象。
- `sandbox_mode`（可选）：相对主会话权限只允许**单向收窄**（放宽会被注册期拒绝），向下传播给全部 `command`、`agent`、`team` 与子 `workflow`。
- **输入 schema（`inputs`，可选）**：JSON Schema 子集编译为 Agno `Workflow.input_schema`。支持顶层 `type: "object"`、`properties`、`required`、`additionalProperties`（`false` 禁止额外字段）、`title`/`description`/`default`、类型 `string`/`integer`/`number`/`boolean`/`array`/`object`/`null` 及 `[类型, "null"]`、`enum`/`const`、数值 `minimum`/`maximum`/`exclusiveMinimum`/`exclusiveMaximum`、字符串 `minLength`/`maxLength`/`pattern`、数组 `items`/`minItems`/`maxItems`。不接受的关键字或类型直接拒绝。无 `inputs` 时运行输入为文本。
- **私有 actors（`actors`，可选）**：
  - `agent`：`{kind, instructions, description?, model?, tools?, sandbox_mode?}`；
  - `team`：`{kind, instructions, mode, members, description?, model?, tools?, sandbox_mode?}`，`mode` 取 `coordinate` / `route` / `broadcast` / `tasks`，成员只引用 agent（私有 agent、`public:<已保存 agent>` 或共享角色）；
  - `workflow`：`{kind, steps, description?, sandbox_mode?, scripts?}`，嵌套 Workflow 只能被 `workflow` 步骤引用其私有 actor 名。
  - `ref` 解析顺序：私有 actor 名；`public:<名>` 引用已保存 Agent/Team（角色可作为 agent 回退）。Workflow 私有 actors 随资产保存，不进入 `list_delegations`。
- **随包脚本 `scripts`（可选，入口与嵌套 workflow actor 可各自声明）**：`{ "<文件名>": "<UTF-8 正文>" }`。
  - 文件名仅允许 `[A-Za-z0-9][A-Za-z0-9._-]*`（禁止 `/`、`\`、`..`、隐藏名及大小写冲突）；
  - 单脚本 ≤ 64 KiB、单 Workflow 最多 16 个且合计 ≤ 256 KiB，正文非空且不含 NUL 字节；
  - 临时运行物化在 `~/.aaa/data/workflows/.staging/<token>/<workflow_name>/`（只读，不在工作区与 `/tmp`），结束清理；保存后落盘为 `~/.aaa/data/workflows/<saved_name>.scripts/<workflow_name>/<file>`（`0444`）并在运行前做 SHA-256 防篡改校验。

## 步骤类型（`steps` 数组元素）

所有步骤的 `name` 在同一个 Workflow 的整个步骤树（含分支、循环体、路由分支名与合成的 `<router>__else`）内唯一。所有步骤可选 `human_review`。

### 1. AI / 子 Workflow 步骤（`agent` / `team` / `workflow`）

```json
{ "kind": "agent", "name": "fix_bug", "ref": "fixer" }
{ "kind": "team", "name": "review", "ref": "ops" }
{ "kind": "workflow", "name": "nested", "ref": "sub" }
```

- `agent` / `team` 的 `ref` 可为私有 actor、`public:<名>` 或角色（仅 agent）。
- `workflow` 的 `ref` 只能指向私有 `actors` 中的 `workflow` 类型 actor。

### 2. 确定性命令 / 随包脚本步骤（`command`）

**写法 A：命令行模式**

```json
{
  "kind": "command", "name": "run_tests", "command": "pytest -q",
  "stdin": "none", "timeout": 60, "fail_fast": false, "sandbox_mode": "read-only"
}
```

**写法 B：随包脚本直调模式**

```json
{
  "kind": "command", "name": "parse_output", "script": "extract.py",
  "args": ["--strict"], "interpreter": "python", "stdin": "previous",
  "timeout": 30, "fail_fast": false
}
```

- `command` 与 `script` 必须恰好存在其一；`script` 必须在当前 Workflow `scripts` 中声明。
- `args`（字符串列表）与 `interpreter`（`python` | `sh` | `bash`）仅可与 `script` 搭配；省略解释器时 `.py` 用当前 `sys.executable`、`.sh` 用 `/bin/sh`，其余后缀必须显式指定。
- `stdin`：`none`（默认，空输入防阻塞）| `previous`（上一步输出文本）| `input`（Workflow 初始输入，结构化输入时为 JSON 文本）。
- `timeout`：正数秒，实际生效上限 `min(timeout, tools.shell_timeout)`。
- `fail_fast`：非零退出码默认返回 `StepOutput(success=False)` 供下游 `Condition` 捕获；`true` 时立即中止后续步骤。
- `sandbox_mode`：可选单向收窄。
- 环境注入 `AAA_WORKFLOW_NAME`、`AAA_STEP_NAME`，有随包脚本时注入 `AAA_SCRIPTS_DIR`。
- 输出合并规则：退出码 0 优先取 `stdout`（空则 `stderr`）；非 0 合并 `stdout` 与 `stderr` 非空内容，并受 `tools.shell_output_bytes` / `tools.shell_tail` 截断。`max_retries=0`，失败不会重试。

### 3. 条件分支（`condition`）

```json
{
  "kind": "condition", "name": "on_failure", "after": "run_tests",
  "status": "failed",
  "then": [ ... ],
  "else": [ ... ]
}
```

- `after` 必须指向当前路径上已出现的前序步骤；`then` 非空、`else` 可选非空。
- 谓词在以下三项中恰好选一项：
  - `status`：`"succeeded"` | `"failed"`（依据前序 `StepOutput.success`）；
  - `contains`：非空字符串（前序输出文本包含字面子串）；
  - `equals`：字符串（精确相等，自动容忍首尾空白）。
- 前序被跳过而无所输出时条件为 `False`（有 `else` 则走 `else`）。

### 4. 并行（`parallel`）

```json
{ "kind": "parallel", "name": "checks", "steps": [ ... ] }
```

- 用于彼此独立的步骤；分支内步骤共享父输入，各自顺序执行。不支持暂停字段。

### 5. 循环（`loop`）

```json
{
  "kind": "loop", "name": "retry_until_ok",
  "max_iterations": 3,
  "end_condition": { "contains": "OK" },
  "steps": [ { "kind": "command", "name": "probe", "command": "..." } ]
}
```

- `max_iterations` 必须为正整数且必填（没有默认值）。
- `steps` 非空；可选 `end_condition` 使用 `equals` / `status` / `contains` 之一，在每次迭代结束后对最后一次迭代的步骤输出求值为零依赖 callable，真则提前结束。省略时最多运行 `max_iterations` 次。
- 循环内步骤在同一个 Workflow 步骤名空间内唯一。

### 6. 路由（`router`）

```json
{
  "kind": "router", "name": "dispatch", "after": "classify",
  "routes": [
    { "name": "bug_branch", "when": { "contains": "BUG" }, "steps": [ ... ] },
    { "name": "doc_branch", "when": { "equals": "DOC" }, "steps": [ ... ] }
  ],
  "else": [ ... ]
}
```

- `after` 必须指向已出现的前序步骤；`routes` 非空，每项必须含 `name`（唯一标识分支）、`when`（同谓词集三选一）与 `steps`。
- 按顺序匹配第一条命中的路由；全部不命中时执行 `else`（若有，合成 Agno `Steps` 名 `<router>__else`），否则路由无分支执行并成功返回。
- selector 编译为零依赖 callable，不使用 CEL 或 callable 字符串。

### 7. 步骤级 HITL（`human_review`，可选）

`human_review` 为对象，字段对应 Agno `HumanReview`：`requires_confirmation`、`confirmation_message`、`requires_user_input`、`user_input_message`、`user_input_schema`、`allow_multiple_selections`、`requires_output_review`、`output_review_message`、`requires_iteration_review`、`iteration_review_message`、`on_reject`（`skip`/`cancel`/`else`/`retry`）、`on_error`（`fail`/`skip`/`pause`）、`on_timeout`（`cancel`/`skip`/`approve`）、`max_retries`、`timeout`。

- 组件支持范围：agent/team/command/workflow/router 支持确认（router 还支持用户输入与路由选择，agent/team/command 支持用户输入与输出审阅）；`condition` 只支持确认；`loop` 支持确认与迭代审阅；`parallel` 不支持任何暂停字段。
- 仅交互式前台 `/workflow run` 支持暂停并继续（Agno 原生 `continue_run`）；后台 `run_workflow`、`delegate_task workflow:` 与委派运行发现任何 `human_review`（含嵌套）会在启动前拒绝。
