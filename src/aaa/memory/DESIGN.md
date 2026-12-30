# memory — 记忆

> 共享 miniviking 与第三方服务化引擎已实现；协议设计见 [docs/memory-engine-design.md](../../../docs/memory-engine-design.md)，字段级接口契约见 [docs/memory-service-protocol-design.md](../../../docs/memory-service-protocol-design.md)。

## 来源与所有权

- 记忆默认关闭。内置、外置、关闭三态互斥；`/memory` 管理选择，重启才生效。已保存选择与本进程生效来源分开；重建 Agent 不重新选择。`memory.source = external:miniviking` 保留兼容，但路由到共享服务客户端，不再加载旧进程内 miniviking 插件。
- 内置直接装配 Agno 原生 `MemoryManager`，不进插件注册表或外置协议。保留原生存储、注入和工具语义。
- 外置由应用在启动时构造一次，并在退出时调用可选的 `close()`；执行体和 `/memory` 复用该实例。Agno 内置记忆关闭。外置加载失败时提示并以关闭状态运行，不覆盖保存的选择，不回退到内置。
- 关闭时不构造记忆，不浏览旧数据。切换不搬、不删数据。

## 外置接入

- 本地文件 `~/.aaa/memory_engines/<id>.py` 导出 `ENGINE`，或安装包声明 `aaa.memory_engines` entry point。同名时本地优先，发现阶段不执行插件代码。`miniviking` 是保留内置名，由共享服务客户端提供，不接受本地/entry point 同名覆盖。
- 工厂接收一个 `Path`：该引擎的数据目录（`memory.data_root/<id>`）。引擎自己管理配置、模型、凭据、存储与后台任务；不传 Agent、Agno 数据库或模型。插件为受信任的进程内代码，不是沙箱。`memory.data_root` 仅供其他 in-process 外置引擎；miniviking 使用全局 engine root（默认 `~/.aaa/engine`，可由 `engine-client.toml` 覆盖）。
- `recall(RecallQuery)` 返回 `MemoryEntry` 序列。可选 `observe(Observation)` 接收本轮问答，`read(identity, *, limit, page=1)` 提供分页，`close()` 释放资源。调用为同步约定；引擎自己的后台处理及崩溃恢复由引擎负责。

### 身份

- 召回与观察载荷的 `identity`、工具调用与浏览的身份参数均为 `MemoryIdentity`。aaa 提供 `account_id`（默认 `default`）、`user_id`、实际 Agent 实例 `agent_id`、当前 `session_id` 与 `run_id`。没有当前会话或运行时对应字段为 `None`；`/memory` 不借用历史或正在进行的 run id。引擎消费身份，不从模型传入的工具参数推断身份。直接构造 `MemoryHost` 未传 `agent_id` 时保留 `aaa-main` 用于旧调用兼容；AppState 启动时传真实实例标识。
- CLI 正常运行和续跑使用与 `/memory` 相同的配置用户（空值按 `default`），不让续跑回退到历史用户。`/edit`、`/redo` 走 aaa 的续跑入口，以 Agno 原生事件中的新 `run_id` 为准；直接调用 Agno `continue_run()` 不经过这层身份接线。

## 第三方服务化引擎

- 服务记录存于 `~/.aaa/engine-client.toml` 的 `[services.<id>]`（`endpoint`、`auth`、`token`、`account_id`、`insecure_http`）；文件 0600，token 不在界面、日志和错误中明文显示。`miniviking` 为保留名称。
- 声明式服务由 `service_external.ThirdPartyServiceClient` 连接：本机 `unix:///...` / `npipe://./pipe/...`，或远程 `https://.../v1/rpc`（JSON-RPC 2.0）；启动时握手校验 `protocol=aaa-memory-service`、`protocol_version=1` 与能力 `recall`，不支持自动启动、停止、重启或升级服务，`close()` 只断开连接。远程非回环 `http://` 默认拒绝；Bearer Token 只认证连接，不传 aaa 模型凭据。
- `aaa.memory_services` 插件的本地文件位于 `~/.aaa/memory_services/<id>.py`，可选 `<id>.toml` 静态元数据；entry point 为 `aaa.memory_services`。发现阶段只列 id/静态元数据，不导入执行；选中后调用 `SERVICE(service_config)`，插件对象复用现有外置记忆引擎 Python 协议。服务记录与 `aaa.memory_services` 插件可组合；与 in-process `aaa.memory_engines` 插件同名时冲突报错。
- `/memory service add|list|edit|remove|test` 管理服务记录；`test` 只做握手/健康检查，不写记录或外部状态。`external:<id>` 由 `service_config` 记录、`memory_services` 插件、in-process 插件的顺序解析；`external:miniviking` 始终路由共享服务客户端。

## 工具与提示块

- 引擎可实现 `tools() -> Sequence[MemoryTool]` 声明工具（名称、描述、JSON Schema 参数、`read_only`、`requires_confirmation`），并实现 `call_tool(name, arguments, identity) -> str` 处理调用。不声明就不注册；声明了工具但缺少 `call_tool`、工具重名或名称不合法都在启动期报错，进入"关闭降级"。
- 工具在装配期与现有工具合并；重名直接拒绝启动，不覆盖。工具名与描述由 aaa 写进 system prompt（`<memory_tools>` 块）。
- 调用分发回同一引擎实例；宿主从 Agno 当轮上下文提取身份，不向引擎传 Agent、Agno 对象或提示词模板。
- `read_only` 描述工具是否只读，不决定审批。引擎通过 `requires_confirmation` 决定是否请求确认，缺省为 `False`；请求确认时，aaa 复用现有确认流程与已批准签名。
- 每次调用有 `memory.tool_timeout` 上限，异常一律转成 `Error: <类型>` 文本返回，不打断执行循环；超大结果沿用 Agno 现有的工具结果卸载。
- 引擎可实现 `prompt_block() -> str` 提供静态使用说明，宿主追加到 system prompt；缺失或失败都不追加，引擎不能改宿主模板。

## 执行与界面

- aaa 用公开的 Agno hooks 和 instructions 向主 Agent 注入外置召回。正常轮次注入 system prompt；`/edit` 和 `/redo` 沿用历史快照，不重新召回，也不改用户原文。
- 召回与观察显式携带用户和会话；召回按宿主条数和字符预算截断，异常或超时降级；观察以运行标识关联，失败不回滚会话。守护线程超时只停止等待，不能取消插件代码。`close()` 同样有等待上限；插件须自行停止非守护后台线程。
- `/memory` 空闲时显示当前引擎并弹出操作菜单（切换引擎；外置引擎附「引擎配置」），运行中只显示状态；外置没有 `read` 就不显示条目数。引擎选择只保存，不构造候选插件，不重启。
- 引擎可声明 `config_specs()` / `apply_config(values)`（均为可选方法）：前者列出可调项（键 `section.field`、类型、范围/可选值、当前值、是否密钥），宿主据此渲染 `/memory config` 并校验输入；后者把键值写进引擎自己的配置文件。两者缺失即没有配置面，内置记忆无此协议。

- 宿主模型显式 opt-in 交付：`protocol.py` 定义 `HostModels(chat, embed)`；`registry.get_engine` 仅在工厂显式声明 `accepts_host_models = True`（或模块级 `ACCEPTS_HOST_MODELS = True`）**且**签名显式含具名参数 `host_models`（明确排除 `**kwargs`）时才交付 `memory` / `memory_embed` 角色凭据；其余插件仅收 `data_dir`。服务化 miniviking 不接收 `HostModels`，使用引擎根 `config.toml` 自持模型配置；旧进程内插件能力保持不变。

### 共享 miniviking 服务

- `aaa` 通过 `aaa.memory.service_client.ServiceClient` 连接共享引擎：POSIX Unix domain socket / Windows named pipe，长度前缀 JSON-RPC 2.0；按需拉起 `python -m miniviking serve --engine-root <root>`，客户端断开不停止共享引擎。
- engine root 默认 `~/.aaa/engine/`（尊重 `AAA_BASE_HOME`），`engine-client.toml` 的 `[engine].root` 可覆盖；每个规范化 engine root 持独占锁，同一根仅一个活跃实例。`miniviking serve` 在根已被占用时报告并退出。
- 引擎根布局为 `vault/<account>/<user>/memories/`（用户认知）与 `vault/<account>/<user>/agents/<agent>/`（交互记忆、会话、资源、技能与 journal）；`policy.toml` 保存按 Agent 的读取/贡献权限；`state.sqlite3` 保存派生索引与持久任务。旧 URI `viking://<user>/<agent>/<kind>/<rel>` 作为 default 账号兼容别名解析。
- `status` RPC 返回实际蒸馏状态（`distill.status` / `distill.reason`，兼容顶层 `distill_status` / `distill_reason`）与 `embedding` 运行状态；`service_client.parse_distill_status` 统一映射为「已启用 / 机械摘要 / 未知」（旧服务缺字段显示未知）并对原因做凭据脱敏。
- `aaa.memory.migration` 迁移旧 per-Agent miniviking 数据：只删除旧 `<memory.data_root>/miniviking` 子树，保留同根其他 in-process 外置引擎；任务载荷与 URI 重绑到新命名空间；迁移前按各 Agent 的 `config.toml`/`secret.yaml` 解析旧 `llm.inherit=true`（`memory` 角色）与 `embedding.provider="host"`（`memory_embed` 角色），物化为共享引擎 `config.toml` 的显式 `inherit=false` / `provider="api"` 配置，无法解析或非 OpenAI 兼容协议时在复制和停引擎前报告并停止；多 Agent 配置不一致时非交互调用报告差异并停止，CLI 交互迁移逐项选择统一值，取消保持旧数据不动。`aaa uninstall` 停止并删除默认及配置的 miniviking engine root，第三方服务记录只删 aaa 侧。
- 用户认知准入：`viking_remember` 等工具默认只写 Agent 交互命名空间；服务客户端提供 `remember_user` / `delete_agent` / `access_get` / `access_set`，以及 `cognition_*` / `promote` / `block_*` 接口。`/memory cognition [list|delete|edit|resolve|export|import|promote]` 管理用户认知，`/memory access` 管理按 Agent 的读取/贡献权限，`/memory block` 管理禁记词表；`viking_remember` 仅默认写实例记忆，提升需显式确认。冲突认知保留为 `conflict` 状态不参与召回，确认 keep 时同范围旧认知标记 `superseded`；变更记录写入用户认知目录 `changes.jsonl`，删除 Agent 时脱敏来源引用。敏感凭据在存储/日志前脱敏，禁记指令与词表在观察持久化和记忆写入前拦截；`retrieval.enable` 仅对 `memory_type=event` 的召回做时间衰减，默认关闭且不自动删除。
