# 声明式 Workflow Schema

编写或修改 Workflow 定义前阅读，按本页核对包结构、字段互斥与执行规则。

顶层包结构固定为 `{"entry": "<入口名>", "definitions": { "<名>": <定义>, ... }}`：

- 名称正则：`[a-z0-9][a-z0-9_-]*`；
- 引用已保存资产写 `"public:<名>"`，同包私有依赖直接写 `"<名>"`；
- 包内不得存在入口未引用的孤立定义，不得形成循环引用。

## Workflow 定义对象

```json
{
  "kind": "workflow",
  "description": "可选：一句话说明用途与触发场景",
  "sandbox_mode": "workspace-write",
  "scripts": {
    "extract.py": "import sys\n..."
  },
  "steps": [ ... ]
}
```

- `sandbox_mode`（可选）：相对主会话权限**只允许单向收窄**（放宽会被注册期拒绝），向下传播给本 Workflow 内所有 `command`、`agent`、`team` 与子 `workflow`。
- `scripts`（可选）：本 Workflow 私有的随包脚本字典 `{ "<文件名>": "<UTF-8 正文>" }`：
  - 文件名仅允许 `[A-Za-z0-9][A-Za-z0-9._-]*`（禁止 `/`、`\`、`..`、隐藏名及大小写冲突）；
  - 体积限制：单脚本 ≤ 64 KiB、单 Workflow 最多 16 个脚本且合计 ≤ 256 KiB，正文非空且不含 NUL 字节；
  - 隔离保证：运行时物化在 `~/.aaa/data/delegations/` 下的只读目录（不在工作区也不在 `/tmp`），对沙箱子进程**可读不可写**；保存后落盘为只读文件并在运行期做 SHA-256 防篡改校验。

## 步骤类型（`steps` 数组元素）

所有步骤的 `name` 在整个 Workflow（含嵌套分支）内必须唯一。

### 1. AI 执行对象步骤（`agent` / `team` / `workflow`）

```json
{ "kind": "agent", "name": "fix_bug", "ref": "fixer" }
```

- `kind` 取 `"agent"`、`"team"` 或 `"workflow"`，`ref` 指向同包私有定义或 `"public:<名>"`。

### 2. 确定性命令 / 随包脚本步骤（`command`）——两种互斥写法

**写法 A：命令行模式（适合 `pytest`、`ruff`、`git` 或调用仓库已有脚本）**

```json
{
  "kind": "command",
  "name": "run_tests",
  "command": "pytest -q",
  "stdin": "none",
  "timeout": 60,
  "fail_fast": false,
  "sandbox_mode": "read-only"
}
```

- 若本 Workflow 声明了 `scripts`，运行期会自动注入环境变量 `AAA_SCRIPTS_DIR`（只读脚本目录）、`AAA_WORKFLOW_NAME`、`AAA_STEP_NAME`，可在命令中通过 `"$AAA_SCRIPTS_DIR/foo.py"` 引用。
- 不可同时传 `args` 或 `interpreter`。

**写法 B：随包脚本直调模式（推荐运行 `scripts` 中的脚本，免 shell 拼接与转义风险）**

```json
{
  "kind": "command",
  "name": "parse_output",
  "script": "extract.py",
  "args": ["--strict"],
  "interpreter": "python",
  "stdin": "previous",
  "timeout": 30,
  "fail_fast": false
}
```

- `script` 必须已在当前 Workflow 的 `scripts` 中声明；
- `args`（可选）：字符串列表，直接作为子进程 `argv` 传递；
- `interpreter`（可选）：`"python"` | `"sh"` | `"bash"`；省略时 `.py` 自动用当前 `sys.executable`、`.sh` 用 `/bin/sh`，其余后缀必须显式指定。

**共用可选字段**：

- `stdin`：`"none"`（默认，传空输入防交互阻塞）| `"previous"`（把上一步输出文本作为 stdin）| `"input"`（把 Workflow 初始 input 作为 stdin）；
- `timeout`：正数秒，实际生效上限为 `min(timeout, tools.shell_timeout)`；
- `fail_fast`：默认 `false`（非零退出码返回 `StepOutput(success=False)` 并保留完整输出供下游 `Condition` 捕获）；设为 `true` 时非零退出立即中止后续步骤；
- `sandbox_mode`：可选单向收窄（如把检查步收窄为 `"read-only"`）。

**输出合并规则**：退出码为 0 时优先取 `stdout`（空则取 `stderr`）；非 0 时合并 `stdout` 与 `stderr` 非空内容（保住测试失败摘要与堆栈），并受 `tools.shell_output_bytes` / `tools.shell_tail` 截断上限约束。

### 3. 条件分支步骤（`condition`）

```json
{
  "kind": "condition",
  "name": "on_failure",
  "after": "run_tests",
  "status": "failed",
  "then": [ ... ],
  "else": [ ... ]
}
```

- `after` 必须是当前路径上已经出现过的前序步骤名；
- 条件谓词在以下三项中**恰好选一项**（互斥）：
  - `status`：`"succeeded"` | `"failed"`（依据前序 `StepOutput.success` 判定，最适合承接 `command` 退出码）；
  - `contains`：非空字符串（前序输出文本包含字面子串）；
  - `equals`：字符串（前序输出精确相等，自动容忍首尾空白）。
- 若前序步骤被外层分支跳过而未产出结果，条件求值为 `False`（若有 `else` 则走 `else`）。

### 4. 并行步骤（`parallel`）

```json
{ "kind": "parallel", "name": "checks", "steps": [ ... ] }
```

- 仅用于彼此独立的步骤（如同时跑 `ruff` 与 `pytest`）。
