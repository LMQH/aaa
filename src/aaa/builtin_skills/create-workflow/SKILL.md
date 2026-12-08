---
name: create-workflow
description: 按 Agno 原生编排与 aaa 安全装配边界，创建可试跑、可复用的 Workflow（支持 Agent/Team/子 Workflow、零 LLM 的沙箱命令与私有随包脚本步骤、Parallel 并行与 Condition 条件分支）。创建、解释或改造 aaa Workflow 时必读。
---
# 创建与使用 aaa Workflow（面向 Agent 的机制指南）

## 一、底层架构与安全红线（Agno × aaa 分工）

向用户解释或自己设计 Workflow 时，必须清楚两层边界，避免混淆：

1. **Agno 3.1.12 拥有执行推进**：
   - `Workflow` 由 Agno 原生推进 `Step`、`Parallel`、`Condition`，步骤间通过 Agno 原生 `StepInput` / `StepOutput` 流转（前序文本在 `previous_step_content`，按名读取在 `get_step_output(step_name)`，成败状态在 `StepOutput.success`）。
   - Agno 原生 `Step(executor=fn)` 支持纯 Python 函数步骤。
2. **aaa 拥有安全装配与资产治理**：
   - **核心红线（不可突破）**：绝不把模型临场生成的任意代码放进 `aaa` 主进程内执行（禁止 `exec` / `eval` / 动态导入），以防绕过 OS 沙箱、读取 `~/.aaa/secret.yaml` 或破坏主进程状态。
   - **确定性步骤的正确落地方式**：在声明式 Workflow 中使用 `kind: "command"` 步骤（执行命令行或私有随包脚本 `scripts`）。aaa 在装配点把它翻译成 Agno 原生 `Step(executor=..., max_retries=0)`，并在**独立子进程**中运行：
     - 受限模式（`read-only` / `workspace-write`）下强制走 **OS 沙箱（macOS Seatbelt / Linux bwrap）+ 危险命令守卫**；
     - 固定落入 `ApprovalPolicy=never`（子任务不弹交互审批，越界写、危险命令或无沙箱降级直接拒绝并写入 `refusals`）；
     - 显式设置 `max_retries=0`（避免 Agno 默认重试 3 次），让失败命令只执行一次并把非零退出码（`success=False`）与完整报错日志交给后续 `Condition` 分支处理。
   - **不要把宿主封装边界误述成 Agno 限制**：若用户询问「为何不能直接嵌主进程 Python 函数」，如实说明 Agno 原生支持 `Step(executor=fn)`，而 aaa 出于进程内安全红线，把确定性逻辑统一落到受 OS 沙箱保护的 `command` / 随包脚本步骤中执行。

---

## 二、步骤选型原则

- **优先用 `kind: "command"`（零 LLM 开销）**：凡是确定性、规则明确、不该由模型自由发挥的动作——跑测试、lint、类型检查、构建、格式转换、日志抽取、仓库脚本——一律写成 `command` 步骤。编排器强保执行顺序，模型不会跳步，也不消耗 LLM token。
- **需要判断或修改代码再用 `agent` / `team`**：代码分析、定位根因、编辑修复、方案评审交由 `agent` 或 `team`。
- **黄金工程模式**：`确定性检查（command） → Condition(status="failed") → 修复（agent） → 确定性复验（command）`。检查一遍通过时，整条流程零 LLM 调用直接收工。

---

## 三、完整声明式 Schema 与字段契约

顶层包结构固定为 `{"entry": "<入口名>", "definitions": { "<名>": <定义>, ... }}`：
- 名称正则：`[a-z0-9][a-z0-9_-]*`；
- 引用已保存资产写 `"public:<名>"`，同包私有依赖直接写 `"<名>"`；
- 包内不得存在入口未引用的孤立定义，不得形成循环引用。

### 3.1 Workflow 定义对象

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

### 3.2 五类步骤（`steps` 数组元素）

所有步骤的 `name` 在整个 Workflow（含嵌套分支）内必须唯一。

1. **AI 执行对象步骤（`agent` / `team` / `workflow`）**：
   ```json
   { "kind": "agent", "name": "fix_bug", "ref": "fixer" }
   ```
   - `kind` 取 `"agent"`、`"team"` 或 `"workflow"`，`ref` 指向同包私有定义或 `"public:<名>"`。

2. **确定性命令 / 随包脚本步骤（`command`）——两种互斥写法**：
   - **写法 A：命令行模式（适合 `pytest`、`ruff`、`git` 或调用仓库已有脚本）**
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
   - **写法 B：随包脚本直调模式（推荐运行 `scripts` 中的脚本，免 shell 拼接与转义风险）**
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
   - **共用可选字段**：
     - `stdin`：`"none"`（默认，传空输入防交互阻塞）| `"previous"`（把上一步输出文本作为 stdin）| `"input"`（把 Workflow 初始 input 作为 stdin）；
     - `timeout`：正数秒，实际生效上限为 `min(timeout, tools.shell_timeout)`；
     - `fail_fast`：默认 `false`（非零退出码返回 `StepOutput(success=False)` 并保留完整输出供下游 `Condition` 捕获）；设为 `true` 时非零退出立即中止后续步骤；
     - `sandbox_mode`：可选单向收窄（如把检查步收窄为 `"read-only"`）。
   - **输出合并规则**：退出码为 0 时优先取 `stdout`（空则取 `stderr`）；非 0 时合并 `stdout` 与 `stderr` 非空内容（保住测试失败摘要与堆栈），并受 `tools.shell_output_bytes` / `tools.shell_tail` 截断上限约束。

3. **条件分支步骤（`condition`）**：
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
     - `status`: `"succeeded"` | `"failed"`（依据前序 `StepOutput.success` 判定，最适合承接 `command` 退出码）；
     - `contains`: 非空字符串（前序输出文本包含字面子串）；
     - `equals`: 字符串（前序输出精确相等，自动容忍首尾空白）。
   - 若前序步骤被外层分支跳过而未产出结果，条件求值为 `False`（若有 `else` 则走 `else`）。

4. **并行步骤（`parallel`）**：
   ```json
   { "kind": "parallel", "name": "checks", "steps": [ ... ] }
   ```
   - 仅用于彼此独立的步骤（如同时跑 `ruff` 与 `pytest`）。

---

## 四、典型范例

### 范例 1：测试 → 失败才修 → 复测（零浪费工程闭环）

```json
{
  "entry": "test_fix_verify",
  "definitions": {
    "fixer": {
      "kind": "agent",
      "description": "根据失败日志定位并最小化修复代码",
      "model": "default",
      "tools": ["read_file", "edit_file", "grep", "find"],
      "instructions": "你收到的是上一步测试失败的完整输出。先读相关源码与测试，做最小修复，不要改动无关文件；完成后简述修改原因。"
    },
    "test_fix_verify": {
      "kind": "workflow",
      "description": "先跑单测；失败才调用 fixer 修复并复跑单测",
      "steps": [
        { "kind": "command", "name": "initial_test", "command": "pytest -q", "sandbox_mode": "read-only" },
        {
          "kind": "condition",
          "name": "if_test_failed",
          "after": "initial_test",
          "status": "failed",
          "then": [
            { "kind": "agent", "name": "repair", "ref": "fixer" },
            { "kind": "command", "name": "retest", "command": "pytest -q", "fail_fast": true, "sandbox_mode": "read-only" }
          ]
        }
      ]
    }
  }
}
```

### 范例 2：带私有随包脚本 `scripts` 的跨仓库复用流水线

```json
{
  "entry": "summarize_errors",
  "definitions": {
    "analyst": {
      "kind": "agent",
      "model": "fast",
      "instructions": "基于上一步提取出的错误摘要，给出按优先级排序的排查建议。"
    },
    "summarize_errors": {
      "kind": "workflow",
      "description": "用私有脚本过滤错误行并交给分析 Agent 总结",
      "sandbox_mode": "read-only",
      "scripts": {
        "filter_err.py": "import sys\nlines = [l for l in sys.stdin if 'ERROR' in l or 'FAILED' in l]\nprint(''.join(lines[-50:]) or 'NO_ERRORS')\n"
      },
      "steps": [
        { "kind": "command", "name": "filter", "script": "filter_err.py", "stdin": "input" },
        {
          "kind": "condition",
          "name": "has_errors",
          "after": "filter",
          "contains": "ERROR",
          "then": [
            { "kind": "agent", "name": "analyze", "ref": "analyst" }
          ]
        }
      ]
    }
  }
}
```

---

## 五、标准操作生命周期（严格按序执行）

1. **先查环境**：调用 `list_delegations` 查看已保存入口（`public:<名>`）、可用模型表（`fast`/`default`/`deep`，优先用表名保持跨机器可移植）与可用工具清单。
2. **补齐子定义**：需要新设计 Agent 或 Team 时，分别先调用 `get_skill_instructions(skill_name="create-agent")` 或 `get_skill_instructions(skill_name="create-team")`；需要复杂随包脚本时，可先验证脚本逻辑再装入 `scripts`。
3. **临时注册**：调用 `register_delegation(definition={entry, definitions})`。此时仅在当前会话内存可见，不写入用户磁盘。
4. **试跑验收**：调用 `delegate_task(tasks=[{"ref": "<入口名>", "input": "..."}])` 并用 `wait_agent` 回收结果，核查返回中的 `steps`（每步 `success`/`content`/`error`）与 `refusals`；若有问题可修订定义后用新名称或先在试跑验证通过。
5. **HITL 人工确认落盘（复用资产）**：
   - 一次性任务保持临时，不必调用 `save_delegation`；
   - 有明确复用价值或用户明确要求持久化时，调用 `save_delegation(definition=原定义)`——**必须原样传入注册时同一份对象**；
   - 宿主会触发强制 HITL 确认弹窗，向用户展示入口、命令步骤与随包脚本正文预览（`Ctrl-O` 可看全文）；只有用户批准后才会原子落盘至 `~/.aaa/data/delegations/<entry>.json` 与只读 `~/.aaa/data/delegations/<entry>.scripts/`。

---

## 六、提交前自查清单

- [ ] 所有步骤 `name`（含 `parallel`/`condition` 内）无重复；`condition.after` 指向它之前已执行的步骤。
- [ ] 每个 `command` 步骤只在 `command` 与 `script` 中选一项；每个 `condition` 只在 `status`、`contains`、`equals` 中选一项。
- [ ] 期望失败后进入修复分支的 `command` 步骤保持 `fail_fast: false`（默认）。
- [ ] 没有试图放宽父会话 `sandbox_mode`；需要写工作区的步骤没有被外层 `sandbox_mode: "read-only"` 锁死。
- [ ] 随包脚本不尝试修改自身目录（`AAA_SCRIPTS_DIR` 在沙箱内只读）。
- [ ] `save_delegation` 传入的是与 `register_delegation` 完全一致的原定义，且等待用户人工确认。
