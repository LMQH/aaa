# 第三方服务化记忆引擎接口契约 v1

状态：**已实现（v1）**。owner 于 2026-12-17 确认并按本文实施；实现范围、能力对等和安全边界以 [`docs/memory-engine-design.md`](memory-engine-design.md) 为准。本文件定义第三方服务接入的字段级契约，不改变 miniviking 本地服务与 in-process 插件协议。

## 1. 范围与非目标

适用于两类接入：

- **声明式服务**：aaa 按服务记录中的 endpoint 通过本地 IPC 或 HTTP(S) 连接实现本协议的服务，不需要 Python 插件。
- **`aaa.memory_services` 插件**：用于自定义能力扩展、专有配置项或非标准传输；插件是受信任的进程内代码，不是沙箱。

不在 v1 内：

- 不向服务传递 aaa 模型凭据（`HostModels`）；服务自持模型配置与 Key。
- 不自动启动、停止、重启或升级第三方服务；服务生命周期由用户或部署方管理。
- 不管理第三方账号、TLS 证书或密钥轮换。
- `cognition_*`、`access_*`、`block_*`、`promote` 等用户认知治理 RPC 是 miniviking 本地服务扩展，不属于通用 v1 方法集；第三方服务不得依赖 aaa 调用这些方法。
- 不把服务返回的文本、工具声明或配置说明当授权事实；授权由服务端和宿主各自执行。

## 2. 传输与逻辑消息

### 2.1 逻辑信封

使用 JSON-RPC 2.0：

- 请求：`{"jsonrpc":"2.0","id":<string|int>,"method":<string>,"params":{...}}`。
- 响应：`{"jsonrpc":"2.0","id":<same>,"result":<any>}` 或 `{"jsonrpc":"2.0","id":<same>,"error":<Error>}`。
- `params` 必须是 JSON 对象；不支持位置参数、通知、批量请求或流式响应。
- `id` 必须非空且为字符串或整数；服务原样回传。客户端每次连接使用递增 id。
- 消息为 UTF-8 JSON；未知字段忽略，未知能力忽略；未知方法返回 `-32601`。
- 单条消息或 HTTP 请求体默认上限为 32 MiB；握手可由服务声明更小的 `limits.max_request_bytes`。超过上限返回 `-32019`（HTTP 413）。

### 2.2 本地 IPC

服务记录 `endpoint` 使用以下显式 scheme：

- POSIX：`unix:///absolute/path.sock`。使用 4 字节大端长度前缀 + UTF-8 JSON 帧；socket 文件由服务创建并限制为当前 OS 用户可访问（建议 0600）。
- Windows：`npipe://./pipe/<name>`，映射到 `\\.\pipe\<name>`。沿用现有 `aaa.memory.local_ipc` 的 `multiprocessing.connection` 字节消息 framing，载荷为 UTF-8 JSON。
- 本地连接不携带 Bearer Token；依赖 OS 用户权限，同一 OS 用户内的进程可信，不防御同用户恶意进程。
- 本地 IPC 不得监听 TCP 端口。

### 2.3 HTTP(S)

- `endpoint` 是基础 URL，如 `https://memory.example.test` 或 `https://host:8443/base`；客户端去掉末尾 `/` 后拼接 `/v1/rpc` 发起 `POST`。
- 请求头必须为 `Content-Type: application/json; charset=utf-8` 和 `Accept: application/json`；启用认证时附 `Authorization: Bearer <token>`。
- 响应为 JSON-RPC 对象；不跟随 3xx 重定向；不接受分块流式结果；一次 HTTP 请求只对应一条 JSON-RPC 请求。
- 仅允许 `POST /v1/rpc`；其他路径或方法返回 HTTP 404/405（可带 JSON-RPC 错误）。
- 客户端连接超时默认不超过 3 秒且不超过该操作的宿主超时；请求超时使用宿主配置：召回 `memory.recall_timeout`、观察 `memory.observe_timeout`、工具与配置 `memory.tool_timeout`、关闭 `memory.close_timeout`。
- 非回环地址携带凭据或记忆内容时必须使用 HTTPS；非回环 `http://` 在服务记录 `insecure_http=false`（默认）时拒绝连接。`insecure_http=true` 只用于显式测试配置，启用时在状态与日志明确告警。
- TLS 证书校验默认开启；aaa 不提供自定义 CA 管理；证书校验失败视为 `unavailable`，不得静默降级为明文。
- HTTP 状态映射：

| HTTP 状态 | 含义 | JSON-RPC 错误码 |
|---:|---|---:|
| 200 | 合法 JSON-RPC 响应（可含应用错误） | 按 error 对象 |
| 400 | 非法 HTTP/JSON 或信封格式 | `-32700` / `-32600` / `-32602` |
| 401 | 缺少或无效 Bearer 认证 | `-32012` |
| 403 | 已认证但身份/操作无权限 | `-32013` |
| 413 | 请求体超限 | `-32019` |
| 429 | 限流 | `-32018` |
| 503 | 服务暂不可用 | `-32016` |
| 其他 5xx | 服务内部错误 | `-32603` |

## 3. 握手、版本与能力

### 3.1 `handshake`

请求：

```json
{
  "jsonrpc": "2.0",
  "id": 1,
  "method": "handshake",
  "params": {
    "protocol": "aaa-memory-service",
    "protocol_version": 1,
    "client": {"name": "aaa", "version": "0.2.0"},
    "capabilities": ["recall", "observe", "read"],
    "shared_resources": {"models_dir": "/home/user/.aaa/engine/models"}
  }
}
```

响应 `result`：

```json
{
  "protocol": "aaa-memory-service",
  "protocol_version": 1,
  "server": {"name": "example-memory", "version": "1.4.0"},
  "capabilities": ["recall", "observe", "read", "health", "status"],
  "limits": {"max_request_bytes": 33554432}
}
```

字段规则：

- `protocol` 规范值为 `aaa-memory-service`；`protocol_version` 为整数，v1 固定为 `1`。`client`、`server` 的 `name`/`version` 为非空字符串。
- 客户端可发送 `capabilities`（自身支持的方法名，忽略未知值）；服务必须返回实际支持的 `capabilities`。
- `shared_resources.models_dir` 是可选的本机只读模型目录声明，仅本地同机服务可自愿读取；远程服务忽略该字段。不得在协议中传递任何 aaa 模型 Key、渠道配置或 `HostModels`。
- 客户端在握手结果缺少 `protocol_version`、`protocol_version != 1` 时拒绝使用该服务，返回 `-32010` 语义的不兼容状态；服务返回错误 `-32010` 时携带 `data.supported = [1]`。客户端只使用服务声明且自己需要的可选能力；未知字段和能力忽略。
- `recall` 是唯一必需能力。能力名固定为：`recall`、`observe`、`read`、`tools`、`call_tool`、`prompt_block`、`config_specs`、`apply_config`、`health`、`status`、`shutdown`（后述）。
- `tools` 声明必须同时声明 `call_tool`；`apply_config` 必须同时声明 `config_specs`。缺失相应方法时客户端视为不兼容并拒绝该能力，不静默忽略。
- `shutdown` 仅为 aaa 管理的本地服务保留；aaa 对第三方服务不调用 `shutdown`。客户端 `close` 只断开连接，不发送停止服务的 RPC。

## 4. 身份

所有需要身份的方法使用统一对象：

```json
{
  "account_id": "default",
  "user_id": "default",
  "agent_id": "agent-instance-id",
  "session_id": "session-id-or-null",
  "run_id": "run-id-or-null"
}
```

- `account_id`、`user_id`、`agent_id` 必须是非空字符串（最长 256 UTF-8 字符，不含 NUL 或控制字符）；`session_id`、`run_id` 为字符串或 `null`。
- aaa 从可信运行上下文填入身份；`account_id` 默认 `default`，可由服务记录 `account_id` 覆盖；`user_id` 来自 Agent 的 `memory.user_id`（空值按 `default`）；`agent_id` 是实际 Agent 实例标识，不使用共用角色名代替。
- 服务端必须对请求身份做自身授权校验。Bearer Token 只认证连接，不能证明三元组合法；远程服务必须按自身令牌/账号映射拒绝越权身份。服务端不得把模型工具参数中的身份字段当作覆盖请求身份的依据。
- `session_id`、`run_id` 只用于来源、幂等和运行关联，不是隔离授权维度。

## 5. 方法

### 5.1 `recall`（必需）

参数：

```json
{
  "query": {
    "text": "string",
    "identity": {"account_id": "default", "user_id": "default", "agent_id": "a", "session_id": null, "run_id": null},
    "limit": 5
  }
}
```

- `text` 非空字符串；`limit` 为 1..100 的整数，默认 5。
- 结果：`MemoryEntry[]`，没有命中返回 `[]`。按引擎返回顺序作为相关性顺序；宿主再按自己的预算截断。

`MemoryEntry` 字段（未列出的可选字段为 `null` 或空）：

| 字段 | 类型 | 说明 |
|---|---|---|
| `memory` | string | 召回文本；宿主渲染和预算裁剪 |
| `memory_id` | string | 稳定标识；可为空 |
| `topics` | string[] | 主题标签 |
| `updated_at` | int 或 null | Unix 秒时间戳 |
| `score` | number 或 null | 引擎给出的相关性分数 |

调用失败、超时或空结果是宿主可降级事件；宿主不能因为召回失败阻断对话。

### 5.2 `observe`

参数：

```json
{
  "observation": {
    "query": "user message",
    "answer": "assistant answer",
    "identity": { "...": "同上" },
    "idempotency_key": "optional-idempotency-key"
  }
}
```

- 结果：`null`。
- `idempotency_key` 可选；若省略且 `identity.run_id` 非空，服务必须使用 `identity.run_id` 作为幂等键；两者都缺失时不承诺去重。相同身份的相同幂等键重复提交必须返回成功 `null` 且不得重复写入/排队。
- `observe` 在宿主每轮完成后调用一次，失败不回滚会话；服务应尽快返回，后台工作由服务自己负责。

### 5.3 `read`

参数：`{"identity": {...}, "limit": 10, "page": 1}`。

- `limit` 为 1..100 的整数，默认 10；`page` 为 >=1 的整数，默认 1。
- 结果：`{"entries": [MemoryEntry...], "total": <非负整数>}`。
- 未声明 `read` 能力时客户端不调用；声明后若请求页越界可返回空 `entries` 与真实 `total`。

### 5.4 `tools`

参数：`{}`。结果：工具声明数组。

```json
{
  "name": "search_notes",
  "description": "搜索用户笔记",
  "parameters": {"type": "object", "properties": {}},
  "read_only": true,
  "requires_confirmation": false
}
```

- `name` 必须匹配 `^[A-Za-z0-9_-]{1,64}$`，不得重复，不得使用宿主保留名（当前为 `read_result`、`search_result`、`update_user_memory`、`update_session_state`、`run_shell_command`、`run_powershell`）；冲突或非法声明在启动期使宿主将记忆引擎降级关闭，不静默丢弃。
- `parameters` 必须为 JSON Schema `type: object` 对象或 `null`；缺省为无参数。
- `read_only`、`requires_confirmation` 必须是布尔值；`requires_confirmation=true` 的工具由 aaa 在调用前走现有确认流程，服务端不能自行绕过确认。

### 5.5 `call_tool`

参数：`{"name": "<工具名>", "arguments": { ... }, "identity": {...}}`。

- `arguments` 为 JSON 对象；结果：字符串或 `null`（`null` 按空字符串处理）。
- 宿主只调用已声明工具名；服务端必须校验参数、身份和操作权限。调用失败以错误响应或文本返回，宿主将超时/异常转成 `Error: <类型>` 文本，不打断执行循环。
- 宿主不自动重试带副作用的工具调用；`call_tool` 不保证幂等。

### 5.6 `prompt_block`

参数：`{}`；结果：字符串。服务提供静态使用说明，宿主原样追加到 system prompt；空字符串表示无提示块。提示块不得包含动态身份或要求宿主绕过安全规则的内容。

### 5.7 `config_specs` 与 `apply_config`

`config_specs` 参数 `{}`，结果：配置项声明数组。每项字段：

| 字段 | 类型 | 约束 |
|---|---|---|
| `key` | string | `section.field`，两段均匹配 `^[a-z][a-z0-9_]*$`；同一响应内唯一 |
| `section` | string | 可选；缺省为 `key` 的第一段 |
| `type` | string | `str`、`int`、`float`、`bool` 之一 |
| `current` | 任意 | 必须与 `type` 一致；`secret=true` 时允许返回实际值供受保护的客户端显示，但客户端必须遮蔽显示且不得写入日志 |
| `description` | string | 可选 |
| `minimum` / `maximum` | number 或 null | 仅数值类型可设；同一项满足 `minimum <= maximum` |
| `choices` | scalar 数组或 null | 非空时 `current` 必须是其中一项；仅标量选项 |
| `secret` | bool | 缺省 `false` |

`apply_config` 参数：`{"values": {"section.field": <值>}}`；结果：`null`。服务必须：

- 只接受自己 `config_specs` 声明过的键，并按类型、范围、`choices` 校验；未知键或非法值返回 `-32602`。
- 原子写入自己的配置文件，不返回密钥值；失败时不部分落盘。
- 配置何时生效由服务自己定义；`/memory config` 提示“重启或服务生效”语义，第三方服务的重启由用户/部署方负责。宿主不自动重启第三方服务。

### 5.8 `health`、`status`、`shutdown`

- `health`：参数 `{}`；结果 `{"status":"ok","protocol_version":1,"server":{"name":"...","version":"..."}}`。可选、只读；用于连接测试和状态探测。
- `status`：参数 `{}`；结果 `{"state":"ready|degraded|starting","protocol_version":1,"server":{...}}`；可附加不敏感诊断字段。可选、只读。
- `shutdown`：参数 `{}`；结果 `null`。仅对 aaa 管理的本地服务有效；第三方服务若声明该能力，aaa 的连接关闭、卸载和失败降级仍不得调用它，服务生命周期由部署方负责。
- `close` 不是 JSON-RPC 方法：aaa 的 `close()` 只关闭本客户端连接/释放资源，不向第三方服务发送停止请求。

## 6. 错误

错误对象：

```json
{
  "code": -32013,
  "message": "身份无权访问该命名空间",
  "data": {
    "category": "permission",
    "retryable": false,
    "details": {}
  }
}
```

- `message` 必须脱敏，不得包含 Token、API Key、完整记忆内容或宿主凭据；`details` 同样不得含敏感信息。
- `data` 是约定的扩展错误字段，缺失时客户端按 `code` 降级；`category` 取 `protocol`、`auth`、`permission`、`validation`、`conflict`、`unavailable`、`rate_limit`、`internal`、`unsupported`；`retryable` 是布尔值。
- 标准 JSON-RPC 码：`-32700` parse error、`-32600` invalid request、`-32601` method not found、`-32602` invalid params、`-32603` internal error。
- v1 应用码：

| code | category | 含义 | 默认 retryable |
|---:|---|---|---|
| `-32010` | `protocol` | 不兼容的协议版本；`data.supported` 列出支持版本 | false |
| `-32011` | `unsupported` | 未声明的能力/方法 | false |
| `-32012` | `auth` | 缺少或无效 Bearer 认证 | false |
| `-32013` | `permission` | 身份/操作无权限 | false |
| `-32014` | `validation` | 资源、页或参数不存在/不合法 | false |
| `-32015` | `conflict` | 幂等冲突或状态冲突 | false |
| `-32016` | `unavailable` | 服务暂不可用/降级 | true |
| `-32018` | `rate_limit` | 限流；可带 `retry_after_seconds` | true |
| `-32019` | `validation` | 请求体或帧过大 | false |

- 客户端只对 `retryable=true` 且本身幂等的读操作（`handshake`、`health`、`status`、`recall`、`read`、`config_specs`）做有限重试；`observe` 必须带幂等键，`call_tool`、`apply_config`、`shutdown` 不自动重试。
- 服务不可达、TLS 校验失败、握手不兼容或超时：宿主将记忆以关闭状态降级，不阻断对话，保留用户保存的 `memory.source`，并在启动状态与 `/memory` 显示脱敏原因。

## 7. `engine-client.toml` 服务记录

全局配置文件默认 `~/.aaa/engine-client.toml`（尊重 `AAA_BASE_HOME`，0600），与现有 `[engine]` 共存：

```toml
[engine]
root = "~/.aaa/engine"
auto_start = true

[services.example]
endpoint = "https://memory.example.test"
auth = "bearer"
token = "secret-token"
account_id = "default"
insecure_http = false
```

字段规则：

- 服务 id 匹配 `^[a-z0-9][a-z0-9_-]*$`，不得为保留名 `miniviking`；重复表名由 TOML 解析器拒绝。
- `endpoint` 支持 `unix:///...`、`npipe://./pipe/...`、`http://...`、`https://...`；具体 scheme 校验在 add/test/connect 时执行。
- `auth` 为 `none`（默认）或 `bearer`；`bearer` 要求非空 `token`。`token` 只存本文件（0600），界面、状态、日志和错误信息必须脱敏；编辑记录时留空表示保持原 token。
- `account_id` 可选，默认 `default`；非空字符串，最长 256 字符，不含 NUL/控制字符。
- `insecure_http` 缺省 `false`；非回环 `http://` 默认拒绝；仅显式测试可置 `true`，启用时显示不安全警告。
- 服务记录不保存服务启动命令、模型凭据、数据目录或进程管理信息；aaa 不托管第三方服务。
- `aaa uninstall` 删除 `engine-client.toml` 中的服务记录与 token（文件位于 `~/.aaa`，随卸载清理），不停止、不删除第三方服务的数据与模型。
- `/memory service add|list|edit|remove|test` 是管理入口：
  - `add` 校验 id/字段并原子写入；`list` 列出 id、endpoint 摘要、auth 状态（不显示 token）、account 覆盖；`edit` 只修改显式给出的字段，未给出的 token 保留；`remove` 只删 aaa 记录；`test` 执行握手，若声明 `health` 再调用健康检查，不写入记录或第三方状态。
- `/memory engine` 仍以 `external:<id>` 选择服务；启用不自动创建记录、不自动启动服务。

## 8. `aaa.memory_services` 插件接口

### 8.1 发现与静态元数据

发现阶段不导入或执行插件代码：

- 本地插件文件：`$AAA_BASE_HOME/memory_services/<id>.py`；文件名 stem 即 id，必须匹配服务 id 规则（`miniviking` 禁止）。
- 安装包 entry point：group `aaa.memory_services`，entry point name 为 id。
- 可选本地 sidecar `$AAA_BASE_HOME/memory_services/<id>.toml`，只作为静态展示元数据读取，不执行代码：

```toml
id = "example"
name = "Example Memory"
version = "1.0.0"
description = "Example service plugin"
```

若 sidecar 存在但 `id` 与文件名不一致、字段类型错误或 TOML 损坏，该插件在列表/启动时报告配置错误并拒绝加载，不静默使用损坏元数据。sidecar 不声明能力；能力以插件返回对象/服务握手为准。entry point 插件的展示名和版本从安装包元数据读取，不导入模块。
- `aaa` 发现只返回 `{id, source: "file"|"entry_point", name?, version?, description?}`，不调用工厂、不导入模块、不连接服务。

### 8.2 加载与工厂

选中后加载：

- 本地 `.py` 必须导出可调用 `SERVICE`；entry point 指向的 callable 即工厂。
- 调用形式：`SERVICE(service_config)`，其中 `service_config` 是只读映射，包含该服务的 `id`、`endpoint`（若有）、`auth`、`token`（若有）、`account_id`、`insecure_http` 及插件自定义字段；不传入 `host_models`、Agent、Agno 对象或宿主提示词模板。
- 工厂返回一个对象，实现现有 `src/aaa/memory/protocol.py` 的记忆引擎协议：必需 `recall(RecallQuery)`；可选 `observe(Observation)`、`read(identity, limit=..., page=...)`、`close()`、`tools()`/`call_tool(...)`、`prompt_block()`、`config_specs()`/`apply_config(values)`、`health()`、`status()`。缺少可选方法等价于不支持该方法。
- 插件自己负责非标准传输、认证和连接释放；不得自动启动、停止或升级第三方服务，不得把模型凭据传给第三方；插件是受信任的进程内代码，不提供沙箱。
- 宿主沿用现有超时、失败降级、工具确认和配置面语义；插件抛出的异常和超时不导致主进程崩溃。

### 8.3 名称冲突与解析顺序

`memory.source` 统一为 `external:<id>`：

1. `miniviking` 是保留名，始终路由 aaa 管理的共享 miniviking 服务客户端；服务记录和两类插件都不得使用该 id。
2. 服务记录 `<id>` 与 `aaa.memory_services` 插件 `<id>` 可组合：服务记录提供 endpoint/auth/token/account 等配置，插件提供自定义传输或扩展能力；两者同名不视为冲突。两者与 in-process `aaa.memory_engines` 插件同名时，在发现/启动/注册时返回明确冲突错误，不静默覆盖。
3. 只有服务记录时，使用通用本地/HTTP 服务客户端；存在 `aaa.memory_services` 插件（无论是否有服务记录）时，使用插件工厂并把服务记录作为 `service_config` 传入；否则回落到现有 `aaa.memory_engines` in-process 插件。
4. 同一类插件中本地文件优先于 entry point（沿用现有发现优先级），其余来源同名仍视为冲突。
5. 旧 `memory.source = external:miniviking` 保持兼容并路由共享服务客户端；旧进程内 miniviking 入口点已退役。

## 9. 生命周期、兼容与验收

- 第三方服务的启停、升级、数据备份、模型下载由服务部署方负责；aaa 只连接、握手、调用、关闭连接和展示状态。
- 握手版本或必需能力不兼容时只标记不兼容并降级记忆，不终止/重启/改写第三方服务；不兼容原因写入状态和日志（脱敏）。
- 服务端不将客户端声称的三元组直接视为授权事实；Bearer Token 与身份授权分离。
- 卸载 aaa 只删除 aaa 侧服务记录/token 和 `~/.aaa/memory_services` 文件；不停止/删除外部服务数据与模型；安装包 entry point 插件由包管理器自行处理。

实现该契约后的最小验收：

- mock HTTP(S) 服务覆盖握手、版本不兼容、能力缺失、`recall`/`observe`（同幂等键不重复）/`read`/`tools`+`call_tool`/`config_specs`+`apply_config`/`health`/`status`、错误码/重试语义与脱敏。
- 本地 IPC 服务覆盖 Unix socket / named pipe 地址解析、权限和断线重连；非回环 `http://` 拒绝、HTTPS 证书校验失败降级、远程 token 认证与 401/403 映射。
- 声明式服务记录 `add/list/edit/remove/test` 不泄露 token；`test` 不写记录；`external:<id>` 冲突拒绝且 `external:miniviking` 保持共享服务路由；卸载只删 aaa 记录。
- `aaa.memory_services` 本地文件和 entry point 发现不导入/执行代码；sidecar 损坏拒绝加载；加载后工具/提示块/配置面经宿主生效；不向插件传 HostModels。
- 第三方服务版本不匹配或不可用时记忆关闭降级、不阻断对话、不自动调用 `shutdown` 或重启服务。
