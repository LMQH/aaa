# MiniViking：随 aaa 分发的外置记忆引擎

> 共享引擎服务、多实例接入、迁移与两批用户认知治理已实现；第三方服务协议见 [docs/memory-engine-design.md](../../docs/memory-engine-design.md)。

MiniViking 是与 `src/aaa` 并列、同一 wheel 分发的独立 Python 包：`miniviking serve` 提供本地共享引擎服务（JSON-RPC 2.0 over Unix socket / named pipe），`aaa` 通过共享客户端连接并管理 engine root；`aaa` 核心不 import 本包内部实现。旧 `aaa.memory_engines` 进程内入口点已退役，`external:miniviking` 只路由共享服务客户端；`Engine` 仍作为引擎实现与测试 API 保留。

## 机制

### 数据形态

- 文件树是唯一事实源，位于 `<engine_root>/vault/`：`<account>/<user>/memories/` 存用户认知，`<account>/<user>/agents/<agent>/` 分 `memories/`、`sessions/`、`resources/`、`skills/` 与 `journal/`。`<engine_root>/policy.toml` 保存按 Agent 的读取/贡献权限。SQLite（`state.sqlite3`，WAL）包含可重建派生索引（FTS5 trigram + 节点表 + 向量）与持久任务表；索引 schema 版本不符时只重建索引，任务表不由内容树推导、不得随索引整库丢弃。
- 节点是带 YAML frontmatter 的 Markdown：`title/abstract/overview/tags/keywords/created/updated/source/importance`。摘要由 LLM 生成（见蒸馏），模型不可用时机械生成（首行/首段截断）。
- 规范 URI：用户认知 `viking://<account>/<user>/memories/<rel>`；Agent 交互内容 `viking://<account>/<user>/agents/<agent>/<kind>/<rel>`；任务 URI 用 `.../tasks/<id>`。旧 `viking://<user>/<agent>/<kind>/<rel>` 作为 default 账号兼容别名解析（含旧逻辑 agent 名 `aaa-main`）。slug 保留 Unicode 字母数字与 `._-`，改写时追加 sha1 前缀防碰撞；所有落盘路径校验在命名空间根之下，`..` 直接拒绝。

### 身份与隔离

- 只消费宿主传入的 `MemoryIdentity`（`account_id`、`user_id`、`agent_id`、`session_id`、`run_id`），不从工具参数推断身份；工具参数出现 `user_id` 等键直接报错。索引 owner 为 `account/user`，Agent 交互内容按 `agent` 隔离，用户认知使用 `(account, user)` 作用域；`session_id`/`run_id` 只用于来源、幂等（同一 `run_id` 不重复蒸馏）与会话摘要归属，不做隔离。
- 用户认知读取/贡献由 `policy.toml` 按 `(account/user, agent)` 控制：默认同一用户各 Agent 可读可贡献，可按 Agent 独立关闭；关闭读取时目录、摘要、检索、直读与工具均过滤用户认知，关闭贡献时 `remember_user` 拒绝写入；策略文件损坏时 fail-closed。`viking_remember` 等工具默认只写 Agent 交互记忆；用户认知经显式 `remember_user`、`/memory cognition promote`/import/编辑入口写入。
- 用户认知节点带 `memory_type`、`source_type`（user_statement / behavior / inference）、`scope`、`status`（active / conflict / superseded）、`version` 与来源 Agent/session/run。同范围同标题：用户明确陈述不被推断覆盖；同类推断/行为冲突保留为 `conflict` 不入召回，用户确认后启用新条目并把同范围旧条目标 `superseded`；变更以 JSONL 持久记录到用户目录 `changes.jsonl`。删除 Agent 时把用户认知与变更日志中该实例来源字段脱敏，不删除用户认知内容。
- 安全：写入/蒸馏/资源摘要前对凭据模式脱敏；用户“不要记住”指令与 `blocklist.txt` 在观察持久化和记忆写入前拦截；`viking_read`/检索遵守 active 状态过滤。`[retrieval]` 的 `enable` 默认关闭，启用后仅 `memory_type=event` 的召回权重按 `event_decay_days`/`event_decay_factor` 时间衰减，不自动删除事实或稳定偏好。

### 召回与注入

`recall` 只查本地索引，不调 LLM；范围是 Agent 交互的 `memories + sessions`，以及（策略允许读取时）用户认知 `(account, user)` 的 `memories`。检索是双路混合（RRF 倒数排名融合）：

- **关键词路**：FTS5 trigram，拉丁词按短语、中文按 3-gram OR 再按 bm25 排序；单词不足 3 字符时逐词 LIKE 回退。
- **语义路**（可选增强）：BGE 系列词嵌入，与 OpenViking 同款方案——`llama-cpp-python` 加载 GGUF 权重本地推理，不引入 torch。默认 `bge-small-zh-v1.5`（f16），权重经 hf-mirror.com 镜像直连从 CompendiumLabs/{model}-gguf 自动下载到 engine root 的 `<engine_root>/models/`（当前 OS 用户私有；镜像模式剥离代理环境，下载结束恢复；`model_path/repo/file` 可覆盖来源）；也可 `provider = "api"` 走 OpenAI 兼容 embeddings 端点。向量存 SQLite 的 **vec0 虚表**（sqlite-vec 扩展，KNN 与元数据过滤在 C 层完成；距离为 L2，归一化向量下与余弦同序），随节点写入由后台任务补齐，换模型自动重建虚表并重嵌；查询向量带 LRU 缓存，推理全程加锁（llama.cpp 上下文不并发）。未安装 `aaa[embedding]`、扩展加载失败、下载或推理失败时自动降级为纯关键词检索并告警。

召回条目文本自带 URI（`[viking://…] 标题 — 摘要`），模型可 `viking_read` 回读；截断与预算由宿主控制。`[embedding]` 的 `query_instruction` 只加在查询前。

### 观察（自动蒸馏）

每轮完成后 `observe` 把 `query/answer/identity` 原子写入 `journal/<session>/<run>.json`（已存在即跳过）并入队 `distill` 任务，5 秒超时内返回。后台 worker（单线程，`tasks.py`）调用 LLM：按系统提示抽取最多 `max_memories_per_turn` 条持久信息（标题/摘要/概述/正文/标签/关键词/重要度），并滚动更新会话摘要节点 `sessions/<session>.md`。同标题（slug 相等）的记忆执行合并：标签与关键词取并集、正文与摘要取新值、created 保留。模型不可用（未配置、协议不兼容、初始化失败、调用失败重试耗尽）时，worker 退化为机械摘要，保证原始轮次仍可被检索。`llm.resolve_with_status` 按「显式独立配置 → `inherit=false` → 宿主 `memory` 角色 → aaa 默认渠道」顺序解析并返回脱敏原因（有效独立模型不按主渠道协议误报退化）；`Engine.status()` 与 `status` RPC 向宿主如实暴露蒸馏状态及嵌入失败阶段（`dependency` / `weights` / `vector_db` / `init`）。

### 模型

共享服务引擎自持 `<engine_root>/config.toml` 的 `[llm]` 配置（`provider/model/base_url/api_key/api_key_env`）；缺省 `inherit=true` 时仍可回落读取 aaa 默认渠道（OpenAI 兼容端点，`openai` 客户端），`inherit=false` 关闭回落。服务化引擎不接收 `HostModels`。环境只有 SOCKS 代理且缺 `socksio` 时，客户端改用 HTTP(S) 代理或直连并告警。抽取与摘要只在后台发生，不进入召回路径。

### 资源导入与技能

- `viking_add_resource` 只做本地文件/目录（不做 URL）：入队 `resource` 任务并立即返回任务 URI；worker 校验类型/大小/数量/深度上限（超限记 `skipped`），按空行切块（默认 4k、最多 20 块），逐块 LLM 摘要后写 `resources/<root>/chunk-NNN.md` 与 `_index.md`。任务状态、失败原因与计数持久化在任务表；`viking_read` 任务 URI 可查状态；重启把 `running` 重置为 `pending` 续跑。
- `viking_add_skill` 写 `skills/<name>/SKILL.md`（数据，不执行）；默认拒绝覆盖同名，需 `overwrite=true`。不接 aaa 的技能目录（`agno.skills`），两套技能体系并存。

### 工具面

七个工具，全部 `viking_` 前缀（避开宿主保留名）：`viking_search`、`viking_read`、`viking_browse`（只读，不确认）、`viking_remember`（写，不确认——增量、可合并）、`viking_forget`、`viking_add_resource`、`viking_add_skill`（写/删，需确认）。参数 schema 由本包声明，宿主只做装配、超时（`memory.tool_timeout`）与确认；用户级错误返回 `Error: <原因>` 文本，意外异常交给宿主转 `Error: <类型>`。浏览输出全部使用完整 URI，模型可直接回读。

### 提示块与配置

`prompt_block` 只含稳定规则（URI 形式、各工具用途、读取层级、身份不可指定），不含动态目录快照。`config.toml` 的 `[limits]` 管切块、条数、深度、`close_timeout` 等运行参数；语义性常量（工具名、kind、URI 前缀）是代码内常量。

### 生命周期

- 引擎由共享服务进程持有：`EngineService` 按规范化 engine root 持独占锁，提供 `miniviking serve`，空闲宽限后可退出；`close()` 先停任务 worker（等待 `limits.close_timeout`，未完成任务退回 `pending`），再关索引连接；重复关闭幂等。启动期失败（目录不可建、索引损坏等）由 `aaa` 客户端按外置契约降级为关闭。
- `aaa uninstall` 先请求 `shutdown` 停止对应 engine root 的共享引擎，再删除默认及配置的自定义 engine root；旧数据迁移只删除旧 `<memory.data_root>/miniviking` 子树。

### 嵌入增强的安装器（embed_install）

`embedding` extra 的依赖直接复用 `pyproject.toml`（或已安装发行元数据）的 `[project.optional-dependencies].embedding` 声明；目标发行名读自 `pyproject.toml` `[project].name`（`amaterasu-agno-agent`），不再硬编码旧名 `aaa`。`embed_install.install` 按实际安装环境探测管理器（仅在当前解释器位于 pipx venv 时才使用 `pipx inject <实际 venv 名>`，否则依次尝试 `uv pip install --python <当前解释器>` 与 `python -m pip install`）；默认源失败自动改用国内镜像（清华源，仅本次命令参数，不改用户全局配置）；超时与启动异常会被捕获并归位，CLI 后台线程通过 `try...finally` 保证可重试。输出与状态明确区分「依赖安装失败（未进入模型权重下载阶段）」与「依赖已安装但模型权重下载失败」。安装写入 site-packages，重启 aaa 后生效。本模块不 import 任何增强包，供 aaa CLI 懒加载调用。

## 不变量与边界

- 文件树是事实源；索引损坏或滞后不影响事实，可通过重建恢复。
- 嵌入缓存目录必须用户私有：不得放在共享目录或多用户可写路径。`diskcache`（经 `llama-cpp-python` 传递，PYSEC-2026-2447）默认用 pickle 反序列化，能写缓存目录的攻击者可在读取时执行代码；用户私有目录把攻击前提限制在已拥有该用户写权限的范围。
- 身份字段全部来自宿主；`/memory` 的 `run_id` 为 `None`，`session_id` 为当前会话或 `None`。
- 蒸馏、导入全部异步且持久化队列；工具调用永不阻塞在 LLM 上。
- 共享引擎是唯一写入者；多个客户端并发接入时由服务端串行化写操作，读看到已提交状态，不提供跨客户端事务。语义检索是可选增强（BGE 本地推理或 API），缺依赖/失败自动降级为关键词；模型权重缓存位于 engine root `/models/`，对当前 OS 用户私有（0700）。
- 导入只处理文本类文件，大小/数量/深度上限在 `limits`；网络请求只有两处：所配 LLM 的蒸馏调用与 BGE 权重/API 的嵌入调用，均不在召回与工具的关键路径上强制依赖（失败降级）。

## 验收对应

- 自动召回、观察、工具、`/memory` 同一 `MemoryIdentity`；身份不可经参数指定 → `tests/test_miniviking.py::ToolTest`、`HostContractTest`、`AgentIntegrationTest`。
- 同 `run_id` 幂等、同标题合并、无模型退化 → `DistillTest`。
- 资源导入任务状态与续跑 → `ResourceTest`、`tasks.py` 重置逻辑。
- `close` 无残留 worker → `CloseTest`。
- 工具面与确认声明 → `HostContractTest`（confirm 集合 `forget/add_resource/add_skill`）。
