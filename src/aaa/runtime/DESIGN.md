# runtime — 模块设计

## 边界与目标

装配主 Agent、配置进程日志；不介入 Agno 执行路径。启动与重建按当前模型、权限和记忆引擎装配，新建与续聊只选择会话。

## 拥有者与不变量

- `build_agent` 是主 Agent 的唯一装配入口。
- 切换模型或权限模式重建执行体，不原地改模型或 fallback 配置。
- 持久化固定为 `~/.aaa/data/sessions.db`（`SqliteDb`）；`metadata={"cwd": …}` 写进会话记录，是 `-c` 的目录归属依据。
- 压缩参数全部来自 `context`（其值来自 `config.toml`）：阈值 `compact_threshold(window, settings)`、`uncompacted_runs=history_runs(settings)`、预算 `compaction_budget(settings)`，并开启压缩消息存储/搜索与溢出即压缩。
- `tools_for_mode` 将 `boundary` 声明的能力集合、根、启动目录、确认名单与只读子目录清单交给 `tools.assemble`，并传入配置中的数值上限。
- `runtime/prompts/` 维护内置中文指令：基础指令（身份与工作方式）、当前目录、权限模式说明、按工具裁剪的工具指引（文件与检索、shell、PowerShell、后台任务、任务清单、委派）。构造时，非空 `~/.aaa/SYSTEM.md` 替换基础指令，`~/.aaa/APPEND_SYSTEM.md` 追加用户说明；缺失或空文件不覆盖，不可读时记警告。工具指引只在对应工具实际装配时追加，段内以工具名开头的条目也按工具裁剪。装配顺序固定为：基础指令 → 用户追加 → 项目指令 → 当前目录 → 权限模式说明 → `<permission_mode>` → shell → PowerShell → 文件与检索 → 后台任务 → 任务清单 → 委派。文本传给 Agno `instructions`，不接管系统消息或授权。
- 技能由 Agno 原生 `agno.skills.Skills` 装配（`plugins.build_skills`）：每个启用的技能目录一个 loader，按 builtin → user → project 传入（Agno 后到覆盖，等效先到先得的优先级 project > user > builtin），`validate=False` 保持宽容发现；`<skills_system>` 索引与 `get_skill_instructions`/`get_skill_reference`/`get_skill_script` 三工具由 `Agent(skills=…)` 原生注入，aaa 不自建读取工具。脚本执行属模型可用能力（owner 已接受）。来源标签（project/user/builtin）由宿主按目录先到先得单独记录，供 `/skills` 与启动摘要使用。技能包是目录组织（技能根下的分组目录即包，`PACK.md` 给描述，`.disabled` 停用）：发现递归任意深度并与 `trust` 指纹共用同一遍历规则；索引里包渲染成「名字 + 描述 + 成员名单」的 names-only 条目，包内技能名保持可见、描述省略（`PackSkills`，read-only 变体 `without_scripts()` 保留包视图）。
- 主 Agent 装配 `list_delegations`、`register_delegation`、`delegate_task`、`save_delegation`。宿主注册表跨同一 CLI 实例的 Agent 重建复用；临时定义按原生 run 的用户与会话隔离，保存只接受本轮 HITL 已确认的原始定义。
- `knowledge` 只经装配点接入：内置是 Agno `Knowledge`（向量库默认 LanceDB、嵌入走 OpenAI 兼容端点，索引按嵌入模型分目录）；外置由 `knowledge.KnowledgeHost` 适配成 `KnowledgeProtocol`，同样传给 `Agent(knowledge=…)`。检索工具由 Agno 原生注入，说明块由 `system_instructions` 合成，`add_knowledge_to_context` 关闭——没有轮前自动注入。
- Agent 只使用应用传入的生效来源：内置保留 Agno 原生 `MemoryManager`（同一 model/db）；外置只借用宿主召回与观察回调，不创建原生 manager；关闭两者都不用。装配不发现、不创建外置引擎。
- 不启用治理策略；知识库只按 `knowledge.source` 装配，关闭时不构造。`add_history_to_context` 与 `num_history_runs` 负责把同会话历史带进下一轮。
- `fallback_models` 为空时传 `None`，不传空列表。

## 对外接口

- `build_agent(..., skills=None, memory=None, delegation=None, delegation_models=()) -> Agent`：CLI 提供扩展、技能束、记忆引擎、委派注册表与可选模型范围。
- `tools_for_mode(mode, settings, policy=resolve_policy, changed=None) -> list`：`policy` 是隔离/能力声明的替换点，`changed` 是批内共享的改动收集器。
- `setup_logging(settings)`：为 `agno` 与 `aaa` 配置同一个文件 handler，移除终端 handler 并关闭传播，保证非交互 JSON 输出为纯 JSONL；重复调用不重复挂载；级别取 `log.level`，`AAA_LOG_LEVEL` 可临时覆盖。
- 日志轮转与库告警阈值来自 `log.max_bytes` / `log.db_warn_bytes`；`sessions.db` 超限只告警，不清理。

## 委派

- `delegate_task` 在 `workspace-write` 挂确认暂停：每批经用户确认一次，确认内容按概览/详情两档展示（`cli.confirm_detail`）；拒绝则整批不执行。`read-only` 与 `danger-full-access` 不弹确认。
- `background=true` 只在交互会话启用。Agno 原生后台运行负责排队、并发和终态；aaa 只观察结果、保留发起会话归属并交给 CLI。`delegation.background_max_parallel` 默认 32，重启生效，与同步委派的 `delegation.max_parallel` 独立。后台子运行使用独立 SQLite 库。
- 子代理沿用主会话的拦截规则，但没有审批通道：写类与命令类工具（`JUDGED_TOOLS`）挂 `_guard` 钩子并去掉确认暂停，调 `boundary.judge` 判定——放行的直接执行，需要拦截的直接拒绝并把理由回填主 Agent；读类工具一律放行。需要用户确认的第三方工具子任务不执行、原因回填。
- 批内子代理的写路径挂共享的改动收集器；批结果的外层带 `changed_files`（`workspace-write` 下本批实际改动的文件）与一行批摘要，结果行保持「任务行」语义。
- 批量质量门：两项及以上的批量在派出任何子任务之前校验——占位的 input（`todo`、`task N`）、未展开的模板占位、不足 8 个字符的 input 整批拒绝并给出改写指引；同一 input 重复提交有意放行。
- 实时日志：每个子任务一个追加式日志（`delegation_live_log.py`，`~/.aaa/logs/delegation/<batch_id>/task-<n>.log`），记下生命周期与每次工具调用及结果首行，被拒绝的调用同样留痕；只记委派定义里声明的工具，Team 与 Workflow 自带的原生工具不记。三档全挂，纯侧信道，建不出来或写失败即停用该写入器、不影响委派。路径随批结果（`live_logs` 与结果行的 `live_log`）返回，批跑期间可读。
- 摘要预算：单任务结果超过 `delegation.summary_max_chars`（默认 4000）时，按头 75% 尾 25% 截取并尽量对齐到整行；首尾以换行分隔，正文不超预算。批次目录可写时，全文落盘为 `task-<n>.summary.md`，结果行带 `summary_spill` 回读路径，不依赖实时日志。

## 计划

委派演进的缺口清单只在 `docs/delegation-design.md`「演进方向」维护。与模块边界相关的一条：委派执行体独立成模块时，线程池、批调度与生命周期管理从本模块拆出，线程池改守护线程池并补卡死检测。


