# model — 模块设计

## 边界与目标

模型身份与 Agno 模型实例的唯一来源。`provider` 定义渠道值对象与构造点，`catalog` 提供渠道目录、可切换范围与引用解析。只管「有哪些模型、怎么造」，不管「什么时候换成谁」（`cli/state`）与「agent 怎么装配」（`runtime`）。

## 拥有者与不变量

- 模型身份是 `ModelRef(provider, model_id)` 一对，不拼字符串；显示与输入都是 `provider/model_id`。
- `Channel` / `ChannelModel` 是冻结值对象；`api` 是协议名（`deepseek`、`openai-completions`、`openai`、`anthropic`、`gemini`、`moonshot`、`dashscope`、`minimax`、`openrouter`、`siliconflow`、`glm`），不是 Agno 类名。
- `API_CLASSES` 是协议名到模型类加载器的唯一映射（惰性加载，避免启动即导入全部官方 SDK），新增协议只改这张表。
- `build_model` / `build_title_model` 是唯一构造点。主模型的 `timeout` / `retries` / `retry_delay` 来自配置（`model.timeout`、`model.retries`、`model.retry_delay`），不写在渠道字段里；标题模型不带重试。`ChannelModel` 支持 `kind`（`llm` / `embedding`，缺省 `llm`）与 `dimensions`（嵌入维度）。
- **可中止同步传输层与单一重试来源（已实施，设计见 [`docs/stop-and-small-model-design.md`](../../../docs/stop-and-small-model-design.md)）**：`build_model` 与 `build_title_model` 显式向底层 SDK 透传 `max_retries=0`（OpenAI 系直传，Anthropic 经 `client_params`），消除 SDK 与 Agno 的双重重试。`model/transport.py` 提供按运行隔离的 `CancelScope`（经 `contextvars` 绑定）与 `build_abortable_http_client`：先构造标准 `httpx.Client` 保留环境变量代理与证书配置，再通过 `httpcore.NetworkBackend`/`NetworkStream` 在每次阻塞 I/O 前后动态登记底层 socket；取消时外部线程仅调用 `socket.shutdown(SHUT_RDWR)`（绝不跨线程 `close()`，由原 worker 线程自行释放 FD）并在 worker 线程触发 `KeyboardInterrupt` 直达 Agno 原生取消收尾。同步路径（`http_mode="sync"`）向支持 `http_client` 的协议注入可中止客户端，异步 `arun` 子模型传 `http_mode="async"`；Gemini 无标准 `http_client` 装配口，保持协作式取消。同时，`transport.sanitize_chat_completion_request` 在 `/chat/completions` 出站前检查历史 `assistant.tool_calls[].function.arguments`：正常合法 JSON 原样返回不重序列化字节（保护 prompt cache），仅对空白字符串归一为 `"{}"`、对截断产生的非法 JSON 包装为 `{"_malformed_arguments": 原文}` 并重算 `Content-Length`，防止严格服务端 500 崩溃。
- **超时治理与小模型适配（已实施，设计见 [`docs/stop-and-small-model-design.md`](../../../docs/stop-and-small-model-design.md)）**：`model.timeout` 默认 600s，`build_http_timeout` 将单值读超时拆分为 `connect=min(15s, t) / read=t / write=min(60s, t) / pool=min(30s, t)` 注入同步 `httpx.Client`（模型标量 `timeout` 保持兼容 Gemini）；新增 `model.small_model_mode`（`auto`/`on`/`off`，默认 `auto`）、`model.small_model_window_threshold`（默认 `32768`）与 `model.small_model_tool_call_limit`（默认 `20`）。
- `Catalog` 复制入参渠道表，渠道只从它枚举；`refs`/`scope`/`resolve` 支持按 `kind` 严格隔离，`build_entry` 透传条目级思考强度。
- **已实施（`judge` 模型类型与术语对齐）**：设计见 [docs/work-mode-design.md](../../../docs/work-mode-design.md)，规格见 [docs/plans/work-mode-spec.md](../../../docs/plans/work-mode-spec.md)。按并行线固定术语统一为五层：Agent 实例（`/agents`，初始 Main Agent `Amaterasu[amaterasu]`，可切换）、角色身份（`/agents` 角色库页签）、模型类型（`/model types`：`chat`、`judge`、`memory`、`tiny`、`knowledge_embed`、`memory_embed`）、模型档位（`DEFAULT`/`FAST`/`DEEP`）、工作模式（`/work`）。原 `main` 对话模型类型改为 `chat`，`/model roles` 更名 `/model types` 不留别名。新增通用模型类型 `judge`（展示“判定模型”，默认 `FAST`），独立绑定不占用 `tiny`，不是角色身份。
- 跨渠道有序候选与四层解析收敛在 `model/governance.py`（跨模块设计见 `docs/model-governance-design.md`）：`llm` 固定三表（`fast`/`default`/`deep`）+ `embedding` 单表（严禁运行期跨模型 fallback），6 个固定模型类型（`chat`/`judge`/`memory`/`tiny`/`knowledge_embed`/`memory_embed`）；`subagent` 已移除，委派默认解析 `chat`，显式标注 `Agent` / `AI 服务` 与种类；旧同渠道自动 `fallbacks` 已移除。
- 思考强度在 `provider.py` 经 `describe_thinking_support` 映射至 Agno 原生字段：`default` 严格零注入，仅将经过实际请求载荷验证的协议与代际标 `supported=True`，兼容端点给出风险提示。
- **思考档位 `on` 与 `ultra`（已实施）**：统一 10 档 `default`/`off`/`on`/`minimal`/`low`/`medium`/`high`/`xhigh`/`ultra`/`max`；`on` 表示开启思考、不指定强度，`ultra` 面向 GPT 等超深思考档。兼容端点（`openai-completions`/`openrouter`/`siliconflow`/`minimax`/`glm`）透传 `on` 与 `ultra`；`openai` 对 `on` 映射 `medium`、对 `ultra` 透传 `ultra`；`anthropic`（`on`=4096、`ultra`=65536）、`dashscope`（`on` 仅开开关、`ultra`=65536）、`gemini-2.5`（`on`=-1、`ultra`=65536）、`gemini-3/4`（`on`=medium、`ultra`=high）；`deepseek` 对 `on` 传 `use_thinking=True`、对 `ultra` 传 `use_thinking=True, reasoning_effort="ultra"`；`moonshot` 传 `use_thinking=True`；`default` 仍严格零注入。
- `ChannelModel.context_window` 为 0 表示未声明：解析顺序是声明 > 能力字典 > `model.default_context_window`；窗口、最大输出、单价、能否看图都按同一顺序取值。

## 对外接口

- `from_config(config, settings, directory=None) -> Catalog`：配置在构造时绑定（窗口默认、fallback 上限、模型超时），换配置要重建 Catalog；`directory` 是刷新后的能力字典，省略时只用随包快照。
- `binding.ModelBinder`：角色 / 清单表 / 直绑条目到解析目标与模型实例的统一入口，组合治理快照（或实时取值函数）、目录与 secret 默认模型；`build_entry_model` / `ModelBinder.build*` 是条目构造的唯一入口，内部兼容只实现 `build(provider, model_id)` 的替身目录。
- `Catalog.require / channels / channel / refs / scope / resolve / entry / vision / max_images / window / max_tokens / cost / build / title_model / fallbacks`（`build` / `fallbacks` 用构造时绑定的 settings）；`catalog.resolve_model_spec` 为 `ref` / `ref:thinking` 冒号安全解析的唯一入口（CLI `--model`、角色与子代理共用），`capabilities` 思考后缀正则从 `THINKING_LEVELS` 派生。
- 解析顺序：整串精确 → 已知渠道 id 最长前缀 → 裸 id 唯一匹配。前缀命中但模型不存在时直接 `NotFound`，不再回落到裸 id 匹配。
- 失败语义：`require` 抛 `ValueError`，消息面向用户；`resolve` 不抛，返回 `Resolved / Ambiguous / NotFound`，多候选一并返回。
- `scope(patterns)`：模式用 `fnmatch` 同时匹配 `provider/model_id` 与裸 `model_id`，结果去重；模式为空表示全部。
- `resolve(text, pool)` 的池子默认全量，`/model` 传入可切换范围。

## 渠道预置

- `provider.PRESETS` 是 `/provide` 向导的一键渠道表（国外三家 + 国内七家 + OpenRouter + 本地三家）；`preset_for(id)` 查表，未知返回 `None`。
- 站点平铺，一个站点一个渠道；展示名一律品牌/产品名、不加地区括号，确需区分国内/国际时用渠道 id 后缀（国内品牌 zhipu、国际 z.ai），当前都不加。
- 预置只填配置（`id`/`label`/`api`/`base_url`/`local`），构造仍走 `build_model`；每条 `api` 必须在 `API_CLASSES` 里，`base_url` 为 https（本地服务为 `http://localhost`）、无尾斜杠。
- 本地三家（`ollama`/`lmstudio`/`unsloth`，`local=True`）是本机 OpenAI 兼容服务，协议一律 `openai-completions`；向导中 Base URL 以默认端口预填可改，Key 默认占位 `local`（Unsloth 需其 Studio 生成的真 Key）。
- 国外三家（`openai`/`anthropic`/`gemini`）与国内各专用协议渠道不退到 `openai-completions`；`glm` 是唯一例外，指向 aaa 的 `GLM(OpenAILike)` 最小适配类（定义于 `provider.py`；Agno 无 zhipu/glm，不覆盖采样与 thinking 参数，`max_tokens` 不设，实测被默认上限截断再按模型补）。Vendor SDK（`anthropic`、`google-genai`）进基础依赖；加载器仍惰性，避免启动即导入全部 SDK。`anthropic`/`gemini` 端点锁官方（Agno 类不暴露 `base_url`，预置地址仅作展示与探查目标；`gemini` 亦不收 `max_tokens`，模型条目该字段对其无效），构造参数按类签名裁剪；两者为原生协议，模型探查不适用，照旧回落手填。
- 智谱按量 API 与 Coding Plan 订阅分列两条预置（`glm` 与 `zhipu-coding-plan`）：官方密钥互不通用，订阅 Key 只在 `/api/coding/paas/v4` 生效；协议同为 `glm`，只差端点。
- 向导新建渠道先问「平台」：菜单按「厂商直连 / 聚合平台 / 本地服务」三节展示（`group` 字段，节名为小节头、导航自动跳过），选预置跳过「协议」，渠道 id 预填、`name` 写预置展示名；远程预置连「Base URL」一并跳过，本地预置以默认端点预填可改；自定义入口命名 `Custom（OpenAILike）`，走原流程（协议菜单 + 手填地址）。用法表在 `docs/extending/models-and-channels.md`。

## 能力字典

- 来源：`capabilities.SNAPSHOT_FILE`（随包的 models.dev + Artificial Analysis 快照，全量 329 家、约一万个模型、压缩后约 128 KB）；`/models refresh` 把最新一份写到 `config.paths.MODEL_CATALOG_CACHE`，运行时缓存优先，快照兜底。启动永不联网。
- 只收七个字段：能否看图、上下文窗口、最大输出、单价、智能指数、输出速度、首答延迟。峰谷时段与图片张数没有外部来源，仍由配置声明。图片能力看输入模态，不看 `attachment`（后者还包含文件附件，会多标 1.6%）。
- 智能指数是 Artificial Analysis 的 Intelligence Index，只在发版构建时抓取：`scripts/build_model_catalog.py` 按「`AA_API_KEY` → `~/.secrets/aaa/aa.key`（或 `aa.txt`）」读 key，key 不进仓库、不随包、运行时不读取；没有 key 时跳过并保留上一份快照的值。
- 输出速度取 AA 的 `performance_v3.mean_output_tokens_per_second`，首答延迟取 `mean_time_to_first_answer_token_seconds`（含思考）；旧 `performance` 字段已弃用。免费层并非每个模型都有性能数据，缺失即未知。
- 指数与速度按渠道精确取值；聚合渠道不在 models.dev 目录里时，按裸模型 id 在全目录取唯一值，任一字段出现不同值则留空。
- 匹配四层：别名（`aa_aliases.json`，按需新建）→ `canonical_model_id` → 归一 model id → 同厂商且名称全包含的最新版本。多个最新版本并列时留空，不猜；按 effort 最高一档取值，显示时四舍五入。
- 快照 schema 2；`/models refresh` 只更新 models.dev 的四个字段，`carry_index` 把指数、速度与版本元数据原样带过。schema 不匹配的旧缓存直接丢弃，回落随包快照。
- 取值顺序：用户声明（`secret.yaml`）> 能力字典（刷新缓存 > 随包快照）> 默认值/未知；未知在看图上等同「看不了」。
- 匹配三跳：渠道 id（含 `PROVIDER_ALIASES` 别名）→ 目录 provider → 模型 id（精确、忽略大小写、裸名唯一后缀）。对不上即未知，不猜最像的。
- `catalog.vision_of / max_images_of / window_of` 是不带能力支持的替身目录的兼容入口（测试替身与扩展的 `PolicySource` 式替换）。
- 刷新失败只影响本次刷新：网络与格式问题都保留原字典并报原因。
