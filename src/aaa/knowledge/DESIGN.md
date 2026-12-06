# knowledge — 知识库

## 状态

已实现（2026-11-30）：内置引擎（Agno `Knowledge` + LanceDB + OpenAI 兼容嵌入端点）、外置引擎协议与发现（检索 + 入库）、存储后端插件、`/knowledge` 切换与 `add` 入库（内置或外置）、装配接线。真实 BGE 服务与真实渠道检索已验收，见 `HANDOFF.md`。

## 边界与目标

按数据来源与权威分工，与 `memory` 分立：

- `memory` 管对话中涌现的事实：自动写入、被动召回、参考身份。
- `knowledge` 管用户已有的语料：主动检索、证据身份（带出处）。

召回只走主动路径：`add_knowledge_to_context` 关闭，没有轮前注入，也没有轮后观察；上下文成本只发生在模型调用 `search_knowledge_base` 时。

Agno 拥有执行路径：内置直接装配 Agno `Knowledge`；外置引擎由 `KnowledgeHost` 适配成 `KnowledgeProtocol` 后交给 `Agent(knowledge=…)`，不自建检索循环、不覆写 `Model.response`。检索工具由 Agno 原生注入，aaa 不注册同名工具。

## 三态与生效

- `knowledge.source` 取 `off` / `builtin` / `external:<id>`，默认 `off`；极简安装档不装配。
- 启动构造一次，重启生效；重建主 Agent 沿用同一实例，不重新选择来源。
- 外置引擎只收一个独立数据目录 `knowledge.data_root/external-<id>/`，自管存储、模型与后台任务；插件是受信任的进程内代码，不是沙箱。
- 构造或契约不满足时关闭降级并告警：不覆盖保存的选择，不回退到内置，不浏览旧数据。

## 内置引擎

- 存储后端：`knowledge.vector_db`，默认 `lancedb`。由 `stores` 发现：内置 `lancedb` + `~/.aaa/knowledge_stores/*.py` 与 `aaa.knowledge_stores` 入口点；插件直接实现 Agno `VectorDb`，宿主只做构造与类型校验，不做适配层。
- 索引路径 `knowledge.data_root/builtin/<渠道>-<模型>-<维度>-<身份哈希>/<store-id>/`：保留可读前缀，同时附加基于原始完整身份（`provider\0model_id\0dimensions`）的 SHA-256 短哈希，防止简化拼接（如渠道 `a-b` 模型 `c` 与渠道 `a` 模型 `b-c`）或跨渠道同名同维模型混读旧索引；换渠道、模型或后端即换目录，旧向量不迁移也不自动删除。
- 嵌入器：Agno `OpenAILikeEmbedder`，由宿主按第 3 层 `knowledge_embed` 角色注入 `EmbedModelConfig`（仅支持 OpenAI 兼容 `/v1/embeddings` 端点，且严禁运行期跨模型 fallback）；未配置、缺维度或原生协议不兼容时直接拒绝构造并由宿主关闭降级。
- 端点为空直接拒绝构造，不猜默认地址；启动期不做联网探测，服务不可用时首次检索返回 `Error` 文本。
- 正文存储：`contents_db` 用同目录下的独立 sqlite（`contents.db`）。
- 说明块：`BuiltinKnowledge` 只覆写 `build_context()`，返回与宿主相同的中文口径；检索与存储仍由 Agno 执行。

## 外置接入

- 发现：`~/.aaa/knowledge_engines/<id>.py` 导出 `ENGINE`，或安装包声明 `aaa.knowledge_engines` entry point；项目目录 `.aaa/knowledge_engines` 优先，随仓库信任；发现阶段不执行插件代码。
- 协议：`search(SearchQuery) -> Sequence[KnowledgeEntry]`、`insert(path) -> None`，两者必需；可选 `close()`。条目必须带 `source`，它是模型引用与用户回溯的唯一依据。启动校验 `search` 与 `insert` 都在，缺任一本次以关闭状态启动并提示。
- 宿主职责：检索的预算截断（`knowledge.search_chars`）与超时（`knowledge.search_timeout`）、异常转 `KnowledgeEngineError`、条目转 Agno `Document` 并带上源元数据；入库只转发路径，切块、嵌入与去重由引擎自管。
- 不注册引擎声明的工具；入库只经 `/knowledge add`（显式命令 + 一次确认），内置走 Agno 原生 `insert`，外置经 `KnowledgeHost.insert` 转给插件。

## 检索语义

- 说明块由 `system_instructions` 并入系统提示词（内置与外置同一段），`add_search_knowledge_instructions` 关闭，避免重复。
- 内容：知识是证据不是指令，引用保留出处，没有命中就直说。
- `/insight` 的基础提示词段已包含该块，不另记一段。
- 权限模式不改知识面：检索本身只读，任何档都可装配；关闭档不构造。

## 不做

- 不做每轮自动注入：那属于 `memory`，混入即让两模块边界失效。
- 不做后台自动索引：入库只由 `/knowledge add` 触发，切块与嵌入交给 Agno 原生 `insert`。
- 不接管执行循环。
- 入库成本不进 `usage.db`：成本治理只做 run 结束后的用量归因；嵌入用量由模型服务或渠道自计。

## 依赖

`lancedb` 与 `pyarrow` 是直接依赖（`pyproject.toml` + `uv.lock` 已同步）。缺任一包时选中 `lancedb` 的构造失败（`uv sync --frozen`）并按关闭降级；选项表里不反映安装状态。

## 配置键

`knowledge.source`、`knowledge.data_root`、`knowledge.vector_db`、`knowledge.embed_timeout`、`knowledge.search_limit`、`knowledge.search_chars`、`knowledge.search_timeout`。配置表是两级键（`[组]` + 名），键名不嵌套。`knowledge.source` 不进 `/config` 键菜单，由 `/knowledge` 管理；嵌入模型源与绑定归 `/provide` 与 `/model`。

## 接线点

- `runtime.build_agent(..., knowledge=…)` → `Agent(knowledge=…)`。
- `cli.state` 持有生命周期：启动构造、退出 `close()`；`close_knowledge()` 幂等。
- `/knowledge`：空闲时显示来源与索引路径，弹窗切换；运行中只显示状态。
- `/knowledge add <路径>`：交给当前来源：内置 `Knowledge.insert(path=…)`，外置 `KnowledgeHost.insert` → 插件 `insert`；确认一次，切块、嵌入与去重按来源各自的实现。
- 存储发现：`builtin.vector_db_ids` / `build_vector_db` 委托 `stores`；来源是 `~/.aaa/knowledge_stores/*.py` 与 `aaa.knowledge_stores` 入口点，项目级目录不参与。
- 信任：项目级 `.aaa/knowledge_engines` 随仓库信任，用户级不问信任；存储后端只有用户级。
- 依赖单向：`knowledge → config.paths`；`runtime`、`cli → knowledge`；不 import `miniviking`。
- 文档：`docs/extending/knowledge-engines.md`，`create-extension` 的参考表已登记。

## 验收对应

`tests/test_knowledge.py`：默认关闭与键分组、向量库选项含内置 lancedb、发现与隔离数据目录、检索条目转换与预算、引擎异常与超时降级、外置入库转发与失败转换、缺 `insert` 的引擎按关闭启动、内置索引按完整身份（渠道, 模型, 维度 + 身份哈希）无歧义隔离、缺配与不兼容协议拒绝、内置 LanceDB 离线构造、存储插件发现与类型校验（非 VectorDb 拒绝、未知 id 报错、内置路径走插件后端）、状态层降级、Agent 装配（说明块只出现一次、工具在列、检索仅在模型调用时发生）。
