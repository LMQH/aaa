# 四层模型治理与思考强度实施规格

状态：**已实施并通过离线回归、实际请求载荷与 PTY 验收（2026-12-07）；机制与不变量已沉淀至 `docs/model-governance-design.md` 及各模块 `DESIGN.md`，本规格留存用于审核与校对。**

关联：`docs/architecture.md`、`docs/commands.md`、`docs/memory.md`、`docs/delegation-design.md`、`src/aaa/model/DESIGN.md`、`src/aaa/config/DESIGN.md`、`src/aaa/runtime/DESIGN.md`、`src/aaa/memory/DESIGN.md`、`src/aaa/knowledge/DESIGN.md`、`src/aaa/usage/DESIGN.md`、`src/aaa/cli/DESIGN.md`。

## Problem Statement

当前 `aaa` 已具备多渠道预置（13 家平台与自定义端点）、模型能力字典、内置知识库、外置记忆引擎与 Agno 原生 `fallback_models` 装配点，但在模型治理与多任务消费上存在五类明确缺口：

1. **所有对话与后台任务硬绑同一主模型**：主对话、内置记忆（Agno `MemoryManager`）、外置记忆蒸馏（`miniviking` 默认继承）、会话标题生成与默认委派全部绑死主模型，无法按能力强弱分流，也无法让持久化委派资产与具体厂商模型解耦。
2. **嵌入模型配置割裂且分散在 `/config` 与插件中**：内置知识库在 `/config` 中平铺了 4 个独立连接键（`knowledge.embed_base_url` / `embed_model` / `embed_api_key_env` / `embed_dimensions`），与 `/provide` 的渠道与密钥体系割裂；`miniviking` 使用外部嵌入 API 时还要另填一套端点与密钥。
3. **Fallback 机制不可跨渠道编排且账本归因不完备**：现行 `Catalog.fallbacks` 仅按 `model.fallbacks` 自动抽取同渠道其余模型，无法按用户意愿跨渠道容灾；同时 `usage.db` 仅记录单 run 单渠道，尚无法精确归因跨渠道 fallback 与绑定至独立渠道的内置记忆用量。
4. **缺少受控的条目级思考强度配置**：`aaa` 对接的 11 种 Agno 协议类各有不同的原生思考参数，且部分兼容端点或模型代际对非默认思考档存在差异，缺少既“默认零注入”又可按条目精确配置的统一入口。
5. **配置控制面偏杂**：模型渠道（`/provide`）、模型切换（`/model`）、能力查看（`/models`）与大量模型/嵌入碎片键（`/config`）分散在多处，急需收口为一眼能背下来的单一管理入口。

## Solution

采用**四层单向模型治理架构**（模型源 → 模型清单表 → 模型角色 → 任务消费），在 Agno 原生装配点与 `aaa` 配置/CLI 层完成改造，不侵入 Agno 执行循环，保持 `aaa` 核心轻量：

- **核心宗旨一：档位管理与业务消费彻底解耦，并按种类强类型隔离**
  - 第 1 层（模型源）：`secret.yaml` 模型条目区分 `kind`（`chat` / `embedding`），同一渠道复用一套 `base_url` 与 `api_key`；外置插件内置的本地 GGUF 推理留在插件内自管，不拖重 `aaa` 本体。
  - 第 2 层（模型清单表）：按种类分表且严禁跨种类混用。首期开放 `chat`（固定三张表 `fast` / `default` / `deep`）与 `embedding`（单张表 `embedding`）；数据结构预留其他种类扩展，UI 不展示无消费端的空种类。每张表对用户仅表现为一条有序列表——首位有效即默认、失效按序顺延即候选；仅 `chat` 表的 `Agent` 角色在运行期将剩余项作为 Agno 原生 `fallback_models`，`embedding` 表运行期严禁跨模型 fallback。
  - 第 3 层（模型角色）：6 个固定模块角色，显式标注服务类型（`Agent` / `AI 服务`）与所需种类，绑定值二选一（绑所属种类的表，或直绑所属种类的具体模型）：
    - `[Agent · chat]`：`main`（主对话，默认 `default` 表）、`subagent`（委派默认，默认 `default` 表）；
    - `[AI 服务 · chat]`：`memory`（记忆抽取/蒸馏，默认 `fast` 表）、`tiny`（标题等一次性轻任务，默认 `fast` 表）；
    - `[AI 服务 · embedding]`：`knowledge_embed`（内置知识库向量化，默认 `embedding` 表）、`memory_embed`（外置记忆语义向量化，默认 `embedding` 表）。
  - 第 4 层（任务消费）：模块代码写死消费对应角色，用户零配置，解析链严格单向无旁路。

- **核心宗旨二：控制面收口为双顶层入口，精简 `/config`**
  - 接渠道配密钥 → **`/provide`**；
  - 切主模型、管清单表、管角色绑定、查/刷能力字典 → 全在 **`/model`**（无参及直切持久化更新 `main` 角色跨会话生效；`/model list` 管第 2 层表；`/model roles` 管第 3 层角色；`/model info`/`refresh` 取代原 `/models`，不保留 `/models` 兼容别名）；
  - 底层数值调优与无专属命令的设置 → **`/config`**（完全不出现清单表与角色绑定；在 P3 知识库切换切片同步移除旧的 4 个 `knowledge.embed_*` 模型连接键，在 P2 跨渠道与账本闭环切片同步移除旧 `model.fallbacks`）。

- **安全与工程收口**：
  - 账本归因严守「未知不猜」：按角色记录独立渠道（覆盖内置记忆独立渠道），主表跨渠道存在同名 `model_id` 时显式记未定价而非按主序猜，与跨渠道执行放进同一验收切片。
  - 保存前先在内存试构受影响消费端，失败绝不落盘；允许清空使用中/已绑定的 `deep` 表并安全退回 `default` 表（保证正常运行优先）；`/provide` 保存后按四层模型重新解析 `main` 角色而非硬拽回 `secret.yaml` 旧默认。
  - 外置记忆采用显式 opt-in 声明交付宿主模型凭据（绝不把 `**kwargs` 当同意），并对非 OpenAI 兼容协议做显式告警降级。
  - 思考强度独立切片推进，`default` 保持零注入，非默认档仅按有明确协议依据的映射表开放并验收实际发出的请求参数。

## User Stories

### 四层架构与双种类隔离

1. 作为接入多个平台的开发者，我希望在 `/provide` 下为同一渠道同时配置 `chat` 与 `embedding` 模型（嵌入模型附带维度），共用同一套地址与密钥，无需在环境变量和 `/config` 里重复配凭据。
2. 作为管理多厂商模型的用户，我希望在 `/model list` 中把 `chat` 模型按 `fast` / `default` / `deep` 三张有序表编排（表内首位为主模型、后续项为跨渠道容灾顺序），在 `embedding` 单表中配置向量模型，且系统严格阻止把嵌入模型选进对话表或把对话模型选进嵌入表。
3. 作为希望按模块灵活分流的用户，我希望在 `/model roles` 中清楚看到按 `[Agent · chat]`、`[AI 服务 · chat]`、`[AI 服务 · embedding]` 分组的 6 个角色，每个角色可以绑表（享受批量调表红利）或单独钉死具体模型。
4. 作为刚完成 `/provide` 初始化的新用户，我希望零配置开箱即用：未配 `default` 表时自动以 `secret.yaml` 的默认模型兜底，`fast` 表为空时自动回落 `default` 表，无需先填完所有表才能开始对话。

### 跨会话持久化切换与委派资产解耦

5. 作为日常高频切换主模型的用户，我希望执行 `/model deep` 或 `/model <渠道>/<模型>` 后立即生效且跨会话持久保持（再开新窗口默认就是刚切的目标），同时绝不篡改 `default` 表清单、绝不连坐 `subagent` / `memory` / `tiny` 角色；而命令行 `--model` 仍只影响当次进程、不写盘。
6. 作为复用持久化委派定义（Agent / Team / Workflow）的用户，我希望委派定义里的 `model` 字段可以直接写表名（`fast` / `default` / `deep`）或具体 `chat` 模型；升级某张表后历史委派资产自动受益。
7. 作为将 `deep` 留作专项重推理的用户，我希望 `deep` 默认无任何角色绑定；当我主动新请求未配置的 `deep`（如 `/model deep`、`--model deep` 或派发引用空 `deep` 的委派）时系统明确报错拒绝，不静默降级；但当我在 `/model list` 中主动清空正在使用的 `deep` 表时，系统允许清空并将受影响角色安全退回 `default` 表以保证正常运行。

### 嵌入消费与插件轻量边界

8. 作为开启内置知识库的用户，我希望只要在 `/model list` 的 `embedding` 表里配好嵌入模型，内置知识库即可直接消费 `knowledge_embed` 角色，不再需要在 `/config` 里手填 `knowledge.embed_base_url` 等 4 个碎片键；且运行期绝不因单次失败自动跨模型 fallback 污染向量空间。
9. 作为使用 `miniviking` 外置记忆插件的用户，我希望既可以继续零外部 API 成本使用插件自带的本地 GGUF 嵌入（保持 `aaa` 本体轻量不引入重依赖），也可以显式开启继承，让 `miniviking` 直接复用宿主 `memory` 与 `memory_embed` 角色配置的外部模型，且 `miniviking` 自身显式独立配置始终优先。
10. 作为安装第三方外置记忆插件的用户，我希望宿主绝不会仅因为插件工厂带了 `**kwargs` 就把我的主渠道 `api_key` 泄露给插件；只有显式声明 opt-in 的插件才按需接收宿主模型凭据。

### 精确计费、安全保存与受控思考强度

11. 作为核对 `/usage` 账本的用户，我希望单轮触发跨渠道 fallback 或内置记忆使用独立渠道时，账本严格按真实渠道计价；当同一表内跨渠道出现同名 `model_id` 导致无法区分实际响应渠道时，账本宁可记未定价也绝不按主渠道乱猜。
12. 作为修改槽位表、角色绑定或通过 `/provide` 编辑渠道的用户，我希望保存前先校验受影响消费端能否正常装配，失败时绝不留下「磁盘已写新配置、内存仍跑旧模型却提示成功」的分裂状态；修改空 `fast` 所依赖的 `default` 表时也能正确触发重建。
13. 作为需要为特定模型微调思考深度的用户，我希望为清单中单条模型或临时直切模型配置统一思考档位（默认 `default` 零注入），已开放协议按原生参数准确下发，兼容端点给出清晰提示不作虚假承诺。

## Implementation Decisions

### 1. 第 1 层：模型源扩展与轻量边界（`model/provider.py`、`config/loader.py`、`model/catalog.py`）

- **`ChannelModel` 扩展（向后兼容 `secret.yaml` v2）**：
  ```python
  MODEL_KIND_CHAT = "chat"
  MODEL_KIND_EMBEDDING = "embedding"
  MODEL_KINDS = (MODEL_KIND_CHAT, MODEL_KIND_EMBEDDING)

  @dataclass(frozen=True)
  class ChannelModel:
      id: str
      context_window: int
      api: Optional[str] = None
      max_tokens: Optional[int] = None
      cost: Optional[Cost] = None
      vision: Optional[bool] = None
      max_images: Optional[int] = None
      kind: str = MODEL_KIND_CHAT            # 缺省视为 chat，老 secret.yaml 零感知兼容
      dimensions: Optional[int] = None       # 仅 kind == "embedding" 有效
  ```
- **`secret.yaml` 读写规则（`config/loader.py`）**：
  - 模型条目 `kind` 缺失时归一为 `"chat"`；非法 `kind` 拒绝加载并抛 `ConfigError`。
  - `kind == "embedding"` 时允许声明正整数 `dimensions`（可选；内置知识库装配时若未声明则明确报错要求补齐维度）；`kind == "chat"` 时忽略 `dimensions`。
  - `secret.yaml` 中的 `default: {provider, model}` 必须指向 `kind == "chat"` 模型，仅作首次初始化与空 `default` 表的零感兜底。
- **`Catalog` 类型过滤入口**：
  - `Catalog.refs(kind: Optional[str] = None)`、`Catalog.scope(patterns, kind=MODEL_KIND_CHAT)`、`Catalog.resolve(text, pool=None, *, kind=None)` 支持按模型种类严格过滤。
  - `Catalog.dimensions(provider, model_id) -> Optional[int]` 返回嵌入模型声明的维度。
  - `Catalog.build_entry(entry: TableEntry) -> Model` 为统一模型构造入口；旧 `Catalog.fallbacks(provider, model_id)` 保留至 P1 过渡结束，在 **P2 与跨渠道账本归因同步移除**。
- **插件轻量边界**：`aaa` 本体不引入 `llama-cpp-python`、`huggingface_hub`、`sqlite-vec` 或本地 GGUF 推理代码，`miniviking` 的本地 GGUF 继续完全归属插件自管。

### 2. 第 2 层与第 3 层：清单表、角色定义与单向解析器（`model/governance.py`）

新增 `src/aaa/model/governance.py`（保持 `model` 层不 import `config` / `runtime` / `cli`）：

- **固定枚举与服务类型**：
  ```python
  CHAT_TABLE_FAST = "fast"
  CHAT_TABLE_DEFAULT = "default"
  CHAT_TABLE_DEEP = "deep"
  CHAT_TABLES = (CHAT_TABLE_FAST, CHAT_TABLE_DEFAULT, CHAT_TABLE_DEEP)

  EMBED_TABLE_DEFAULT = "embedding"
  EMBED_TABLES = (EMBED_TABLE_DEFAULT,)

  SERVICE_AGENT = "agent"
  SERVICE_AI = "ai_service"

  THINKING_DEFAULT = "default"
  THINKING_LEVELS = (
      "default", "off", "minimal", "low", "medium", "high", "xhigh", "max"
  )
  ```
- **固定角色规格表（第 3 层元数据）**：
  ```python
  @dataclass(frozen=True)
  class RoleSpec:
      id: str
      label: str
      service_type: str        # SERVICE_AGENT | SERVICE_AI
      kind: str                # MODEL_KIND_CHAT | MODEL_KIND_EMBEDDING
      default_table: str       # 默认绑定的第 2 层表名
      apply: str               # "runtime" | "immediate" | "restart"

  ROLE_SPECS: Tuple[RoleSpec, ...] = (
      RoleSpec("main",            "主对话",         SERVICE_AGENT, MODEL_KIND_CHAT,      "default",   "runtime"),
      RoleSpec("subagent",        "委派默认",       SERVICE_AGENT, MODEL_KIND_CHAT,      "default",   "immediate"),
      RoleSpec("memory",          "记忆抽取/蒸馏",  SERVICE_AI,    MODEL_KIND_CHAT,      "fast",      "runtime"),  # 外置记忆需 restart，运行时由宿主按当前引擎细分提示
      RoleSpec("tiny",            "标题等轻任务",   SERVICE_AI,    MODEL_KIND_CHAT,      "fast",      "immediate"),
      RoleSpec("knowledge_embed", "知识库向量化",   SERVICE_AI,    MODEL_KIND_EMBEDDING, "embedding", "restart"),
      RoleSpec("memory_embed",    "记忆向量化",     SERVICE_AI,    MODEL_KIND_EMBEDDING, "embedding", "restart"),
  )
  ```
- **核心不可变数据结构**：
  ```python
  @dataclass(frozen=True)
  class TableEntry:
      provider: str
      model_id: str
      thinking: str = THINKING_DEFAULT       # 仅 chat 种类生效，embedding 恒为 default

      @property
      def ref(self) -> ModelRef:
          return ModelRef(self.provider, self.model_id)

  @dataclass(frozen=True)
  class ModelTable:
      name: str                              # fast / default / deep / embedding
      kind: str                              # chat | embedding（预留未来 image/speech 等）
      entries: Tuple[TableEntry, ...] = ()

  @dataclass(frozen=True)
  class RoleBinding:
      # 二选一：table 非空表示绑第 2 层表；direct 非空表示直绑具体模型条目。
      table: Optional[str] = None
      direct: Optional[TableEntry] = None

  @dataclass(frozen=True)
  class ModelGovernance:
      tables: Mapping[str, ModelTable]       # 键为表名（首期 fast/default/deep/embedding）
      roles: Mapping[str, RoleBinding]       # 键为 6 个固定 RoleSpec.id

  @dataclass(frozen=True)
  class ResolvedTarget:
      role_id: Optional[str]
      kind: str
      service_type: str
      requested_table: Optional[str]         # 角色所绑表名（直绑为 None）
      effective_table: Optional[str]         # 实际命中表名（如 fast 回落 default 时为 "default"）
      primary: TableEntry
      fallbacks: Tuple[TableEntry, ...]      # 仅 Agent + chat + 绑表时非空；AI 服务与 embedding 恒为空 ()
      warnings: Tuple[str, ...] = ()

  class ModelTargetUnavailableError(ValueError):
      """目标表或角色无可用模型（如主动请求空 deep、或知识库未配 embedding）；消息直接面向用户。"""
  ```
- **单向解析与失效回落规则**：
  1. **种类强校验**：表内条目或角色直绑条目在 `Catalog` 中不存在、或 `ChannelModel.kind` 与表/角色要求不一致 → 跳过该条目并记入 `warnings`（直绑失效则按该角色的默认表规则回落并告警）。
  2. **表内去重**：按 `(provider, model_id)` 顺序去重，保留首次出现并记告警。
  3. **空表/全失效分表回落**：
     - `default`（chat）：兜底回落至 `secret.yaml` 的默认 `chat` 模型（若仍无有效模型，按既有退出码 2 报错）；
     - `fast`（chat）：自动回落至解析后的 `default` 表（`effective_table = "default"`）；若用户从未配过 `fast` 则静默回落，若曾配过但全部失效则附带告警；
     - `deep`（chat）：**主动请求时绝不静默降级**，抛出 `ModelTargetUnavailableError("档位表 deep 未配置有效模型，请运行 /model list 配置。")`；
     - `embedding`（embedding）：整表为空时不造假默认，抛出 `ModelTargetUnavailableError("未配置有效嵌入模型，请先经 /provide 接入嵌入模型并在 /model list 中配置 embedding 表。")`（内置知识库捕获后按既有契约降级关闭并提示；`miniviking` 可继续用自身本地 GGUF）。
  4. **服务类型与种类决定 Fallback 装配**：
     - `Agent` + `chat` + 绑表：`fallbacks` 为表内除首位外的全部有效条目；
     - `AI 服务`（`memory`、`tiny`）与 `embedding`（`knowledge_embed`、`memory_embed`）：`fallbacks` **恒为空 `()`**——运行期只消费首位有效模型，不自建应用层重试循环，**严禁 `embedding` 跨模型 fallback**；
     - 角色直绑具体模型：`fallbacks` 恒为空 `()`。
  5. **主备能力差与跨渠道同名审计（`audit_target(resolved, catalog)`）**：
     - 主模型 `vision is True` 而候选 `vision is not True` → 告警；
     - 候选 `context_window < primary_window` → 告警；
     - `[primary, *fallbacks]` 中两个不同渠道含相同 `model_id` → 告警「跨渠道存在同名模型 `<model_id>`，降级触发时账本将按未知渠道记为未定价」；
     - 审计只产出可见告警，绝不阉割主模型的 `vision` 或 `context_window`。

### 3. 配置持久化与 `/config` 裁剪（`config/settings.py`、`config/DESIGN.md`）

- **落盘位置**：继续维持 `secret.yaml`（凭据与渠道模型源）与 `config.toml`（治理与运行调优）两分，不新建文件。`config.toml` 新增两个结构化顶层节：
  ```toml
  # 第 2 层：模型清单表（仅写非空表；thinking 为 default 时省略）
  [[model_tables.fast]]
  provider = "deepseek"
  model = "deepseek-flash"
  thinking = "off"

  [[model_tables.fast]]
  provider = "glm"
  model = "glm-5.3-flash"

  [[model_tables.default]]
  provider = "gemini"
  model = "gemini-4-neon"

  [[model_tables.default]]
  provider = "openai"
  model = "gpt-6-terra"

  [[model_tables.deep]]
  provider = "openai"
  model = "gpt-6.2-sol"
  thinking = "high"

  [[model_tables.deep]]
  provider = "glm"
  model = "glm-5.4"
  thinking = "xhigh"

  [[model_tables.embedding]]
  provider = "siliconflow"
  model = "BAAI/bge-m3"

  # 第 3 层：模型角色绑定（字符串 = 绑表；内联表 = 直绑具体模型）
  [model_roles]
  main = "default"
  subagent = "default"
  memory = "fast"
  tiny = "fast"
  knowledge_embed = "embedding"
  memory_embed = "embedding"
  # 直绑具体模型示例：
  # main = { provider = "openai", model = "gpt-6.2-sol", thinking = "high" }
  ```
- **严格容错与校验**：
  - `load_settings()` 解析 `[model_tables]` 与 `[model_roles]`：未知表名、未知角色名、非法 `thinking` 值、缺字段条目或跨种类绑定表名（如把 `knowledge_embed` 绑到 `fast`）均拒绝采用、回落默认并记入 `Settings.warnings`，不阻断启动。
  - `Settings` 提供专用读写接口：`governance() -> ModelGovernance`、`with_governance(gov) -> Settings`（用于保存前预检试构）、原子写回 `save(settings)`。
- **控制面裁剪（单一入口纪律）**：
  - `[model_tables]` 与 `[model_roles]` **不进 `KEYS` 键表、不进 `/config` 菜单**，由 `/model` 家族独占管理。
  - **直接删除 4 个旧嵌入连接键（与 P3 知识库切换同片完成）**：在 P3 同步将 `knowledge.embed_base_url`、`knowledge.embed_model`、`knowledge.embed_api_key_env`、`knowledge.embed_dimensions` 从 `KEYS` 移除（保留 `knowledge.embed_timeout` 纯数值阈值）；不做旧配置转换、不接回旧索引。
  - **旧 `model.fallbacks` 键**：P1 阶段暂保留不破坏现有运行路径；在 **P2 跨渠道执行与账本归因闭环时一并移除**。

### 4. 跨渠道 Fallback 与独立角色的 `usage.db` 精确归因（`cli/run.py`、`usage/ledger.py`）

严守 [src/aaa/usage/DESIGN.md](file:///Users/lmqhx/code_space/aaa/src/aaa/usage/DESIGN.md#L25-L26)「未知不猜」不变量，**与跨渠道 fallback 放在同一验收切片（P2）**：

- **写入侧（`cli/run.py`）**：`stream_run`（正常轮次）与 `stream_continue`（`/edit`、`/redo`）共用同一份归因元数据构造逻辑，每次发起执行时写入三项紧凑元数据：
  1. `"channel": main_primary.provider`；
  2. `"role_channels": {"model": main_primary.provider, "memory_model": memory_primary.provider}`（仅当内置记忆启用时写入 `memory_model`，按 Agno `metrics["details"]` 的 `model_type` 分角色精准归属渠道）；
  3. `"model_channels": {model_id: provider | None, ...}`：扫描本次主 Agent 装配的 `[main_primary, *main_fallbacks]`——
     - 若某个 `model_id` 在主备列表中**仅对应唯一一个渠道**，写入 `model_channels[model_id] = provider`；
     - 若**两个不同渠道出现完全相同的 `model_id`**，显式写入 `model_channels[model_id] = None`（标记为渠道歧义，禁止按主序猜！）。
- **读取侧（`usage/ledger.py`）**：解析 `metrics["details"]` 中每条 `(model_type, model_id)` 事件时按以下确定顺序解析渠道：
  1. 若 `model_type` 为非主对话独立角色（如 `memory_model`）且命中 `role_channels` → 取 `role_channels[model_type]`；
  2. 否则（主对话 `model` / `model:2` 等）：若 `model_id` 在 `model_channels` 键中：
     - 值为具体渠道名 → 用该渠道计价；
     - 值为 `None`（跨渠道同名歧义）→ **渠道为 `None`，金额记 `None`（未定价并计入未定价计数），绝不回落主渠道猜测**；
  3. 缺少归因元数据（来源不明）→ 按「未知不猜」记未定价，不为旧账本补归因。
- **不变承诺**：不改 `usage.db` 表结构，不回写历史已入账金额。

### 5. 六个角色的消费端接线契约

#### 5.1 `main` 与 `memory`（内置）（`runtime/agent.py`）
- `build_agent` 接收已解析的 `main_target: ResolvedTarget`（含 `primary` 与 `fallbacks`）与可选 `memory_target: Optional[ResolvedTarget]`（仅内置记忆开启时使用，取 `memory_target.primary`）。
- 主 Agent：`model = catalog.build_entry(main_target.primary)`，`fallback_models = [catalog.build_entry(e) for e in main_target.fallbacks] or None`。
- 内置记忆：`MemoryManager(model=catalog.build_entry(memory_target.primary), ...)`，只用首位有效主模型，不自建重试循环。
- `Compaction` 阈值与工具 `vision` 能力始终按 `main_target.primary` 装配。

#### 5.2 `tiny`（`sessions/query.py`）
- 会话标题生成接收按 `tiny` 角色解析出的 `ResolvedTarget.primary`，经 `catalog.title_model(primary.provider, primary.model_id)` 构造（固定 `thinking="default"`、无重试、失败仍静默降级为首句截断）。

#### 5.3 `subagent`（`runtime/delegation.py`）
- 委派定义缺省 `model` → 按第 3 层 `subagent` 角色解析（享受其所绑表的 `fallback_models` 与条目思考档）。
- 委派定义显式填写 `model`：
  - 若小写命中 `CHAT_TABLES`（`fast` / `default` / `deep`）→ 解析对应 `chat` 表并获得其 `primary` + `fallbacks` + 思考档（引用空 `deep` 在注册与派发期均明确抛 `ValueError` 拒绝）；
  - 否则经 `catalog.resolve(text, delegation_models, kind=MODEL_KIND_CHAT)` 解析具体 `chat` 模型（拒绝 `embedding` 模型；`thinking="default"`，无 fallback）。
- `list_delegations` 返回 `tables`（列出 `fast` / `default` / `deep` 的可用态、主模型、备选数与思考档，空 `deep` 明确标 `available: False`）与 `models`（`enabled_models` 过滤后的 `chat` 模型），并在委派工具说明中引导主 Agent 优先填写表名以解耦持久化委派资产。

#### 5.4 `knowledge_embed`（`knowledge/builtin.py`）
- `open_builtin(settings, *, embed_target: Optional[EmbedModelConfig] = None)`（由 `cli/state.py` 解析 `knowledge_embed` 角色传入，保持 `knowledge → config.paths` 单向依赖、不反向 import `model`）：
  - 若 `embed_target` 为 `None`（未配 `embedding` 表或角色无效）→ 抛 `KnowledgeEngineError`，宿主按既有契约以关闭状态启动并提示先配 `/provide` 与 `/model list`；
  - 若 `embed_target.dimensions` 缺失 → 抛 `KnowledgeEngineError` 提示在 `/provide` 中补齐该嵌入模型维度；
  - 校验协议兼容：内置 `OpenAILikeEmbedder` 要求 OpenAI 兼容 `/v1/embeddings` 端点（不支持原生 `anthropic` / `gemini` 协议时直接抛 `KnowledgeEngineError` 明示，不发错请求）；
  - 索引目录升级为 `<data_root>/builtin/<slug(provider)>-<slug(model_id)>-<dimensions>/<store_id>/`（按渠道 + 模型 + 维度隔离，避免不同渠道同名同维模型换绑后读错索引）；重启生效，旧索引不迁移也不自动删除，绝不跨模型 fallback。

#### 5.5 `memory` 与 `memory_embed`（外置记忆显式 Opt-In 契约，`memory/protocol.py`、`memory/registry.py`、`src/miniviking/`）
- **凭据安全红线（显式 Opt-In，绝不把 `**kwargs` 当同意）**：
  - 在 `src/aaa/memory/protocol.py` 新增两个纯数据冻结值对象（不引入 `model` 或 Agno 依赖，维持 `memory → config.paths` 单向依赖）：
    ```python
    @dataclass(frozen=True)
    class HostChatModel:
        provider: str
        model_id: str
        api: str
        base_url: str
        api_key: str

    @dataclass(frozen=True)
    class HostEmbedModel:
        provider: str
        model_id: str
        api: str
        base_url: str
        api_key: str
        dimensions: Optional[int] = None

    @dataclass(frozen=True)
    class HostModels:
        chat: Optional[HostChatModel] = None      # 来自第 3 层 memory 角色首位主模型
        embed: Optional[HostEmbedModel] = None    # 来自第 3 层 memory_embed 角色首位主模型
    ```
  - **显式 Opt-In 规则**：`memory/registry.py` 的 `get_engine(engine_id, data_root, extra_dir=None, *, host_models: Optional[HostModels] = None)` 仅在满足**双重显式条件**时才传入 `host_models`：
    1. 插件工厂对象显式声明 `getattr(factory, "accepts_host_models", False) is True`（或模块显式导出 `ACCEPTS_HOST_MODELS = True`）；
    2. 工厂函数签名显式声明具名关键字参数 `host_models`（**明确排除仅靠 `**kwargs` 匹配的工厂**）。
    未同时满足上述两条件的所有第三方插件，宿主一律仍只调用单参 `factory(data_dir)`，不交付任何渠道凭据，完全维持 [src/aaa/memory/DESIGN.md](file:///Users/lmqhx/code_space/aaa/src/aaa/memory/DESIGN.md#L10-L14) 的安全契约。
- **`miniviking` 接入规则**：
  - `miniviking.aaa_adapter.ENGINE` 显式标记 `accepts_host_models = True` 并接受可选 `host_models: Optional[HostModels] = None`。
  - **蒸馏对话模型优先级**：`llm.inherit = false`（显式独立配置）最高优先 → `llm.inherit = true` 时消费 `host_models.chat` → 未传入时兼容兜底读 `secret.yaml` 默认模型。
  - **嵌入模型优先级**：`miniviking` 的 `embedding.provider` 支持三态：
    - `"local"`（默认，零 API 成本）：继续使用插件自管的本地 GGUF（`LocalBGE`），通过 `/memory embedding install` 安装；
    - `"host"`：消费 `host_models.embed`（经 `ApiBGE` 调用宿主 `memory_embed` 角色提供的 OpenAI 兼容 `/v1/embeddings`）；
    - `"api"`：使用 `miniviking` 自身独立配置的 `base_url` / `model` / `api_key`。
  - **协议兼容性显式校验**：`miniviking` 的 `OpenAIChat` 与 `ApiBGE` 仅支持 OpenAI 兼容 HTTP 协议（`openai`、`openai-completions`、`deepseek`、`moonshot`、`dashscope`、`minimax`、`openrouter`、`siliconflow`、`glm`）。当 `host_models.chat` 或 `host_models.embed` 来自不兼容协议（如原生 `anthropic`、`gemini`）时，明确记录面向用户的中文告警并安全降级（蒸馏退化为机械摘要；嵌入退化为关键词检索并提示改绑 OpenAI 兼容渠道或切回 `local`），不拿原生协议 Key 去打 OpenAI SDK 报晦涩错误。

### 6. 受控的条目级思考强度（独立切片 P4，`model/provider.py`）

- **零注入铁律**：`thinking == "default"` 时**不向 Agno 传任何思考参数**，与现行行为逐字节一致。
- **按证据分级的协议映射矩阵**（拒绝在 P1 盲目全量承诺，独立在 P4 实施并验收实际请求载荷）：
  - **A 类（官方文档与 Agno 3.1.12 源码明确支持）**：
    - `openai`（`OpenAIChat`）：`off`→`reasoning_effort="none"`，`minimal..max` 同名直传；
    - `deepseek`（`DeepSeek`）：`off`→`use_thinking=False`，`minimal..max`→`use_thinking=True` + `reasoning_effort`；
    - `anthropic`（`Claude`）：`off`→`thinking={"type": "disabled"}`，`minimal..max`→`thinking={"type": "enabled", "budget_tokens": <按档位预算>}`（复用 Agno 3.1.12 内置 `route_thinking_budget_to_adaptive` 兼容新旧模型，并校验 `max_tokens > budget_tokens`；命中 `NON_THINKING_MODELS` 时告警并回退零注入）；
    - `dashscope`（`DashScope`）：`off`→`enable_thinking=False`，`minimal..max`→`enable_thinking=True` + `thinking_budget`；
    - `moonshot`（`MoonShot`）：纯开关协议，`off`→`use_thinking=False`，`minimal..max`→`use_thinking=True`（附「纯开关协议已映射为开启」提示）；
    - `gemini`（`Gemini`）：按模型代际区分——`gemini-2.5*` 走 `thinking_budget`（`off`→`0`，`minimal..max` 映射预设预算），`gemini-3*`/`gemini-4*` 走 `thinking_level`（`minimal/low`→`"low"`，`medium`→`"medium"`，`high/xhigh/max`→`"high"`，超出原生档附降级说明）；无法识别代际的 Gemini 模型对非默认档明确提示不支持并保持零注入。
  - **B 类（通用兼容与聚合端点：`openai-completions`、`openrouter`、`siliconflow`、`minimax`、`glm`）**：
    - 不承诺远端任意模型必然接受全部 8 档；仅当用户显式配置非默认档时透传 `reasoning_effort`（`off`→`"none"`，其余同名；`glm` 的 `off` 同步在 `extra_body` 显式设 `thinking={"type": "disabled"}`），并在 `/model list` 与 `/model` 选档界面显式提示「兼容端点对档位的支持取决于具体模型，若端点返回 400 请调回 `default`」。
- 提供纯查询函数 `describe_thinking_support(api, model_id, thinking) -> Tuple[dict, Optional[str]]`，同时服务于构造期映射与 CLI 实时提示。

### 7. 保存闭合语义与状态转换（`cli/state.py`）

彻底闭合审查指出的四处状态边界：

1. **保存前原子预检（Validate-Before-Save）**：
   - 任何 `/model`、`/model list`、`/model roles` 变更均先构造候选 `new_governance` 与临时 `Settings` 副本，在内存中计算受影响消费端并试构新执行体（若涉及 `runtime` 重建）；
   - 试构抛异常时，**绝不写入 `config.toml`、不替换内存 `state.agent` / `state.settings`**，直接向用户报告失败原因。
2. **按「实际生效解析结果」判断重建范围**：
   - 比较变更前后 `resolve_role("main", ...)` 与（内置记忆开启时的）`resolve_role("memory", ...)` 的完整结果 `(effective_table, primary, fallbacks)`：
     - 即使当前 `main` 绑着空 `fast`（实际回落 `default`），当用户修改 `default` 表导致解析结果变化时，同样命中对比并当场重建主 Agent；
   - 按各角色声明明确回报用户生效时机：
     - `main` 或内置 `memory` 变化 → 当场重建并提示「已生效」；
     - `tiny` / `subagent` 变化 → 提示「下次调用生效」；
     - 外置 `memory` / `knowledge_embed` / `memory_embed` 变化 → 提示「下次启动生效」（不重建进程内已有外置记忆或知识库实例）。
3. **清空使用中/已绑定的 `deep` 表（保证正常运行优先）**：
   - 允许在 `/model list` 中清空 `deep` 表；
   - 预检发现任意 `chat` 角色（`main`、`subagent`、`memory`、`tiny`）当前绑在 `deep` 上时，自动将这些角色绑定安全退回 `"default"` 表，完成试构后原子写回 `config.toml`，并明确列出已自动退回 `default` 的角色清单。
4. **`/provide` 保存顺序与删渠道失效处理**：
   - 修正 [src/aaa/cli/state.py](file:///Users/lmqhx/code_space/aaa/src/aaa/cli/state.py#L486-L491) 与 `/provide` 写盘顺序：**先基于候选配置构造新 `Catalog`、解析 `main` 角色并试构受影响执行体，全部通过后再原子写盘 `secret.yaml`（若触发角色回退同步原子写 `config.toml`）**；试构失败绝不改写现有配置。
   - `/provide` 保存后不再无脑切回 `secret.yaml` 的 `default`——原 `main` 绑定仍有效则纹丝不动；若删渠道/模型导致正在使用或已绑定的 `deep` 表全部失效，按与清空 `deep` 一致的“保证正常运行优先”规则，将指向 `deep` 的角色自动退回 `default` 表并落盘明示；其余单条失效按候选顺延或兜底回落 `default` 表并打印告警。

### 8. CLI 双顶层入口与交互契约（`cli/commands/`、`cli/args.py`、`cli/ui.py`、`cli/completer.py`）

- **`/provide`（第 1 层：模型源）**：
  - 沿用既有向导流程，新增两步轻量提示：为渠道模型标注种类（默认 `chat`，可选 `embedding`）；标记为 `embedding` 时采集 `dimensions`（正整数，如 `512` / `1024` / `1536`）。
- **`/model` 家族（第 2 + 3 层统一总入口）**：
  - **`/model`**（无参）：弹交互主菜单——顶部列三张 `chat` 表（标注主模型、备选数、思考档；未配 `deep` 标「未配置」），中部列 `enabled_models` 过滤后的 `chat` 具体模型，底部附两项管理快捷入口（`管理清单表 (/model list)`、`管理角色绑定 (/model roles)`）。选中表一步生效；选中具体模型进入第二步选思考档（默认预选 `default` 回车直过，按 `Esc` 返回）；**切换成功即持久化更新 `main` 角色到 `config.toml`**（新开窗口默认沿用），不改动 `default` 表。
  - **`/model fast|default|deep`**、**`/model <渠道>/<模型>`**、**`/model next|prev`**：直达持久化更新 `main` 角色（空 `deep` 明确报错拒绝；参数为保留子命令词时优先走子命令，同名裸模型加渠道前缀即可）。
  - **`/model list [show]`**（第 2 层）：按种类分组展示 `chat`（`fast` / `default` / `deep`）与 `embedding`（`embedding`）四张表。进入单表支持查看有序清单与能力差/同名告警、添加模型（按表种类过滤可选模型，`chat` 表紧接着选条目思考档并显示协议支持提示）、调整顺序（设为默认/上移/下移）、改思考档、删除条目、清空表（清空在用 `deep` 自动退回 `default`）。
  - **`/model roles [show]`**（第 3 层）：按 `[Agent · chat]`、`[AI 服务 · chat]`、`[AI 服务 · embedding]` 三组展示 6 个角色当前绑定与实际解析结果（`memory_embed` 同步标出外置插件当前是「跟随宿主」还是「本地 GGUF / 独立自管」）。选中任一角色可二选一改绑「所属种类的表」或「所属种类的具体模型」（具体 `chat` 模型顺选思考档）。
  - **`/model info`** / **`/model refresh`**：取代原 `/models` 与 `/models refresh`（不保留 `/models` 兼容别名）。
  - 运行、审批或停止期间执行 `/model` 写操作（切换、编辑表、改角色）一律拒绝；只读命令（`/model list show`、`/model roles show`、`/model info`）允许空闲与运行期查看。
- **启动参数 `-m` / `--model`**：
  - 始终为**当次进程覆盖、不写入 `config.toml`**；
  - 优先识别 `chat` 表名（`fast` / `default` / `deep`；空 `deep` 报错并以退出码 2 退出，非交互 `--mode json` 先发 `error` 事件）；
  - 否则先按完整 `Catalog.resolve(..., kind=MODEL_KIND_CHAT)` 匹配具体模型（防止含冒号的模型 ID 如 `ollama/qwen3:32b` 被误切），未命中且尾部冒号后缀属于 `THINKING_LEVELS` 时拆分思考档再解析。
- **状态条与补全**：
  - 状态条模型段：当 `main` 绑表时展示紧凑表前缀与主模型（如 `default:gemini-4-neon`、`deep:gpt-6.2-sol(high)`，思考档为 `default` 省括号）；当 `main` 直绑具体模型时展示模型名（非 `default` 思考档附简标）。
  - 补全菜单：`/model ` 依次提示 `fast` / `default` / `deep`、`list` / `roles` / `info` / `refresh`、以及可切换 `chat` 模型。

## Testing Decisions

沿用离线回归与最小充分行为原则，覆盖外部契约、边界、失败语义与真实请求载荷，收敛在 **2 条接缝**：

1. **单元与集成接缝（离线假模型 + 临时 HOME + 隔离 SQLite）**
   - **第 1–3 层内核与种类强约束**：`secret.yaml` 老配置缺 `kind` 兼容为 `chat`、`embedding` 附 `dimensions`；`chat` 表/角色拒收 `embedding` 模型、`embedding` 表/角色拒收 `chat` 模型；单条失效顺延告警、`fast` 空表回落 `default`、主动请求空 `deep` 显式报错、`embedding` 表绝不产出 `fallbacks`；主备 `vision` / 窗口差告警不阉割主模型。
   - **跨渠道执行与账本归因（同切片验收）**：
     - 跨渠道 fallback 成功触发后 `usage.db` 按实际备用渠道单价精确计费；
     - **同名不同价场景**：主备分属不同渠道但 `model_id` 完全相同，触发 fallback 后账本按「未知不猜」记 `channel=None` / `cost_total=None` 并计入未定价计数，绝不按主渠道错计；
     - **记忆独立渠道场景**：主对话走渠道 A、内置 `MemoryManager` 经 `memory` 角色走渠道 B，同轮 `metrics["details"]` 的 `model` 与 `memory_model` 分别按渠道 A 与渠道 B 精确计费；
     - 旧 run 无 `role_channels` / `model_channels` 时兼容回落 `metadata["channel"]`。
   - **消费端与安全边界**：
     - 委派 `list_delegations` 暴露可用/不可用表与 `chat` 模型，`register_delegation` / `delegate_task` 解析表名与具体模型并拒收 `embedding` 与空 `deep`；
     - 内置知识库消费 `knowledge_embed` 角色、缺维度/不兼容原生协议明确降级关闭、旧 4 个 `knowledge.embed_*` 键已从 `KEYS` 移除；
     - 外置记忆凭据安全：仅单参工厂与仅带 `**kwargs` 未声明 `accepts_host_models` 的工厂**绝不收到 `host_models`**；`miniviking` 覆盖 `local` / `host` / `api` 三态、显式配置最高优先、以及绑到原生 `anthropic` / `gemini` 时的清晰告警降级。
   - **思考强度实际请求载荷验证**：断言 `default` 零注入；通过 Agno 各模型类请求参数构建接口（如 `get_request_params()`）验证 `openai` / `deepseek` / `anthropic` / `dashscope` / `moonshot` / `gemini`（2.5 vs 3.x/4.x 代际分流）与 `openai-completions`/`glm` 实际发出的请求体字段与降级提示。
   - **保存闭合与 CLI 控制面**：验证保存前试构失败绝不落盘、修改空 `fast` 实际依赖的 `default` 表触发重建、清空在用/已绑定 `deep` 自动安全退回 `default`、`/provide` 保存后不硬拽回 `secret.yaml` 默认、`/model` 持久更新 `main` 跨重启生效、`--model` 单次不落盘、`/config` 中零表与角色项。

2. **真实终端 PTY 接缝（复用 `tests/pty_cases.py`）**
   - 新增一条聚焦主路径的 PTY 用例：`/provide` 新增带 `embedding` 模型条目 → `/model list` 编排 `fast`/`deep`/`embedding` 表 → `/model roles` 查看三组 6 角色并验证 `/config` 无冗余项 → `/model` 切至 `deep` 并核验状态条与重启后持久保持 → `/model` 选具体模型走第二步选思考档 → `/model list` 清空在用 `deep` 验证自动安全退回 `default` 不中断会话 → `--model fast` 验证单次覆盖不改持久配置。

## Out of Scope

- **在 `aaa` 核心内建本地 GGUF 推理引擎**：`llama-cpp-python` 本地推理保持归属 `miniviking` 插件自管，保持 `aaa` 本体轻量；未来有全系统离线本地嵌入强需求时另立专项。
- **开放自定义第四张及以上 `chat` 档位表或展示无消费端空种类（`image`/`speech`/`dictation`）**：首期仅开放 `chat` 三表与 `embedding` 单表，数据结构预留扩展。
- **独立的 `/slots`、`/roles`、`/thinking` 顶层命令**：全部收口至 `/model` 子命令家族，顶层仅保留 `/provide` 与 `/model`。
- **上下文压缩摘要独立绑角色**：首期 `Compaction` 沿用主 Agent 模型。
- **非 `Agent` 角色（`memory`/`tiny`/`knowledge_embed`/`memory_embed`）自建应用层模型重试循环**：守住不自建执行路径红线；`embedding` 严禁运行期跨模型 fallback。
- **旧 `knowledge.embed_{base_url,model,api_key_env,dimensions}` 的向后兼容保留**：项目尚未对外发版，直接删除不背历史包袱。
- **将历史非模型 `/config` 键（如 `memory.source`、`knowledge.source`）一并重构**：本次仅收窄模型与嵌入连接控制面，不无授权扩面。

## 实施切片与验收顺序

按风险从低到高拆为 **6 个可独立验证的垂直切片**，确保每片闭环、绝不出现「先放开跨渠道再补账本」或「先删旧 fallback 再建新解析」的危险窗口：

### P1 四层数据内核、模型种类与配置持久化（不动旧 fallback，不动思考参数）

- `model/provider.py` + `config/loader.py` + `model/catalog.py`：`ChannelModel` 新增 `kind` / `dimensions`，`Catalog` 支持按种类过滤与 `dimensions` 查询。
- 新增 `model/governance.py`：4 张表、6 个角色、种类强约束、单向解析、空表回落与能力差/同名审计。
- `config/settings.py`：`[model_tables]` 与 `[model_roles]` 读写校验与原子写回（不入 `KEYS`）；**P1 暂保留旧 `model.fallbacks` 与 4 个 `knowledge.embed_*` 键，确保消费者切换前零回归**。
- **验收**：四层内核、种类隔离、空表回落、配置容错单测全绿；既有全量回归零破坏。

### P2 跨渠道执行、`chat` 消费接线与 `usage.db` 精确归因（同一切片闭环）

- `runtime/agent.py`（`main` 角色 + 内置 `memory` 角色装配跨渠道 `fallback_models`）、`sessions/query.py`（`tiny` 角色）、`runtime/delegation.py`（`subagent` 角色 + 委派引用表名/具体 `chat` 模型 + `list_delegations` 暴露表态）。
- `cli/run.py`（`stream_run` 与 `stream_continue` 覆盖正常轮次与 `/edit`、`/redo`）+ `usage/ledger.py`：`role_channels` + `model_channels`（同名歧义显式置 `None` 记未定价），严格守住「未知不猜」。
- **在此切片同步移除旧 `Catalog.fallbacks` 同渠道盲抽与 `model.fallbacks` 键**。
- **验收**：跨渠道 fallback 精确计费、同名不同价记未定价、内置记忆独立渠道精确计费、`/edit` 与 `/redo` 新轮次归因、委派表引用与空 `deep` 显式拒绝集成测试全部通过。

### P3 `embedding` 消费接线、删旧嵌入键与外置记忆显式 Opt-In 契约

- `config/settings.py` + `knowledge/builtin.py`：**同片删除 4 个旧 `knowledge.embed_{base_url,model,api_key_env,dimensions}` 键**并切换知识库直接消费 `knowledge_embed` 角色；新索引路径升级为 `<provider>-<model>-<dimensions>` 实现跨渠道同名同维隔离，校验维度与 OpenAI 兼容协议，缺配优雅关闭降级。
- `memory/protocol.py` + `memory/registry.py`：`HostModels` / `HostChatModel` / `HostEmbedModel` 与双重显式 opt-in 交付（拒绝对仅带 `**kwargs` 的工厂传密钥）。
- `src/miniviking/{aaa_adapter,config,llm,embed}.py`：显式 opt-in 消费 `memory` 与 `memory_embed` 角色，支持 `embedding.provider = local | host | api`（宿主嵌入标识带 `provider` 区分），原生 `anthropic` / `gemini` 协议不兼容时清晰告警降级。
- **验收**：第三方单参与 `**kwargs` 插件零密钥泄漏、`miniviking` 三态与显式配置优先、不兼容协议降级、知识库跨渠道同名同维向量隔离单测全绿。

### P4 受控条目级思考强度（只标验证过的档位为支持）

- `model/provider.py`：实现 `describe_thinking_support` 与分级协议映射表（`default` 零注入、Gemini 代际区分，只将经过实际请求载荷验证的协议档位标为支持，其余明确标示未验证/不支持），接入 `build_model(..., thinking=...)` 与 `Catalog.build_entry`。
- **验收**：离线单测覆盖全部已支持协议的构造与**实际请求参数字典断言**（验证 `default` 零注入与非默认档真实载荷合法）。

### P5 CLI 双顶层入口、保存闭合与 PTY 主路径

- `cli/state.py`：保存前试构原子预检、按实际解析结果判重建、清空在用/已绑定 `deep` 自动安全退回 `default`、修正 `/provide` 先试构再写盘与删渠道致在用 `deep` 全失效的安全退回。
- `cli/commands/{channel,model,dispatch}.py` + `cli/args.py` + `cli/ui.py` + `cli/completer.py`：`/provide` 补齐 `kind`/`dimensions` 并调整为先试构再写盘；`/model` 持久切 `main` 与两步选思考档；`/model list`；`/model roles`；`/model info`/`refresh` 取代 `/models`（不保留 `/models` 别名）；`--model` 单次覆盖与冒号安全解析；状态条与补全更新。
- **验收**：CLI 单元/集成测试 + 新增 PTY 主路径用例全过；确认 `/config` 不出现清单表、角色绑定与已删旧键。

### P6 文档收口与全量回归

- 新增跨模块设计文档 `docs/model-governance-design.md`，更新 `docs/architecture.md`、`docs/commands.md`、`docs/memory.md`、`docs/delegation-design.md` 及受影响模块 `DESIGN.md`（`model`、`config`、`runtime`、`memory`、`knowledge`、`usage`、`cli`、`miniviking`）。
- 运行 `uvx --offline ruff check src tests`、`./tests/run.sh` 与新增 PTY 用例；在 `HANDOFF.md` 登记六要素验证记录。
