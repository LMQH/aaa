# insight — 上下文洞察（只读）

## 边界与目标

只读采集当前模型窗口、压缩线与上下文构成，输出分段 token 估算数据；不装配执行体、不实例化记忆引擎、不写库、不改 `settings`，也不就地改写 Agent 上的任何工具对象。CLI 的 `/insight` 与后续状态诊断共用本模块；渲染留在 `cli`。

## 拥有者与不变量

- **只读复用**：优先直接消费 `runtime.agent.blueprint_of(state.runnable)` 产出的不可变 `AgentBlueprint`（唯一事实源：含实际 `effective_mode`、`role_prompt`、`instructions`、`skills_bundle`、`SmallModelProfile` 与工具归属），不再重跑 `system_instructions` / `tools_for_policy` 造成与 `plan`/角色语义漂移；对未附带蓝图的精简测试替身平滑回退。对 `Toolkit` 惰性注册的 `Function` 与纯函数工具经 `Function.from_callable` 派生只读副本提取 schema，不改写原对象。
- **口径一致**：计数复用 Agno 的 `agno.utils.tokens`（与压缩阈值同源），不另造分词器；本地计数在概览与合计标注 `≈`，单段触发字节降级粗估时以 `*` 区分；权威值只取最近一轮 Agno run 的 `metrics`。
- **固定语义顺序**：十个类目分为「固定开销」与「对话历史」两组，严格按固定语义顺序输出，不按 token 数重排。
- **不重复计数、不设占位行**：记忆静态引导归入基础提示词并在构成列标明；运行期动态召回不落历史，不设单独的「见 1」占位行。
- **成本边界**：单次命令调用内完成；大段文本按内容哈希缓存（LRU），超长文本跳过分词器直接按字节预筛。

## 分段口径

采集按固定开销和对话历史保留十个中英文语义类目；CLI 明细在中文名称后附暗色英文，列宽不足时优先保留中文与数值。

### 固定开销

| 类目 | 英文名 | 采集来源 |
|---|---|---|
| 基础提示词 | `Base Prompt` | `system_instructions`（含当前 `approval`、`sandbox_available`、`work_mode`、已批准的目标、记忆引导、知识库说明）+ 扩展提示词块；构成列只列实际生效项。外置记忆开启时返回值为每轮渲染闭包，采集用空上下文取静态正文，每轮召回块不静态计数并在构成列注明「召回块未计入」 |
| 内置工具 | `Built-in Tools` | `tools_for_policy` 内置面 + 委派工具 + 插件创建工具 + 技能读取工具（`Skills.get_tools()`）+ 记忆工具 |
| 自定义工具 | `Custom Tools` | MCP 工具与用户 Python 扩展工具 |
| 技能索引 | `Skill Injections` | `Skills.get_system_prompt_snippet()` 随系统消息发送的目录摘要 |

### 对话历史

| 类目 | 英文名 | 采集来源 |
|---|---|---|
| 注入上下文 | `Injected Context` | 历史中 `from_history` 的压缩摘要条目（Agno 压缩投影） |
| 用户消息 | `User Messages` | 历史中 `role=user`（非 `from_history`）消息 |
| 工具调用 | `Tool Calls` | `assistant` 消息内 `tool_calls`（工具名与参数） |
| 工具结果 | `Tool Results` | 历史中 `role=tool` 消息 |
| 思考推理 | `Reasoning` | `assistant` 消息的 `reasoning_content` / `redacted_reasoning_content` |
| 助手回复 | `Answers` | `assistant` 文本正文（扣除工具调用与推理） |

TODO 清单不注入上下文（只经工具与 `/todos` 查看），不单列。

## 对外接口

- `collect(state) -> Insight`：返回当前 `(provider, model_id)`、模型窗口、自动压缩线（`compact_threshold`）、历史轮数、全会话累计 `usage`（全部轮次 metrics 求和）、十个固定语义 `Segment`（含 `group`、`name`、`en_name`、`count`、`source`）、`memory_status`、`tokenizer` 与 `warnings`。
- 计数：UTF-8 字节数预筛（超 256 KB 按字节/4 粗估）→ `agno.utils.tokens` 计数 → 模块内内容哈希 LRU 缓存。
- 展示：`/insight` 无参数，全屏只读面板渲染；运行中只读放行，不弹菜单、不改状态。

## 依赖

`insight → boundary, config, context, memory, runtime`（只读）；`cli → insight`。禁止反向依赖；不 import `miniviking`。

## 展示口径

- 顶部展示模型、窗口、估算已用进度条与自动压缩线；有历史轮次时另起一行展示全会话累计 `usage`（输入、输出、缓存读、命中率），不与估算混算。窗口未知时进度条与占比均回落为 `—` /「未知」，不伪造。
- 顶部可用量为窗口减去估算已用量，最低为零。明细按类目、Tokens、占已用、说明对齐；分组汇总与明细均以总已用量为分母，占比与说明置淡。
- 固定开销保留四项（零值显示 `—`）；无历史时仅显示汇总，有历史时展开五项，工具调用与结果合为「工具记录」，助手回复显示为「模型回复」。
- 正常报告以合计结束；仅在发生降级粗估或采集异常时追加提示。
