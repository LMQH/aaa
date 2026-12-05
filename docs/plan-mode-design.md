# Plan 模式规格

状态：**计划（未实现）**。本文件是跨模块规格；落地前需 owner 确认第十节的待决策项。

归属：按 `AGENTS.md`，跨模块设计放 `docs/`；单模块机制与不变量在各自 `DESIGN.md` 维护，本文件不复制。

**注**：OS 沙箱 + 统一工具面已定方向（`docs/sandbox-design.md`）；本文件中“`read-only` 没有 shell”等当前实现描述，将在沙箱落地后按统一工具面更新。

关联：`docs/architecture.md`、`src/aaa/cli/DESIGN.md`、`src/aaa/boundary/DESIGN.md`、`src/aaa/runtime/DESIGN.md`、`src/aaa/config/DESIGN.md`、`src/aaa/sessions/DESIGN.md`。

## 一、目标

在 aaa 中提供对话式 Plan 模式：

- 普通文本可以结束回合，不设“必须提问或提交计划”的结算守卫；
- 完整计划以 `<proposed_plan>` 块呈现，并在回合结束时自动写入计划文件；
- 计划提出后可以继续讨论和修改，也可以由用户选择执行；
- 退出 Plan 模式只由用户显式切换；用户打断立即结束当前回合。

非目标：不改 Agno 执行路径；不新建错误码表；不做 OS 级沙箱；不做模型自动退出或自动批准。

## 二、架构边界：Plan 模式与权限模式分离

这是本规格的硬边界：

- Plan 模式是**交互/协作模式**，不是权限模式。
- 进入/退出 Plan 模式**不改变** `boundary.MODES`、当前权限档、工具能力集合或隔离范围。
- 工具可用性只由当前权限模式决定；Plan 模式不额外增删工具。
- “规划期不修改仓库”是**提示词约束**，不是权限层强制；与 Codex 的 Plan 模式一致。
- 如果当前权限是 `workspace-write`，写/命令工具仍然可用；模型被要求只做非变更操作。
- 如果当前权限是 `read-only`，就没有 shell，`git status` 也不可用；是否在 Plan 模式额外提供非变更命令，见第十节。

由此撤回旧结论：Plan 模式不再“复用 read-only”、不再保存/恢复 `previous_mode`、不再单独过滤 MCP/记忆/委派；这些属于权限层，不属于 Plan 模式。

## 三、状态机

```text
INACTIVE ── /plan / --plan ──▶ ACTIVE
ACTIVE   ── 回合结束且计划块完整 ──▶ REVIEW
REVIEW   ── 继续规划 ──▶ ACTIVE
REVIEW   ── 执行当前会话 / 新会话执行 ──▶ INACTIVE
REVIEW   ── 退出 ──▶ INACTIVE
ACTIVE   ── /plan off ──▶ INACTIVE
ACTIVE   ── 用户打断 ──▶ ACTIVE（当前回合结束，模式不变）
```

状态字段：

```python
@dataclass
class PlanState:
    active: bool = False
    file: Optional[Path] = None
    proposal: Optional[PlanProposal] = None
```

`AppState.plan` 是唯一状态源。进入/退出只改 Plan 状态与系统提示词，不改权限模式。

## 四、计划协议

### 4.1 块格式

- 起止标记：`<proposed_plan>` 与 `</proposed_plan>`。
- 只解析助手文本；工具调用参数里的同名文本不算。
- 回合结束后一次性解析完整文本；不在流式过程中落盘。
- 完整块：起止标记成对、内容非空。
- 多个完整块：取最后一个，前面每个记一条警告。
- 未闭合块：不写文件、不进入 REVIEW；输出警告，停留在 ACTIVE。
- 空块或只含标题：不写文件、不进入 REVIEW。

### 4.2 标题与 slug

- 标题：计划块内第一个一级标题（`^#\s+`）；没有则用 `Plan`。
- slug：标题转小写、空白转 `-`、只保留 `a-z0-9-`、合并连续 `-`、去首尾 `-`、截断 64 字符；为空时用 `session-<session_id[:8]>`。
- 同一项目同名 slug 覆盖前一份计划；不保留历史版本。

### 4.3 解析接口

新增 `cli/plan.py`：

```python
PLAN_OPEN = "<proposed_plan>"
PLAN_CLOSE = "</proposed_plan>"

@dataclass(frozen=True)
class PlanProposal:
    title: str
    slug: str
    content: str
    warnings: tuple[str, ...] = ()

def parse_plan(text: str, session_id: str) -> tuple[Optional[PlanProposal], list[str]]:
    """返回最后一个完整计划与警告；没有完整计划时返回 (None, warnings)。"""

def plan_file_path(project_root: Path, slug: str) -> Path: ...
def write_plan(proposal: PlanProposal, project_root: Path) -> Path:
    """原子写入并返回路径；失败抛 PlanWriteError。"""

class PlanWriteError(Exception): ...
```

解析约束：

- 只认 ASCII 标记；大小写敏感。
- 块内容保留原换行，去掉首尾空行；不解释 Markdown。
- 计划正文上限由 `plan.max_chars` 控制；超限不写文件，输出警告。

## 五、计划文件

### 5.1 路径

```text
<project-root>/docs/plans/<slug>-plan.md
```

- `project-root`：包含 `.git` 或 `AGENTS.md` 的最近祖先；找不到时用启动目录。
- `PROJECT_PLANS_SUBDIR = Path("docs/plans")` 在 `config/paths.py` 定义。
- 不写 `~/.aaa`，不写模块源码目录。
- 这是运行期实施计划，不是持久设计文档；`docs/plan-mode-design.md` 才是本特性的设计规格。

### 5.2 内容

- 文件内容为计划块正文（Markdown）。
- 只存正文；不加 frontmatter、不加时间戳、不加会话元数据。
- 标题在正文一级标题里，路径里的 slug 可反推。

### 5.3 写入

- 目录不存在则创建；计划文件按项目文件权限写入。
- 临时文件 + `os.replace` 原子替换；同名 slug 直接覆盖。
- 不建备份、不建历史版本、不建 `archive/`。
- 写入失败：输出警告，保留内存中的计划；REVIEW 仍可用，但状态显示“未落盘”。
- 中断或未完成计划不写文件。

### 5.4 生命周期（硬约束）

1. 计划提出时自动写入。
2. 实现期间，计划文件是当前任务的事实源。
3. 实现并验收后立即删除；删除是完成的一部分。
4. 不归档、不备份、不移动到其他目录、不保留历史版本、不建索引或模板。
5. `docs/plans/` 为空是正常状态；不得以“以后可能有用”为由留下文件。
6. `/plan done` 删除当前计划文件（确认一次），并清空 `plan.file`；不自动重建。
7. 任务未完成时保留计划文件；不得把“已执行”当成“已验收”。

## 六、审查面板

### 6.1 展示时机

- 回合结束且 `parse_plan` 返回完整计划后展示。
- 不在流式过程中展示；不打断工具调用或审批。
- 展示内容：标题、slug、文件路径、计划摘要；完整内容已在聊天中。

### 6.2 动作

| 动作 | 行为 |
|---|---|
| 继续规划 | 关闭面板，留在 ACTIVE；不重建执行体 |
| 执行当前会话 | 退出 Plan 模式，发送执行消息；权限模式不变 |
| 新会话执行 | 新建会话，只带计划内容执行；权限模式不变 |
| 退出 | 关闭面板，退出 Plan 模式；不执行 |

- 默认选项：**继续规划**（待 owner 确认；理由见第十节）。
- `Esc`：等同继续规划。
- 面板打开时收到普通用户消息：关闭面板，按 ACTIVE 处理该消息。
- 面板打开时收到斜杠命令：关闭面板，按命令处理。

### 6.3 执行消息

- 执行当前会话：发送

```text
执行计划（文件：<绝对路径>）。
<计划正文>
```

- 新会话执行：新建会话后发送同一消息；计划正文保证新会话自包含。
- 计划未落盘时，执行消息只带正文，并提示“计划文件写入失败”。

## 七、模式与命令

### 7.1 进入/退出

- `/plan`：进入；已在 Plan 模式则退出。
- `/plan status`：显示是否激活、计划文件、最近计划标题。
- `/plan off`：显式退出；权限模式不变；计划文件保留。
- `/plan done`：实现并验收后删除当前计划文件（确认一次），清空 `plan.file`；不归档。
- `--plan`：启动即进入（仅交互模式；非交互见第十节）。

进入：

1. 若已激活，返回。
2. `plan.active = True`。
3. 重建执行体，注入 Plan 提示词；**不改变 `state.mode`**。
4. 计划文件路径暂为空，首次计划后填入。
5. 重建失败：回滚 `active`，输出错误。

退出：

1. 若未激活，返回。
2. `plan.active = False`，重建执行体，移除 Plan 提示词。
3. 计划文件保留；`plan.file` 不清空。
4. 重建失败：保留 Plan 状态并输出错误，不静默退出。

### 7.2 与 `/mode`、`/new` 的关系

- `/mode <档>`：只改权限模式，**不退出 Plan 模式**；权限变化按现有 `set_mode` 重建执行体，Plan 提示词保留。
- `/new`：待定（保持 Plan 模式 / 退出 Plan 模式）；不在本规格默认决定。
- `-c` / `-r`：待定（是否恢复 Plan 模式）；不在本规格默认决定。
- `/fork`：待定（是否复制计划文件 / 保持 Plan 模式）。

## 八、非变更引导（不是只读模式）

**Plan 模式不是只读模式。** 它不改变权限，也不把 Agent 置为 `read-only`；它只是计划/协作模式，带一段非变更行为引导。

### 8.1 权限层

- 工具可用性由当前权限模式决定，Plan 模式不增删工具。
- `read-only` 的能力集合与现有实现一致；`workspace-write` / `danger-full-access` 的写/命令工具仍然可用。
- Plan 模式不提供“计划文件写例外”；计划文件由 CLI 写入，不经过模型工具。

### 8.2 提示词层

- Plan 提示词要求模型只做非变更操作：读、搜、静态分析、dry-run、测试/构建（可写缓存，但不改仓库跟踪文件）。
- 禁止编辑、格式化、打补丁、迁移、codegen、以执行为目的的命令。
- 这是行为引导，不是强制层；模型违规时，是否被拦住取决于当前权限/审批配置。
- 因此“Plan 模式”和“read-only 权限”是两个维度，不能互相替代。

### 8.3 非变更命令

- 用户要求支持 `git status` 这类不产生变更的命令。
- 当前事实：`read-only` 没有 shell；`workspace-write` 有 shell，但模型被提示词要求不改文件。
- 是否在 Plan 模式额外提供非变更命令能力，见第十节；本规格不默认新增权限或工具。

## 九、接口与失败语义

### 9.1 runtime

```python
# runtime/prompt.py
def instructions_for(
    mode: str,
    tools: Collection[str],
    project_text: str = "",
    plan_file: Optional[Path] = None,
) -> str: ...

# runtime/agent.py
def system_instructions(
    mode: str, tools: list, memory: ActiveMemory, knowledge: Any = None,
    *, project_max_chars: int = 0, plan_file: Optional[Path] = None,
) -> str: ...

def build_agent(
    ...,  # 现有参数
    plan_file: Optional[Path] = None,
) -> Agent: ...
```

- 新增 `runtime/prompts/plan-mode.md`：非变更行为引导、计划块标记、标题要求、继续讨论、无结算守卫、计划文件路径。
- `plan_file` 为空时提示词显示“尚未生成”；首次计划后重建执行体，使模型知道文件路径。
- 权限模式原样传给 `build_agent`；不因 Plan 模式改变。

### 9.2 CLI

```python
# cli/state.py
class AppState:
    plan: PlanState
    def enter_plan_mode(self) -> None: ...
    def exit_plan_mode(self) -> None: ...

# cli/run.py
def stream_run(..., plan_mode: bool = False) -> Dict: ...
# 回合结束后若 plan_mode 且检测到完整计划：
#   summary["plan"] = PlanProposal

# cli/controller.py
# 运行结束后读取 summary["plan"]，通知 UI 展示审查面板
```

### 9.3 失败语义

| 失败 | 行为 |
|---|---|
| 计划块未闭合/为空 | 警告；不写文件；不进入 REVIEW；停留 ACTIVE |
| 计划正文超限 | 警告；不写文件；不进入 REVIEW |
| 计划文件写入失败 | 警告；保留内存计划；REVIEW 可用；状态标注未落盘 |
| 进入 Plan 模式重建失败 | 回滚 `active`；报错；权限模式未动 |
| 退出 Plan 模式重建失败 | 保留 Plan 状态；报错；权限模式未动 |
| 审查面板被用户消息打断 | 关闭面板；按 ACTIVE 处理消息；计划文件不重写 |
| 执行动作失败 | 退出 Plan 模式后报错；不伪造执行成功 |
| 同一回合多个计划块 | 最后一个生效；警告前面的块 |
| 计划块在工具参数中 | 忽略 |

## 十、待决策项

已定：

- Plan 模式与权限模式分离；不层叠 `read-only`。
- 计划文件：`docs/plans/<slug>-plan.md`；实现验收即删；同名覆盖；只存正文。
- 非变更命令：支持 `git status` 这类不产生变更的命令（机制待定）。

待定：

1. **非变更命令的落点**：Plan 模式不改变权限，`read-only` 下没有 shell；要支持 `git status`，是新增独立非变更命令工具，还是要求用户切到有 shell 的权限档？
2. **Plan 模式是否额外过滤工具**：按“与权限分离”，默认不过滤；是否对 MCP/记忆/委派做 Plan 专属限制，需要单独决定。
3. **审查默认动作**：继续规划 / 执行当前会话。
4. **执行消息**：路径 + 正文 / 只带路径 / 只带正文。
5. **非交互/JSON**：是否支持 `--plan` 与 `plan_proposed` 事件。
6. **`/new`**：保持 Plan 模式 / 退出 Plan 模式。
7. **`-c` / `-r`**：是否恢复 Plan 模式。
8. **`/fork`**：是否复制计划文件 / 保持 Plan 模式。
9. **快捷键**：只做 `/plan` / 增加键位。
10. **计划模式与会话元数据**：是否记录 `plan_file` 与会话关联。

## 十一、实施顺序

完整交付 = P1–P5；P1–P3 是第一个可用里程碑，不是最终范围。

### P0 契约定稿

- 确认第十节待决项；更新本文件；拆任务。
- 验收：无待定项影响 P1 开工。

### P1 模式与提示词

- `PlanState`、`enter_plan_mode`/`exit_plan_mode`、`/plan`、`--plan`（若定）。
- `runtime/prompts/plan-mode.md`；`instructions_for`/`system_instructions`/`build_agent` 的 `plan_file` 参数。
- 不改变权限模式；普通文本收尾；打断结束回合；无结算守卫。
- 验收：进入/退出只改 Plan 状态与提示词；权限模式不变；普通文本可结束；无 `ask` 循环。

### P2 计划块与文件

- `cli/plan.py` 解析、slug、原子写入、失败语义。
- 回合结束解析；`plan_proposed` 事件；审查面板；继续规划。
- `/plan done` 删除计划文件；不归档、不备份、不留历史版本。
- 验收：完整计划写文件；继续讨论不重写；未完成/打断不写；写入失败可见；验收后删除。

### P3 执行动作

- 执行当前会话：退出 Plan 模式、发送执行消息；权限模式不变。
- 新会话执行：新会话、只带计划、执行；权限模式不变。
- 验收：两种执行路径可用；当前会话保留上下文；新会话不继承讨论历史。

### P4 非变更引导

- Plan 提示词的非变更引导落地；不新增权限层。
- 按第十节决定是否提供独立非变更命令能力。
- 验收：提示词存在且生效；权限模式未被 Plan 模式改动；非变更命令按决定可用或明确不可用。

### P5 会话、非交互与文档

- 会话元数据（若定）；`/session` 显示；分叉/恢复行为。
- 非交互/JSON 契约（若支持）。
- `docs/architecture.md`、`docs/commands.md`、各模块 `DESIGN.md`。
- 单元/集成/PTY/e2e。
- 验收：文档与行为一致；回归全绿。

## 十二、测试矩阵

### 单元

- 解析：完整、未闭合、空块、多块、工具参数同名、超限。
- slug/标题：有标题、无标题、非法字符、同名覆盖。
- 文件：原子写入、权限、写入失败、目录创建；路径在项目 `docs/plans/`。
- 清理：`/plan done` 删除文件；不产生备份、归档或历史版本；目录可回到空。
- 状态：进入/退出只改 Plan 状态；权限模式不变；打断不退出。

### 集成

- 假模型计划块 → 文件 + `plan_proposed`；继续规划不重写。
- 执行当前会话 / 新会话 → 权限模式不变、会话 id 语义。
- 提示词：Plan 块标记、无结算守卫、计划文件路径、非变更行为引导。
- 权限不变性：进入/退出 Plan 前后 `state.mode` 与工具清单一致。

### 终端与端到端

- PTY：`/plan` 进入、普通文本、计划块、审查面板、继续、执行、退出、打断。
- 真实渠道：最小计划流程一次；高成本场景用假模型覆盖。

### 验收总则

- 用户契约全部满足。
- Plan 模式不改变权限模式，不增删工具。
- 不出现 `ask`/`propose` 结算守卫与循环。
- 计划文件、模式恢复、执行动作、打断行为均有可复现证据。
