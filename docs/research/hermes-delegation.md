# Hermes 委派机制调研(delegate_task 全景)

**结论(置信度:高,全部为本机源码直读证据,无推断)**:Hermes(NousResearch/hermes-agent)的委派是一个**单工具多模式**的成熟设计——`delegate_task` 一个工具承载 spawn/list/steer/stop 四种模式,单任务与批量共用一条代码路径,批内 ThreadPoolExecutor 并行,批外可选整批后台化(异步委派)。它的核心竞争力不在「能不能派」,而在派出去之后的**全生命周期治理**:子代理可转向(steer)、可中断、可实时观察(live transcript)、输出有契约(output_schema + 一次重试)、摘要进父上下文前有预算控制(summary budget + spill)、递归有深度与角色模型(leaf/orchestrator)、并发有上限与批量质量门、写冲突有可选 worktree 隔离。aaa 已吸收其中的批量质量门、live transcript 与摘要预算(机制见 `docs/delegation-design.md`「批次治理」),其余缺口在该文档「演进方向」维护;本文保留为委派演进的参考依据。三家横向对比另见 `harness-subagent-delegation.md`(2026-11-23);本文是该篇 Hermes 侧的专题深读,证据为本机 HEAD 最新快照。

取证版本:本机 `/Users/lmqhx/.hermes/hermes-agent/`(HEAD 快照,2026-11-26 读取)。

## 1. 工具签名:一个工具,四种模式

```python
delegate_task(goal, context, tasks, max_iterations, role,
              background, output_schema, action, subagent_id, message)
```

| 模式 | 触发方式 | 阻塞性 |
|---|---|---|
| spawn(默认) | `goal`(单任务)或 `tasks`(批量数组) | 同步等待整批,或 `background=true` 整批后台 |
| list | `action="list"` | 同步,即时返回 |
| steer | `action="steer"` + `subagent_id` + `message` | 同步,向运行中子代理排队转向文本 |
| stop | `action="stop"` + `subagent_id` | 同步,请求子代理在下一个迭代边界停止 |

控制面(list/steer/stop)永不后台化,且**只作用于本会话的 spawn 树**(`_is_descendant_of` 校验,最多回溯 8 层)——一个会话不能操纵别的会话派出去的子代理。

## 2. 子代理构造

- **全新对话**:子代理不继承父历史,只有「goal + context + 聚焦系统提示」;独立 task_id(独立终端会话、文件操作缓存)。
- **工具继承与剥离**:强制继承父工具集,模型不能自选;子代理固定剥离五件危险品(`DELEGATE_BLOCKED_TOOLS`):`delegate_task`(禁递归)、`clarify`(禁向用户提问)、`memory`(禁写共享记忆)、`send_message`(禁跨平台副作用)、`cronjob`(禁以父之名排程)。整块被剥空的 toolset 直接移除,混合包用逐工具 deny 兜底,保证后续 MCP 刷新时限制不漏。
- **角色模型**:`role` 决定能否再委派——`leaf`(默认,不能再派)与 `orchestrator`(保留 delegate 工具集,可再派自己的 worker)。深度由 `delegation.max_spawn_depth` 控制(默认 1=扁平;≥2 才解锁嵌套编排),orchestrator 的孩子必须是 leaf。
- **凭据继承与池**:委派凭据(`delegation.provider/model`)可独立配置;子代理支持凭据池租约(acquire_lease/swap_credential),分摊限流。
- **系统提示**:任务 + 上下文 + 工作区路径 + 「完成后给紧凑摘要:做了什么/发现什么/改了哪些文件/遇到什么问题——你的回复就是父代理收到的摘要,过长会挤占父上下文」。

## 3. 执行模型:批量并行、join 语义、可中断

- 批内并行:`DaemonThreadPoolExecutor(max_workers=max_concurrent_children)`(守护线程池,父被打断时废弃 worker 不阻塞解释器退出);每个子任务用 `contextvars.copy_context()` 携带上下文进入线程。
- **join 契约**:批量派发时整批互相等待、一起返回——`wait(timeout=0.5, FIRST_COMPLETED)` 轮询而不是 `as_completed()` 死等,父被打断(interrupt)时收集已完成项、放弃未完成项(标记 `interrupted`),绝不永久阻塞。
- 单任务直跑,无线程池开销。
- 心跳:子代理线程内跑 heartbeat 循环,把活动时间戳传播给父(防网关不活动超时误杀);陈旧检测(工具/迭代都不前进的周期计数)单独处理卡死。
- 单项超时:默认**无墙钟上限**——旧的统一超时经常杀死正常重活;卡死保护交给心跳陈旧检测。可配置 `child_timeout_seconds` 选择性恢复硬上限(下限 30 秒)。

## 4. 同步 vs 背景派发(整批为一个异步单元)

`background=true` 时,**整个批**(不是单个任务)作为一个异步单元派到 daemon 执行器,父会话不阻塞;`_execute_and_aggregate` 在后台 join 所有孩子,产出**一个**合并结果块,以一条新消息回到对话。契约原话:「dispatch N subagents, keep chatting, get the combined summaries back together at the end」。

回注对话的轨道设计(值得记):复用既有的 `process_registry.completion_queue`(CLI 与 gateway 都已在空闲时轮询),完成事件作为**新的一轮**进入对话,绝不拼接在工具结果与助手消息之间——保住消息角色交替的合法性与 prompt cache(硬不变量:不改历史上下文)。完成载荷是**自足的任务来源块**(原始 goal、上下文、工具集、派发时间、状态、完整摘要)——父代理可能早已忘了为什么派它,块让它能用结果或判断重新派。

降级路径:有限会话(一次性 runner、无状态 HTTP)无法接收游离结果,自动降级同步执行并在结果里注明;有 session id 可 wake 时走后台 + 自唤醒来替代强制同步。

## 5. 治理配置(全部 config.yaml > env > 默认)

| 配置 | 默认 | 说明 |
|---|---|---|
| `max_concurrent_children` | 10 | 并发子代理上限;>10 时警告成本线性放大 |
| `max_spawn_depth` | 1 | 递归深度(0=父;N 表示 0..N-1 可派) |
| `child_timeout_seconds` | 无 | 默认不设墙钟,靠心跳陈旧检测 |
| `subagent_auto_approve` | false | 子代理线程的危险命令审批回调:false=自动拒(true 为 cron/批量 opt-in);解决 worker 线程无 TLS 审批回调会死锁 TUI 的问题 |
| `worktree_isolation` | false | 写隔离开关(见 §7) |
| spawn pause | RPC/TUI | 总闸:检测到失控树时冻结新派发,不打断已运行的孩子 |

批量质量门(`_validate_batch_tasks`,借鉴 kimi-code agent-swarm 规则):批量模式在**任何孩子被创建之前**拒绝占位 goal、未展开的模板标记、单任务批量;单 goal 形式豁免;重复 goal 允许(best-of-N)。模型的 `max_iterations` 参数被忽略(config 权威),防止模型缩小预算。

## 6. 可观测:live transcript + 摘要预算

- **Live transcripts**:每次派发为每个孩子预建 `cache/delegation/live/<delegation_id>/task-<n>.log`(派发时预写头部,`tail -f` 即挂),逐事件流一行(助手文本/思考/工具调用/结果/生命周期);路径随结果返回,父代理或用户可边跑边看。设计约束:写入永不抛进 agent 循环、逐写打开防崩溃丢失、纯侧信道不碰消息内容(prompt cache 无损)、保留 7 天机会式清理。远程后端(Docker/SSH/Modal)只读挂载该目录,任何后端可读。
- **摘要预算**:N 份子摘要同时进父上下文的溢出防护——按父代理**剩余上下文余量**均摊出每份字符预算;超限摘要保留头 75%/尾 25%(行对齐),全文 spill 到磁盘,页脚告知父代理精确的 `read_file offset=` 回读方式。开场(做了什么)与结尾(结果/改动文件/问题)都存活。
- 结果组装:按 task_index 排序对齐输入顺序;逐任务完成行(✓/✗ [i/N] label 时长)打在父界面上方。

## 7. 写隔离:可选 git worktree(借鉴 Muse Code,净室实现)

`delegation.worktree_isolation: true` 时每个孩子一个独立 worktree,从父 HEAD 检出,分支 `hermes-subagent/<id>`;孩子在里面提交,结果项报告 worktree 路径/分支/提交数/脏状态,**父审查合并**。无新提交且干净的 worktree 自动清理,有活的保留并报告。仅本地终端后端支持(docker/ssh/modal 下沙箱看不见宿主 worktree,跳过而不是半吊子应用)。非 git 工作区静默忽略。

## 8. 结构化输出契约(output_schema)

可选每任务 JSON Schema:契约块(OUTPUT CONTRACT)追加进孩子上下文,父侧用 jsonschema 校验孩子最终答案;失败**恰好一次**有界重试轮,逐字携带校验错误、不重贴 schema(引用 copilot-cli 的模式,未拷代码)。schema 前置 coerce:畸形 schema 让整个调用响亮失败,而不是派出去永远满足不了契约的孩子。

## 9. 转向与中断(steer/interrupt)

- `steer`:把纠偏文本**排队进运行中子代理**——调 `AIAgent.steer()`,文本追加到孩子的下一个迭代边界(当前工具调用永不切断)。所有权校验(owner session/transport/record 三元组精确匹配,gateway 必须传权威)。接受与完成由 registry 锁线性化:若接受后已无交付边界,文本作为 `missed_steer` 排进完成项。
- `stop`:设置孩子的中断标志传播到在飞工具并递归进孙子;不硬杀线程(Python 做不到)。
- 防递归失控:`_is_descendant_of` 防跨树操纵;spawn pause 总闸防失控树。

## 10. 与 aaa 现状的对照

| 维度 | aaa 现状 | Hermes |
|---|---|---|
| 工具形态 | `delegate_task` 同步批量 | 同名工具,spawn+控制面四模式一体 |
| 执行载体 | Agno `Agent/Team/Workflow.run()` 于线程池 | 自研 AIAgent 实例于 daemon 线程池 |
| 后台化 | 无(同步阻塞主会话) | 整批后台 + completion queue 回注新轮 |
| 中途干预 | 仅取消传播 | steer(排队转向)/stop/list,所有权校验 |
| 递归 | 禁止(委派工具不进子代理工具箱) | leaf/orchestrator 角色 + max_spawn_depth |
| 并发上限 | 4(批内)+ 批量质量门 | 10 可调 + 批量质量门 + pause 总闸 |
| 子代理可见性 | 每子任务一份实时日志 + 批后 `changed_files` 清单 | live transcript 边跑边看 + manifest |
| 结果回填 | 摘要预算(固定预算 + 头尾保留 + spill 回读) | 摘要预算(余量均摊+头尾保留+spill 回读) |
| 输出契约 | 无 | output_schema + 一次重试 |
| 写隔离 | per-file realpath 锁 | 可选 per-child git worktree |
| 危险命令审批 | 与主会话同一拦截规则,无通道直接拒绝 + 每批确认 | 子线程 TLS 审批回调(自动拒/自动批) |
| 心跳/卡死 | 无 | heartbeat + 陈旧检测 |

**aaa 已对齐的**:同进程线程形态、批内并行 join、无递归、阻塞式同步返回、变更汇总、批量质量门、实时日志、摘要预算。
**aaa 缺的(按参考价值排序)**:① steer/stop 控制面与运行注册表;② 背景派发与 completion 回注;③ output_schema 输出契约;④ worktree 写隔离;⑤ 心跳与卡死检测。

## 附录:取证明细

- 核心:`tools/delegate_tool.py`(4734 行;结构 3428-3712 入口、3712-4154 聚合+背景派发、2301-2487 单孩子执行/心跳、237-302 steer、213-234 interrupt、353-420 控制面、1061-1165 子提示、1166-1208 工具剥离/角色、734-1023 配置读取)
- 配套:`tools/async_delegation.py`(1603 行;registry/回注轨道)、`tools/subagent_worktree.py`(245 行)、`tools/delegation_live_log.py`(424 行)、`tools/delegation_output_schema.py`(151 行)、`tools/daemon_pool.py`(64 行)
- 机制出处均在正文标注;引语为源码注释原文。
