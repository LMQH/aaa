# ChatGPT Plan 订阅渠道设计

状态：**设计草案，待审阅。可行性未验证，未实施。**  
日期：2026-12-16

## 1. 目标与范围

新增一个独立模型渠道 `chatgpt-plan`，让用户在 aaa 中通过 OpenAI 官方 **Sign in with ChatGPT（SIWC）** 开源/本地应用流程，使用自己的 ChatGPT 订阅计划发起模型请求。

**先证明 aaa 能用订阅模型完成工具任务，再决定是否实施。** 浏览器登录成功、能列出模型或能完成文本对话，都不足以证明渠道可用。第 11 节的真实账号验证与正式实施分别需要 owner 授权；审阅本文不启动任何一项。

### 1.1 本设计覆盖

- 新增渠道 `chatgpt-plan`（展示名 `ChatGPT Plan`）。
- 浏览器 OAuth 登录、本地凭据保存、token 刷新与撤销。
- 通过官方 `https://api.openai.com/v1/models` 获取模型清单，通过 `https://api.openai.com/v1/responses` 发起推理。
- 多账号/workspace 记录，单活跃账号，切换账号。
- 在 aaa 现有模型层内实现适配，不修改 Agno 执行循环和工具执行路径。
- `/provide` 内完成登录、重新登录、切换账号、退出登录和手动刷新模型清单。
- 本地启动时后台刷新一次模型清单；临时网络故障可沿用同一账号的缓存，不能用缓存替代授权。

### 1.2 明确不做

- 不模拟 Codex CLI 的 OAuth 客户端，不使用固定 Codex client id，不请求 `chatgpt.com/backend-api/codex`。
- 不读取或写入 `~/.codex/auth.json`，不依赖 Codex CLI 的登录缓存。
- 不集成 Codex app-server，不把 Agent/工具执行循环交给 Codex。
- 不做商业托管、代管账号、向用户额外收费或跨用户共享订阅额度的功能。
- 第一版不覆盖 SSH 远端/无浏览器/headless 登录；不做系统 keyring。
- 不新增独立 `/auth` 顶层命令；第一版入口只在 `/provide`。
- 不修改现有 `/usage` 命令的界面与既有设计；订阅限额/API 余额查看是后续独立计划（已记入 `HANDOFF.md` 待定区）。
- 不照搬 OpenAI 官方 UI/UX 指南的完整视觉要求，只保留本设计确定的低干扰信息展示。
- 不预建通用订阅基类或统一账号中心。渠道注册、模型构造与选择沿用现有机制，SIWC 特有的认证和请求约束只服务于 `chatgpt-plan`。

## 2. 已确认的产品取舍

| 项目 | 结论 |
|---|---|
| 认证规范 | 只走 OpenAI 官方 SIWC 开源/本地应用流程，使用公共 Responses API |
| 渠道身份 | id=`chatgpt-plan`，展示名 `ChatGPT Plan`，协议 `api="chatgpt-plan"`；现有 `api="openai"` 不变 |
| 与 API Key 关系 | 两个渠道并存，不自动互相 fallback，不跨计费/认证类别混候选链 |
| 登录入口 | 复用 `/provide`；不新增 `/auth` 命令 |
| 凭据文件 | `~/.aaa/oauth/chatgpt.json`，原子写入、Unix `0600`、日志脱敏；不放进 `secret.yaml`，第一版不用 keyring |
| 账号模型 | 数据层支持多条账号/workspace 记录；第一版单活跃账号 + 添加/切换；不并行多账号请求 |
| 模型清单 | 以 `/v1/models` 为权威来源（`visibility=="list"`，保持服务端顺序）；能力字典只补元数据 |
| 刷新时机 | 每次 `aaa` 进程启动（含 `/restart`）后台异步刷新一次；`/new` 不刷新；`/provide` 可手动刷新 |
| 刷新失败 | 启动不阻断；仅临时故障沿用本账号缓存，授权、订阅或模型权限失效按第 8 节处理；状态见 `/provide` |
| 登录与后台使用 | 在同一次登录操作中明确征得主对话、后台及辅助用途的同意，不另弹确认；不以已有登录态推定同意 |
| 账号切换生效 | 当前会话下一轮起使用新账号；切换前确认并提示当前会话内容会发给新账号；运行/审批/停止中禁止切换 |
| 登出/失效 | 保留模型绑定并标记不可用，请求时明确报错；不自动切到 API Key 渠道 |
| 账号切换后的模型 | 使用目标账号缓存的模型清单；当前绑定模型缺失时保留绑定并标不可用，不自动改模型 |
| 信息展示 | 首次登录成功提示一次 `You're using your ChatGPT plan`；`/provide` 显示账号/登录状态和绿色 `login`；不改状态栏 |
| 用量/费用 | 订阅渠道不套用 API 美元单价，不计 API 费用；不修改 `/usage` 现有设计 |
| 兼容策略 | 严格 SIWC 白名单；不支持字段/工具明确报错，不静默丢弃、不退回 Chat Completions |
| Agno 边界 | 允许在 aaa 模型层新增适配模块；若需要改 Agno 执行循环/装配协议，停止并另开架构讨论 |

## 3. 渠道与模型层

### 3.1 渠道标识

- 渠道 id：`chatgpt-plan`
- 展示名：`ChatGPT Plan`
- 协议名：`chatgpt-plan`。由 `API_CLASSES` 惰性加载，优先使用 Agno 原生 `OpenAIResponses`；只有原生配置不足时才按第 6 节考虑模型层适配。
- 模型引用仍是现有身份：`chatgpt-plan/<model-slug>`；不改变 `ModelRef(provider, model_id)` 约束。
- 现有 `openai` 渠道、`OpenAIChat`、API Key 流程完全保留。

### 3.2 模型清单

1. 登录/重新登录成功后，用 OAuth access token 请求 `GET https://api.openai.com/v1/models`。
2. 只保留 `visibility == "list"` 的模型，按服务端顺序保存 `slug` 与 `display_name`。
3. 按账号及工作区对应的注册记录隔离缓存。仅将当前活跃记录的清单作为 `chatgpt-plan` 的 `models` 快照交给现有 `Catalog`；快照不决定凭据是否有效，也不是模型绑定的持久来源。
4. 能力字典（models.dev/随包快照）只补充窗口、图片能力、展示元数据，不能决定该账号是否有资格使用模型。
5. 非敏感模型缓存建议放 `~/.aaa/data/chatgpt-plan-models.json`，以本地注册记录和签发的 `client_id` 分键；不按邮箱、展示名或模型名合并。不新建模型注册体系。
6. 手动刷新入口在 `/provide` 的 `ChatGPT Plan` 渠道操作中。

### 3.3 候选链与计费隔离

- 用户可将 `chatgpt-plan` 显式绑定到 `fast/default/deep` 表或 `chat` 角色。允许同一活跃账号内显式配置多个订阅模型，沿用对应角色已有的候选能力；不自动换账号，不为辅助角色新增运行期重试链。
- **不可用不等于删除配置。** 退出、授权失效、额度耗尽、切换账号后缺少模型，都不删除渠道、不改写角色或表。直接绑定的模型不可用就报错；表内只能按原规则使用用户已列出的同账号可用候选，没有可用项就停止该次调用。
- **配置解析和运行期都不得跨计费边界。** 拒绝混合订阅与 API Key 的候选链。不得因订阅暂不可用，让 `fast` 回落 `default`、`default` 兜底默认模型或在用 `deep` 被改写为 `default`，进而发出未选用的请求。反向也不自动切入订阅。
- 用户仍可通过 `/model` 主动改选。其他渠道以及用户明确删除渠道时的[既有模型治理规则](model-governance-design.md)不变。若现有解析、试构和配置应用路径无法区分“不可用”和“已删除”，按第 11 节停止，不修改公共回退策略来迁就本渠道。

## 4. 登录、凭据与账号

### 4.1 登录流程

第一版只支持本机浏览器 + 本地 loopback 回调：

1. 用户进入 `/provide`，选择 `ChatGPT Plan`，按第 4.5 节说明的用途主动发起登录。
2. 首次注册使用：
   - `client_id=dynamic_agent_client`
   - `agent_name_hint=aaa`
   - `ext_agent_host_id=<本机持久化的 host id>`
   - `redirect_uri=http://127.0.0.1:1455/auth/callback`（默认；1455 占用时改用本机空闲端口，但必须保持 `127.0.0.1` 与 `/auth/callback` 路径）
   - `scope=openid profile email offline_access resource.invoke chatgpt.tokens.use.direct`
   - `resource=https://api.openai.com/v1`
   - `response_type=code`
   - 每次新的 `state`、`nonce`、PKCE `code_verifier`，`code_challenge_method=S256`
3. 授权端点为 `https://auth.openai.com/api/accounts/authorize`；启动本地监听后再打开系统浏览器。
4. 回调校验：
   - 有 `error=access_denied` 时校验 `state` 后中止，不交换 code；
   - 首次注册回调必须拿到签发的 `client_id`（`oaiapp_...`），不保存 `dynamic_agent_client` 作为正式 client id；
   - `state` 不匹配直接拒绝。
5. 在 `https://auth.openai.com/api/accounts/oauth/token` 用 form-encoded 交换 token：
   - 首次注册：签发的 `client_id`、`code`、`code_verifier`、本次 exact `redirect_uri`、`resource`；不需要 client secret；
   - 返回 `access_token`、`refresh_token`、`id_token`、`token_type`、`expires_in`、`scope` 等。
6. 用 OpenAI JWKS 校验 `id_token`：签名、issuer、audience（签发的 client_id）、过期时间、本次 `nonce`；`sub` 作为账号身份，不以邮箱或 subject 代替工作区标识。
7. 检查响应授予的 scope 包含 `chatgpt.tokens.use.direct`；仅 ID token 有效不代表订阅 plan 可用。
8. 登录成功后才保存账号记录；首次登录成功显示一次 `You're using your ChatGPT plan`。

### 4.2 已有账号重新登录与新增账号

- 已保存账号重新登录使用该账号的签发的 `client_id`，不再传 `agent_name_hint`；继续带本机 `ext_agent_host_id`；可带保存的 `id_token_hint` 与 `login_hint`，必须重新生成 `state`/`nonce`/PKCE。
- 重新登录必须与原注册记录的签发 `client_id`、已验证的 `sub` 和工作区归属一致。归属不明或不一致时不覆盖旧记录，不自动切换账号；工作区识别依据须在第 11 节验证，不能用展示标签推断。
- 新增另一个 ChatGPT 账号使用新的 `dynamic_agent_client` 动态注册；账号/workspace 由用户在浏览器授权页选择；每个账号独立保存自己的 `client_id` 与 token，不混用。
- 同一台机器的 `ext_agent_host_id` 使用 `urn:uuid:<UUIDv4>`，首次生成后持久化并在本机账号记录间共享；它不是认证凭据。

### 4.3 本地凭据存储

计划文件：`~/.aaa/oauth/chatgpt.json`（父目录 `0700`，文件 `0600`；Windows 下按用户目录权限尽力收紧）。

每个账号记录至少包含：

- 账号标识（`sub`、可选 email）、workspace 标签（仅展示）
- 签发的 `client_id`
- `ext_agent_host_id`
- `id_token`、`access_token`、`refresh_token`、`token_type`
- `expires_in` / 计算出的过期时间
- 授予的 `scopes`
- `saved_at`
- 凭据状态（可用 / 需要重新登录 / 已退出）、本次授权的版本标识及用户明确同意的用途（不以 OAuth scope 代替）
- 该账号的模型清单缓存引用或独立缓存键

约束：

- 更新共享文件时持跨进程锁，重读最新内容，只合并目标记录，再以临时文件原子替换。不能把旧的整份快照写回，覆盖其他账号的更新。
- token、authorization code、`id_token_hint`、带 hint 的授权 URL 不进入日志、错误消息、用量记录或会话文件。
- 正常日志/输出只显示账号标签、是否已登录、过期/刷新结果。
- 不修改 `secret.yaml` 的普通 API Key 逻辑；`chatgpt-plan` 渠道配置不保存 token。

### 4.4 刷新、退出与失效

**同一授权可以续期，但旧授权不能复活。** 登录、重新授权或退出会改变该记录的授权版本；正常轮换 token 不改变账号或任务归属。

- **续期**：按返回的有效期判断，需要时用签发的 `client_id`、`refresh_token`、`resource=https://api.openai.com/v1` 刷新，不带 scope。同一记录的刷新跨进程串行；取得刷新权后先重读，若其他进程已完成轮换则复用新凭据，不能再次提交旧 refresh token。
- **写回**：确认仍是发起刷新时的注册记录、授权版本和凭据版本，校验必要权限后，一并保存 access token、有效期、授权范围及轮换后的 refresh token。迟到的成功或失败都不能覆盖较新的登录、退出或刷新结果。
- **退出**：与轮换互斥，取该记录最新的 refresh token，先使本地授权失效并清除 token，再用该 token 和签发的 `client_id` 请求 OIDC `revocation_endpoint`。远端未确认时明示，不恢复本地凭据。保留注册映射供重新登录，不影响其他账号。
- **其他进程**：每次发出订阅请求前核对任务所绑定的授权是否仍有效，不能仅凭内存中的旧 token 继续请求。退出前已发出的请求无法保证撤回；后续请求须停止，既不重放到新账号，也不换渠道。临时续期失败与授权明确失效的处理见第 8 节。

### 4.5 登录与后台使用授权

- 登录动作前说明：选用该渠道后，主对话、自动标题、目标判定、记忆处理和委派子任务等可能向该账号发送相关上下文并消耗订阅额度。登录操作本身明确表达对所列用途的同意，不再逐项弹窗；取消不授予权限。
- 不把该渠道设为默认渠道。用户须显式选用，且实际调用必须同时满足服务端授权和本次登录同意的用途。仅有 token、看过提示或启动时静默续期都不能补足同意；缺少后台用途同意时不得发起后台订阅请求。
- 一次操作能否满足适用条款是实施前待核实项，不预设合规。若要求与“不二次确认”冲突，暂停相关接入并交由 owner 决定，不自行增加确认或放宽要求。

### 4.6 一次任务的账号归属

任务开始时固定本次使用的注册记录（账号及工作区）和授权版本，不固定短期 access token，也不把账号加入 `ModelRef`。工具结果回传、审批续跑、重试及由该任务派生的订阅子任务沿用这份归属，不在每次请求时重新选择活跃账号。

切换只影响确认后的新任务。若另一进程已换号，旧任务不得改用新账号；原记录不再活跃或授权已失效时，停止其后续订阅请求。不能在现有装配点保持归属时，按第 11 节停止。

**跨账号发送历史的确认只对该会话和目标账号、工作区有效。** 在任何订阅请求携带历史前，核对该会话上次使用的订阅账号及工作区与本次目标。两者不同，或已有历史但无法确定其归属时，须先按第 7.2 节确认。其他会话的确认不通用；`/session`、`-c`、`-r`、`/restart` 恢复的会话及带历史的分叉也适用。未确认、取消或无法交互时，不发送相关历史，后台任务也不得代为确认。

## 5. 启动、`/restart`、`/new` 与模型刷新

现有行为区分：

- `/new`：同一进程内调用 `select_session(None)`，生成新 `session_id`，不重新加载配置/插件/记忆。
- `/restart`：退出并重新执行 `aaa` 进程；重新加载配置/插件/记忆；当前会话有历史轮次时自动用 `-r <session_id>` 续接同一会话，空会话才开新会话。

本设计的刷新规则：

1. 已配置 `chatgpt-plan` 且活跃记录有可续用凭据时，每次进程启动（含 `/restart`）异步刷新一次 `/v1/models`，不阻塞进入界面。能力字典仍不在启动时联网，其他渠道行为不变。
2. `/new`、`/session` 不触发刷新。登录、重新登录成功或在 `/provide` 手动刷新时立即拉取清单；切换账号只用目标记录的缓存，缺少缓存时拉取，不借用原账号清单。
3. **启动不是登录。** access token 过期可静默续期。启动、续期失败或目录请求失败都不自动打开浏览器；需要重新授权时由用户在 `/provide` 发起。启动页不弹警告，`/provide` 显示刷新结果及是否使用缓存，失败分类见第 8 节。
4. 刷新结果只属于发起时的注册记录和授权版本。应用前核对仍为当前账号、授权未变且没有更新的刷新结果；迟到的成功或失败不得覆盖新目录、恢复已撤销的权限或改变其他账号的状态。
5. 清单更新只在空闲时通过现有 `Catalog` 和 `AppState.apply_config` 路径应用，运行、审批或停止中不热换执行体。延后应用前再次核对归属；延后重建不代表已知失效的权限可以继续用。若试构会丢失绑定或触发跨计费回退，按第 11 节停止。

## 6. SIWC 请求适配

优先按现有 `build_model` / `build_title_model` 入口配置 Agno `OpenAIResponses`。原生配置不能表达的请求参数、消息或工具声明格式，才允许在 `src/aaa/model/chatgpt_plan.py` 通过公开装配点做等义转换。不得改变提示词优先级、工具参数、调用标识或结果归属。

`Agent.run()`、`Agent.continue_run()`、历史回放、工具选择与执行、审批和取消均沿用[现有执行路径](architecture.md)。不覆写 Agno 执行点，不自建流式消费或工具循环，不以删工具、绕过权限或把辅助调用切到其他渠道换取兼容。

### 6.1 请求约束

- 所有推理请求使用 `https://api.openai.com/v1/responses`；不得请求 ChatGPT `backend-api` 或 Codex 端点。
- 每个请求：
  - `store: false`
  - `stream: true`
  - 在 `input` 中带完整所需上下文
  - 不使用 `previous_response_id`
  - 验证 Agno 的系统指令能否按 SIWC 接受的 `instructions` 或 `developer` 形式等义传递，不把系统指令降为用户消息
- 不透传 SIWC preview 不支持的字段，包括：`background`、`conversation`、`max_output_tokens`、`max_tool_calls`、`metadata`、`moderation`、`multi_agent`、`prompt`、`prompt_cache_retention`、`safety_identifier`、`temperature`、`top_logprobs`、`top_p`、`truncation`、`user` 等。
- 工具只允许 SIWC 支持的函数/自定义工具形式（按官方要求的 namespaces / `additional_tools`）；不支持 hosted tools（`file_search`、Code Interpreter、native computer use、托管 MCP/connectors、`tool_search`、`programmatic_tool_calling`）。
- 支持文本、图片、文件输入，以模型和 SIWC preview 实际能力为准；不支持音频/视频输入、Files API、transcription API。
- 适配层必须对不支持的参数/工具显式报错，不静默丢弃，不退回 Chat Completions，不自动切到 API Key。

### 6.2 模型与思考强度

- 模型列表来自 `/v1/models`；请求模型使用该列表的 `slug`。
- 思考强度（`thinking`）是否可通过 `reasoning_effort` 等字段传递，必须按实际 SIWC preview 验证；未验证前默认零注入，映射表标记不支持并给提示，不伪造支持。
- 请求白名单、工具格式、错误映射及各调用方的流式兼容性须按第 11 节验证。主会话能流式返回不代表使用非流式接口的辅助调用可用。

### 6.3 费用与用量记录

- `chatgpt-plan` 模型不绑定 API 美元单价，不计入 API 费用计算；现有 `/usage` 的命令界面与设计不修改。
- token 统计仍按现有 usage 账本记录；若现有费用逻辑会因为能力字典查到同模型 API 价格而误算，则在本渠道成本解析中明确返回“未定价/订阅计费”，不修改 `/usage` 的交互设计。
- 订阅额度查看、各渠道 API 余额查看属于后续独立计划，不在本设计实现。

## 7. `/provide` 交互

### 7.1 登录与状态

- `/provide` 的平台列表新增 `ChatGPT Plan` 预置项。
- 选择 `ChatGPT Plan` 后进入登录/账号操作流程，不要求输入 API Key。
- 首次登录/重新登录使用系统浏览器；若无法自动打开浏览器，只展示不含 token 或 `id_token_hint` 的手动授权链接，不记录授权 URL。
- 登录成功后：
  - 在 `/provide` 显示当前账号标签和登录状态；
  - 登录状态末尾显示绿色 `login`（使用现有语义色 `success`）；未登录不显示绿色 `login`；
  - 首次成功时显示一次 `You're using your ChatGPT plan`。
- 不修改状态栏常驻结构，不在现有 `/usage` 增加任何展示。

### 7.2 账号操作

`/provide` 的 `ChatGPT Plan` 渠道操作包含：

- 登录 / 重新登录当前账号
- 添加另一个账号（新的动态注册）
- 切换活跃账号
- 退出当前账号（调用撤销流程）
- 手动刷新模型清单 / 查看刷新状态

切换活跃账号时：

- 添加账号不等于切换。主任务或订阅子任务仍在运行、审批待决或正在停止时，拒绝切换并提示空闲后重试；
- 切换前标明目标账号及工作区，并提示“继续当前会话时，历史内容会发给新账号”。取消则不改变当前账号、目录或绑定。恢复其他会话时按第 4.6 节核对，不能沿用本会话的确认；同一会话已经确认的本次切换不重复询问。这是跨账号发送历史的确认，不是后台用途的二次授权；
- 确认后从下一轮起使用目标账号，按第 5 节加载目标清单。当前绑定缺失时保留绑定并标记不可用；模型选择及候选规则见第 3.3 节。

## 8. 错误语义

| 场景 | 行为 |
|---|---|
| 用户拒绝授权 `access_denied` | 校验 `state` 后中止，不显示 token，不改变现有账号 |
| 回调 `state`/`nonce` 不匹配 | 拒绝本次回调，不写入凭据 |
| code exchange `invalid_grant` | 丢弃本次 code；保留已签发 `client_id`，提示重新发起授权 |
| ID token 校验失败 / 缺少 `chatgpt.tokens.use.direct` | 不保存为可用账号；提示订阅权限未授予或需要重新授权 |
| 首次注册回调没有签发 `client_id` | 视为注册未完成，不持久化 |
| 端口不可用 | 使用本机空闲端口并保持 `127.0.0.1` 与 `/auth/callback`；若仍失败给出错误 |
| 目录请求断网、超时或服务端暂时故障 | 不阻塞启动；仅沿用同一注册记录的上次有效清单并在 `/provide` 标明。无缓存则显示清单暂不可用，提示手动刷新，不推断权限已撤销 |
| token 续期遇到临时网络故障 | 不清空注册或判为撤销；无有效 access token 时停止调用，提示稍后重试，目录缓存不能替代凭据 |
| 当前授权的 refresh token 明确失效、被撤销或缺少必要 scope | 该记录需重新登录，停止订阅请求；不自动打开浏览器，不用旧缓存恢复可用状态 |
| 已确认订阅资格失效或额度耗尽 | 该账号的订阅调用不可用，说明原因；不误报为退出登录，不自动换账号或改走 API |
| 成功获取的清单为空、绑定模型缺失或服务端明确收回模型权限 | 以新结果为准，不拿旧清单补回；仅相应模型不可用，保留绑定，提示 `/provide` 刷新或 `/model` 主动改选 |
| 任务归属已变或后台用途未经同意 | 阻止对应请求，不把内容发给其他账号或渠道；旧刷新结果不得改变当前状态 |
| SIWC 不支持的参数/工具 | 本地适配层明确报错，不发送不完整请求，不静默丢弃 |
| 退出登录撤销网络失败 | 清本地 token 并明确告知远端撤销未确认；保留账号映射 |

## 9. 安全与合规边界

- 应用身份使用 `aaa`（`agent_name_hint`），不冒充 Codex、OpenAI 或其他应用。
- 只通过 OpenAI 官方支持的 SIWC 流程获取、刷新和撤销 token；不复制 Codex CLI 的固定 client id、`backend-api/codex` 端点或 attestation/版本头。
- 不在日志、会话、错误追踪、URL 或配置明文中泄露 token、authorization code、`id_token_hint`。
- 账号/凭据仅保存在用户本机；不提供共享、转售、代用或跨用户请求能力。
- 订阅请求只能来自用户本机/用户控制运行时；后台用途须满足第 4.5 节的明确同意要求，不能以 OAuth 登录成功证明满足条款。
- 实施前核对适用的 SIWC preview 限制与 Terms，尤其是后台使用、授权说明和强制展示要求；OpenAI 可调整 preview 行为或暂停不符合条款的应用。
- 第一版按 owner 决定不照搬官方 UI/UX 指南完整要求，只保留本设计的低干扰提示；这是后续发布前需要复核的合规风险。

## 10. 计划改动边界（仅设计评估，未实施）

- 渠道专属的 OAuth 和凭据管理留在模型层；仅在第 11 节证明有必要时为 `OpenAIResponses` 增加轻量请求适配，不另建通用订阅框架。
- 修改：`src/aaa/model/provider.py`（`API_CLASSES`、`PRESETS`、构建参数）。
- 修改：`src/aaa/config/loader.py`（允许 `chatgpt-plan` 无 `api_key`、配置/缓存模型清单）。
- 修改：`src/aaa/cli/commands/channel.py`（`/provide` 登录、账号和刷新流程）。
- 修改：`src/aaa/cli/state.py` 与启动路径（启动异步刷新及现有配置应用路径的复用——如需要结构性改动，触发第 11 节架构门禁）。
- 不修改：Agno 执行循环、工具执行器、`/usage` 命令界面与现有 API Key 渠道行为。

## 11. 可行性验证与实施验收

### 11.1 独立前置阶段：验证技术路线（未执行）

**需单独授权。** 先核对适用条款和真实请求范围，再由用户用符合条件的账号完成浏览器授权。此阶段只验证最小链路，不先开发完整账号管理、长期凭据存储或 `/provide` 界面。下表是通过标准，不是测试结果。

| 顺序 | 验证对象 | 必须观察到的结果 |
|---|---|---|
| 1 | 动态注册与模型清单 | 完成回调、换取 token、身份和 scope 校验，能区分注册记录及工作区；从 `/v1/models` 取得可用 `slug` |
| 2 | 原生 Provider 与文本对话 | 由 Agno `OpenAIResponses` 请求公共 `/v1/responses`，满足 `store:false`、`stream:true`；文本增量与终态正确，第二轮能使用首轮上下文和系统指令，不依赖服务端历史 |
| 3 | 单次真实工具调用 | 模型产生合法调用，aaa 既有工具实际执行，结果按调用标识回传，模型依据该结果回答；不支持的字段或工具在发送前明确拒绝 |
| 4 | 连续多轮工具调用 | 同一任务中第二次调用依赖第一次的结果，后续答案使用第二次结果；不能用一次并行调用或手工拼接响应代替 |
| 5 | 权限、续跑与中断 | 既有审批允许后能原生续跑，拒绝时工具不执行；用户中断后不再启动后续调用，不伪报成功 |
| 6 | 辅助调用与配置应用 | 在授权范围内核对标题、目标判定、记忆和委派等实际调用方式与强制流式的兼容性；验证现有解析、试构和重建能保留不可用绑定、隔离账号且不跨计费回退 |

记录每项的环境、Agno 版本、模型、脱敏请求约束、可观察结果和未覆盖项；不保留真实 token、授权链接或会话正文。仅用 HTTP 客户端直连成功不能代替 Agno 路径的证据。

### 11.2 是否进入实施

- **原生能力满足**：所有必需项通过后，提交证据供 owner 决定是否授权正式实施。
- **仅需模型层适配**：指出具体不兼容字段及等义映射，用同一组标准验证适配后的结果；不能凭“可以包装”判为通过。
- **停下另议**：若需改变 Agno 执行点、工具协议、权限控制、任务归属机制、`Catalog` 装配或公共回退策略，停止并另开架构讨论。条款冲突、必要能力缺失或证据不足也不进入实施。不改用模拟 Codex、app-server、Chat Completions 或付费 API 绕过阻塞。

### 11.3 正式实施后的验收标准（未执行）

- **登录与授权**：首次登录、重新登录、拒绝、切换及退出各自只影响目标记录；一次操作明确同意已披露用途，无二次弹窗。未获同意的后台调用不发送；日志和测试材料无凭据。
- **任务与账号**：运行、审批、停止及子任务未结束时拒绝切换；取消切换无变化。空闲确认后下一轮才使用新账号；跨进程换号或退出后，旧任务不串号、不沿用失效凭据。
- **历史隔离**：会话 X 使用账号 A，在会话 Y 确认切换至 B 后，重新打开 X 或续接其分叉，不得凭 Y 的确认发送 X 的历史。同账号换工作区亦然；取消或无交互时不发送，确认后只向指定目标发送。
- **并发与存储**：检查文件权限和原子替换。两个进程同时续期只轮换一次；旧刷新晚于重新登录、退出或更新的目录返回时，不覆盖新状态、不恢复已退出账号、不丢其他记录。
- **刷新与恢复**：启动及 `/restart` 各异步刷新一次，`/new` 和 `/session` 不触发；验证有缓存、无缓存、有效空清单、网络故障、授权撤销、资格失效与单模型权限收回的不同结果。
- **绑定与计费**：直接绑定、三表解析、试构重建及运行期候选均遵守第 3.3 节；不可用时保留绑定，不产生意外 API 请求。订阅 token 正常入账，不套 API 单价，不改变 `/usage` 界面及其他渠道行为。
- **执行路径**：正式渠道再次满足第 11.1 节的对话、工具、权限和中断标准；离线测试不使用真实账号凭据，真实渠道验证仍须另行授权。

### 11.4 参考规范

- [Sign in with ChatGPT Quickstart](https://developers.openai.com/siwc/quickstart)
- [ChatGPT plan usage for open-source apps](https://developers.openai.com/siwc/token-sharing-open-source)
- [Registration and sign-in](https://developers.openai.com/siwc/token-sharing-open-source/sign-in)
- [Models and inference](https://developers.openai.com/siwc/token-sharing-open-source/models-and-inference)
- [Accounts and sessions](https://developers.openai.com/siwc/token-sharing-open-source/profiles-and-sessions)
- [Preview limitations](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations)
- [Sign in with ChatGPT Terms](https://openai.com/policies/sign-in-with-chatgpt-terms)

## 12. 风险与后续独立计划

- **Preview 变化**：字段、工具和额度规则可能调整；需要保留失败提示和手动刷新入口。
- **Agno 适配不确定性**：`OpenAIResponses` 的默认请求字段/工具格式可能不满足 SIWC preview；按第 11 节门禁先验证，不提前实现。
- **启动刷新的运行时应用**：能否复用既有配置应用路径，同时保留失效绑定、避免跨计费回退，须在实施前验证。不能满足就停止接入，另议架构。
- **合规差异**：一次登录授权和低干扰展示是否满足强制要求尚未确认；实施前核实，发布前由 owner 复核。
- **后续独立计划**：订阅限额与各渠道 API 余额查看命令（已记入 `HANDOFF.md` 待定区）；本设计不包含、不触碰 `/usage`。
