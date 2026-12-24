# 实施规格：Workflow 确定性命令与随包脚本步骤 + Condition 增强

- 状态：旧方案已随独立 Workflow 资产落地被取代（仅留存用于历史校对；现行契约见 [`src/aaa/workflow/DESIGN.md`](../../src/aaa/workflow/DESIGN.md)）。本文件中的 `{entry, definitions}` 委派包与 `save_delegation` 路径已不再支持。
- 关联设计：[`docs/delegation-design.md`](../delegation-design.md)、[`docs/architecture.md`](../architecture.md)、[`src/aaa/runtime/DESIGN.md`](../../src/aaa/runtime/DESIGN.md)
- 依据原则：owner 2026-12-09 确立——禁止将模型临场生成的任意代码放进 `aaa` 主进程内执行；允许确定性命令与随包脚本经 OS 沙箱 + 危险命令守卫在子进程中运行，并经 HITL 人工确认后沉淀为可复用的 Workflow 资产。

---

## 一、目标与非目标

### 目标
1. **零 LLM 确定性步骤（`kind: "command"`）**：在声明式 Workflow 中支持直接执行命令或随包脚本，经 Agno 原生 `Step(executor=..., max_retries=0)` 挂载，零 LLM 推理开销，完整继承 OS 沙箱与双轴权限边界。
2. **随包脚本固定资产（`scripts`）**：Workflow 定义可附带私有脚本文件；保存落盘前须经 `save_delegation` 的 HITL 人工审阅确认，落盘后位于 OS 沙箱只读保护区域，支持跨仓库复用。
3. **`Condition` 谓词增强**：在 100% 向后兼容 `equals` 的前提下，新增零依赖的 `status`（`succeeded` / `failed`）与 `contains` 谓词，打通「确定性命令失败 → 分支交由修复 Agent → 复测」闭环，同时保留完整报错日志透传给下游步骤。
4. **可观测与可审阅**：`save_delegation` 确认弹窗可读展示命令步骤与随包脚本正文预览，`delegate_task` 批确认概览准确列出命令/脚本步骤，子任务实时日志记录每步命令起止、退出码与拒绝原因。

### 非目标（本规格明确不做）
- **不做进程内任意代码执行**：绝不对 JSON 定义里的代码做 `exec` / `eval` / 动态 `import`。
- **不做扩展注册进程内 Python 步骤**：现阶段 `command` + 随包脚本已覆盖核心场景，不为进程内 Python 步骤预留空壳或新增扩展协议 API；Workflow 步骤按 `kind` 分派，未来确有强需求再增量扩展。
- **不引入 `cel-python` 依赖**：已核实当前 `.venv` 中 Agno 3.1.12 的 `CEL_AVAILABLE=False`（未安装 `cel-python`）。本规格优先以零依赖的 `status` / `contains` / `equals` 完成闭环；是否引入 `cel-python` 支持 CEL 表达式单列为后续可选切片，须另行确认依赖与锁文件变更。
- **不放宽子任务权限模型**：Workflow 内的 `command` 步骤与子代理一致，固定落入 `ApprovalPolicy=never`（彻底静默·越界硬拒），不转发交互审批，不允许提权（`escalate`）。

---

## 二、Schema 与静态校验契约（`delegation_registry.py`）

### 2.1 Workflow 定义扩展
在保持既有 `{entry, definitions}` 包结构不变的前提下，`kind: "workflow"` 的对象字段扩展为：

| 字段 | 必需 | 类型 | 说明 |
|---|---|---|---|
| `kind` | 是 | `"workflow"` | 固定值 |
| `steps` | 是 | `list[dict]` | 非空步骤列表 |
| `description` | 否 | `str` | 非空描述 |
| `sandbox_mode` | 否 | `str` | 可选，仅允许相对父策略单向收窄（`narrow_sandbox_policy`），向下传播给本 Workflow 内全部 `command`、`agent`、`team` 与嵌套 `workflow` |
| `scripts` | 否 | `dict[str, str]` | 随包私有脚本映射：`{ "<文件名>": "<UTF-8 脚本正文>" }` |

#### `scripts` 静态校验不变量
- 键（文件名）：仅允许安全相对文件名（正则 `^[A-Za-z0-9][A-Za-z0-9._-]*$`，禁止路径分隔符 `/` `\`、`..`、以 `.` 开头的隐藏名）；大小写归一化后不得冲突（兼容 macOS/Windows 大小写不敏感文件系统）。
- 值（正文）：必须为非空 `str`，不得含 NUL 字节（`\x00`）。
- 体积边界（具名常量，防滥用与超大 JSON）：单脚本不超过 `64 KiB`（UTF-8 字节），单个 Workflow 定义最多 `16` 个脚本、合计不超过 `256 KiB`。
- 作用域：`scripts` 仅归属声明它的那一个 Workflow 定义私有，不可跨定义引用；未在 `scripts` 中声明的脚本名若被 `script` 字段引用，注册期直接拒绝。

### 2.2 `command` 步骤 Schema
支持两种互斥执行写法（同属 `kind: "command"`）：

1. **命令模式（通用 shell / 工作区命令）**：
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
2. **随包脚本模式（直接 `argv` 调用，免 shell 拼接与转义）**：
   ```json
   {
     "kind": "command",
     "name": "extract_errors",
     "script": "extract.py",
     "args": ["--format", "compact"],
     "stdin": "previous",
     "timeout": 30,
     "fail_fast": false
   }
   ```

| 字段 | 必需 | 类型 | 默认 | 说明 |
|---|---|---|---|---|
| `kind` | 是 | `"command"` | — | 步骤类型 |
| `name` | 是 | `identifier` | — | 同 Workflow 内全局唯一 |
| `command` | 二选一 | 非空 `str` | — | 经 shell 执行的命令行；有随包脚本时自动注入 `AAA_SCRIPTS_DIR` 环境变量 |
| `script` | 二选一 | `str` | — | 引用本 Workflow `scripts` 中声明的脚本名；与 `command` 互斥 |
| `args` | 否 | `list[str]` | `[]` | 仅可与 `script` 搭配，直接作为子进程参数传递，不经过 shell 拆词 |
| `interpreter` | 否 | `"python"` \| `"sh"` \| `"bash"` | 按后缀推断 | 仅可与 `script` 搭配；缺省 `.py` 用当前 `sys.executable`、`.sh` 用 `/bin/sh`，其他后缀须显式指定支持集合内的解释器 |
| `stdin` | 否 | `"none"` \| `"previous"` \| `"input"` | `"none"` | 喂给子进程标准输入的内容来源 |
| `timeout` | 否 | 正整数/浮点（秒） | `tools.shell_timeout` | 实际生效上限为 `min(step.timeout, tools.shell_timeout)` |
| `fail_fast` | 否 | `bool` | `false` | 非零退出时是否置 `StepOutput.stop=True` 立即中止后续步骤 |
| `sandbox_mode` | 否 | `str` | 继承父策略 | 仅允许相对父策略单向收窄 |

校验规则：
- `command` 与 `script` 必须恰好存在其一；`args`/`interpreter` 仅允许随 `script` 出现。
- 注册期即校验 `sandbox_mode` 不得宽于当前父策略。

### 2.3 `Condition` 步骤 Schema 扩展
保留既有必需字段 `kind`、`name`、`after`、`then` 与可选 `else`，判断谓词在以下三项中**恰好选一项**（互斥）：

| 谓词字段 | 类型 | 语义 |
|---|---|---|
| `equals` | `str` | （既有兼容）前序步骤输出文本去首尾空白后精确等于 `equals` |
| `status` | `"succeeded"` \| `"failed"` | 依据前序步骤 `StepOutput.success` 判定（`succeeded` 要求 `success is True`，`failed` 要求 `success is False`） |
| `contains` | 非空 `str` | 前序步骤输出文本包含字面子串 `contains` |

边界语义：
- `after` 引用的步骤名必须在 `previous` 集合中（注册期静态校验）。
- 若前序步骤因外层条件跳过导致运行时 `get_step_output(after)` 为 `None`，谓词统一求值为 `False`（走 `else` 分支若有），不抛异常。
- 当 `command` 步骤失败（`exit_code != 0`, `fail_fast=False`）并被 `Condition(status="failed")` 捕获进入 `then` 分支时，下游步骤经 Agno 原生 `StepInput.previous_step_content` / `get_step_output(after)` 完整获得该命令的报错输出文本。

---

## 三、存储布局、只读隔离与防篡改（`delegation_registry.py`）

### 3.1 为什么随包脚本绝不落在 `/tmp` 或工作区
在 `workspace-write` 模式下，工作区与系统临时目录（`/tmp`、`$TMPDIR`）均在 OS 沙箱的可写根内，而 `~/.aaa/` 位于可写根之外（对受限沙箱子进程**天然可读不可写**）。因此：

- **临时试跑态（`register_delegation` 后、`save_delegation` 前）**：
  - 临时定义仍仅存内存，不污染已保存列表。
  - 若运行包含随包脚本的临时 Workflow，运行前将脚本物化到 `~/.aaa/data/delegations/.staging/<run_token>/`（文件权限 `0444`，目录权限 `0500`），运行结束（无论成功、失败或取消）在 `finally` 中清理该子目录；启动/初始化时可安全清理遗留的孤儿 `.staging/` 空/陈旧目录（或仅删本次创建目录，不误伤并发运行）。
- **已保存资产态（经 `save_delegation` HITL 人工确认后）**：
  - 既有 JSON：`~/.aaa/data/delegations/<entry>.json`（保留完整 bundle 定义，包括 `scripts` 原文，确保 `public()` 校验与快照一致性）。
  - 实体脚本目录：`~/.aaa/data/delegations/<entry>.scripts/<filename>`（仅在包内存在随包脚本时创建；文件权限 `0444`），便于用户直观审查与备份。
  - 原子性与防篡改：
    - `save()` 在 `DELEGATIONS_DIR` 下通过临时 staging 目录落盘脚本与 JSON，校验无重名覆盖后原子就位；任一步失败不留半成品。
    - 运行已保存 Workflow 读取 `<entry>.scripts/` 时，比对磁盘脚本与 `<entry>.json` 中记录的 SHA-256（或正文）；若被外部篡改或缺失，明确拒绝执行并报校验失败，不静默运行不一致的脚本。

---

## 四、运行时执行与安全语义（`delegation.py`）

### 4.1 装配到 Agno 原生 `Workflow`
- 每个 `command` 步骤翻译为 `Step(name=label, executor=_make_command_executor(...), max_retries=0)`。
- **关键不变量**：`max_retries=0` 必须显式设置，避免 Agno 3.1.12 默认 `max_retries=3` 导致失败命令（如失败的 `pytest`）被静默重跑 4 次。
- 同步子进程阻塞调用经 `asyncio.to_thread`（或既有 `_offload`）脱离 Agno 后台事件循环，不阻塞同批并发委派。

### 4.2 权限、危险命令与 OS 沙箱判定
每个 `command` 步骤执行前，固定以 `approval=APPROVAL_NEVER` 按子级 `child_policy`（经 `narrow_sandbox_policy` 收窄后）过同一道安全门：

1. **取消检查**：若父 run 已取消（`is_cancelled`），直接返回 `StepOutput(content="步骤未执行：运行已取消", success=False, error="cancelled", stop=True)`。
2. **危险命令与降级门控**：
   - `command` 模式：调用 `boundary.judge("run_shell_command", {"command": cmd}, effective_base, child_policy.mode, approval=APPROVAL_NEVER, sandbox_available=sandbox_available, policy=child_policy)`。命中危险命令清单或无沙箱降级时直接拒绝。
   - `script` 模式：若 `child_policy.mode != MODE_FULL` 且 `not sandbox_available`，直接拒绝（fail closed，不降级裸跑）。
   - 被拒绝时：将拒绝原因记入本任务 `reasons`（随结果 `refusals` 回流主 Agent），实时日志写 `[command] <name> denied`，返回 `StepOutput(content=reason_text, success=False, error="denied", stop=True)`。
3. **子进程执行**：
   - 受限模式（`read-only` / `workspace-write`）：必须经 `Sandbox.run(argv, cwd=effective_base, policy=child_policy, env=step_env, stdin=stdin_bytes, timeout=effective_timeout)` 执行。
   - `danger-full-access`：直接受控子进程执行（复用超时与进程组强杀，无沙箱写拦截，但 `command` 模式仍已过危险命令拦截）。
   - `argv` 构造：
     - `command` 模式：POSIX 用 `["/bin/sh", "-c", cmd]`（Windows 用既有命令壳约定）。
     - `script` 模式：`[interpreter_bin, str(script_path), *args]`，不经 shell 展开。
   - `env` 构造：基于当前环境副本，追加 `AAA_STEP_NAME`、`AAA_WORKFLOW_NAME`，有随包脚本时追加 `AAA_SCRIPTS_DIR`（只读目录路径）。
   - `stdin` 构造：按 `stdin` 选项编码 UTF-8 字节（`none` 传 `b""` 或关闭 stdin，避免交互命令卡死等待输入）。
4. **结果整理与截断**：
   - `SandboxResult.status == "denied"`（OS 内核拦截越界写）：记入 `reasons`，返回 `StepOutput(content=denial_text, success=False, error="sandbox_denied", stop=True)`。
   - `SandboxResult.status in ("unavailable", "failed")`（含超时）：返回 `StepOutput(content=err_text, success=False, error=res.reason or res.status, stop=True)`。
   - `SandboxResult.status == "ok"`：
     - 输出合并：退出码为 0 时取 `stdout`（为空则回落 `stderr`）；退出码非 0 时优先保留完整错误信息（`stdout` + `stderr` 合并非空段，避免只留其一丢掉 `pytest` 失败摘要），并按 `tools.shell_output_bytes` 与 `tools.shell_tail` 截断。
     - `exit_code == 0` → `StepOutput(content=output, success=True)`。
     - `exit_code != 0` → `StepOutput(content=output, success=False, error=f"exit_code={exit_code}", stop=bool(fail_fast))`。
5. **实时日志**：
   - 在 `delegation_live_log` 写入命令步骤开始、结束状态、退出码与首行摘要，保持与 Agent 工具调用一致的可观测性。

---

## 五、HITL 确认与展示契约（`cli/run.py` + `delegation.py`）

1. **`save_delegation` 确认弹窗（强制人工审阅）**：
   - 保持 `requires_confirmation = True`、`APPROVAL_NEVER` 硬拒、不进「本会话总是允许」缓存、快照哈希精确匹配。
   - 新增 `describe_save(definition, detail=False)` 描述器并挂在 `save_delegation` 上，经 `approve_requirements` 传入 `emitter.ask_approval(..., description=..., allow_always=False, mandatory=True)`：
     - 展示入口名、类型、包含的 `command` 步骤列表（命令/脚本名、`sandbox_mode`、`fail_fast`）；
     - 若含 `scripts`，逐个列出脚本文件名、行数、字节数及正文预览（概览档截断前 N 行，详情档或 `Ctrl-O` 展开完整脚本正文），确保用户落盘前明确审阅全部持久化脚本代码。
2. **`delegate_task` 批确认概览（`describe_batch`）**：
   - 遍历包内所有 `workflow` 定义的 `steps`（含嵌套 `parallel`/`condition`），提取其中的 `command` 步骤（命令或脚本名）纳入概览摘要，不再把纯命令 Workflow 误显为「无工具声明」。

---

## 六、分片实施计划与验收标准

### 实施切片
| 切片 | 改动文件 | 范围 |
|---|---|---|
| S1 | `src/aaa/runtime/delegation_registry.py` | `command` / `scripts` / `Condition(status, contains)` Schema 校验、单向 `sandbox_mode` 传播、随包脚本原子保存与 SHA-256 校验 |
| S2 | `src/aaa/runtime/delegation.py` | `_make_command_executor`（OS 沙箱 + `boundary.judge` + `max_retries=0` + staging 只读物化与清理 + 实时日志）、`_condition` 增强 |
| S3 | `src/aaa/cli/run.py`、`src/aaa/runtime/delegation.py` | `save_delegation` 描述器与 HITL 审阅展示、`describe_batch` 命令步骤可见化 |
| S4 | `src/aaa/builtin_skills/create-workflow/SKILL.md`、`docs/delegation-design.md`、`src/aaa/runtime/DESIGN.md`、`tests/test_delegation.py` | 更新技能说明与正式文档、补齐离线与真实 Seatbelt 沙箱回归 |

### 验收标准
1. **确定性闭环**：在真实 Agno 3.1.12 `Workflow` 中跑通「`command` 步骤执行失败（非零退出）→ `Condition(status="failed")` 命中 `then` 分支 → 下游步骤收到完整报错输出并修复 → 复跑 `command` 通过」，且失败命令只执行 1 次（不触发 Agno 默认重试）。
2. **安全底线**：
   - `read-only` / `workspace-write` 下 `command` / `script` 步骤写入工作区外或 `.git` / `~/.aaa` 被 macOS Seatbelt 拦截并写入 `refusals`；
   - 危险命令被 `boundary.judge` 在执行前拒绝并写入 `refusals`；
   - 无沙箱降级环境在受限模式下硬拒执行；
   - 随包脚本在运行期对沙箱子进程只读不可写，被篡改时拒绝执行；
   - `sandbox_mode` 任何放宽企图在注册期即被拒绝。
3. **HITL 保存闭环**：临时注册含随包脚本的 Workflow 可试跑且不污染持久目录；`save_delegation` 确认弹窗完整展示命令与脚本摘要/预览，拒绝不落盘，批准后原子写入 JSON 与只读脚本目录并可跨会话复用。
4. **向后兼容**：既有仅含 `agent`/`team`/`workflow` 与 `Condition(equals=...)` 的定义及全部既有回归测试零破坏。
