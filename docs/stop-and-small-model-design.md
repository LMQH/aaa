# 停止传输中止、超时治理与小模型适配设计

状态：已实施（2026-12-25 完成 Part A 与 Part B 两段实现与回归验证）。

## 一、背景与目标

本设计覆盖两项联动改进：

1. **第 16 项深化（可中止模型传输层 + 停止态细化）**：在已落地的前台工具子进程与后台任务取消基础上，补齐模型在途 HTTP 请求（prefill 等待、流式停顿）的亚秒级中止，并消灭底层 SDK 与 Agno 的双重重试，同时细化停止期间的活动行文案。
2. **第 18 项（超时治理 + 小窗口自适应 + 小模型适配模式）**：放宽过紧的默认模型超时并拆分为分项超时，修复小上下文窗口下的压缩阈值退化问题，并新增全局「小模型适配模式」三态开关，使本地/小参数推理模型开箱即用。

**严格遵守的核心红线**：
- **Agno 拥有执行路径**：所有能力均通过 Agno 公开装配点（`http_client`、`max_retries`、`client_params`、`Compaction`、`offload_tool_results=ResultStore(...)`、`tools`、`skills`、`instructions`、`tool_call_limit`）与 `aaa` 自有层实现，不覆写 `Model.response/response_stream/invoke_stream`，不自建循环。
- **安全边界零降级**：权限模式三档、审批偏好、OS 沙箱与危险命令守卫在小模型适配模式下 100% 原样生效。

---

## 二、Part A：可中止模型传输层与停止态细化

### 2.1 消灭双重重试

- OpenAI SDK 与 Anthropic SDK 默认 `max_retries=2`，与 `model.retries`（默认 `2`）叠加会造成最坏 3×3=9 次重试，并拖慢取消退出。
- `model/provider.py` 中 `build_model` 与 `build_title_model` 显式向底层 SDK 透传 `max_retries=0`（OpenAI 系走 `max_retries=0`，Anthropic 经 `client_params={"max_retries": 0}`），重试次数完全由 `model.retries` 单一控制。

### 2.2 按运行隔离的可中止传输层（`src/aaa/model/transport.py`）

- **`CancelScope`**：
  - 每个交互轮次持有独立的 `CancelScope`，经 `contextvars.ContextVar` 绑定到执行线程（不跨会话/并发任务串扰）。
  - `register(sock)` / `unregister(sock)` 仅记录**此刻正在执行阻塞 I/O 的 socket**。
  - `abort()` 将作用域置为已取消，并对已登记的活跃 socket 调用 `sock.shutdown(socket.SHUT_RDWR)`，立即唤醒阻塞的 `recv`/`send`。
  - **FD 安全不变量**：外部线程绝不调用 `socket.close()` 或 `client.close()`，避免跨线程释放 FD 被内核回收给 SQLite 等文件导致跨写损坏；FD 释放完全由原 worker 线程在 `finally` 路径完成。
- **`build_abortable_http_client(timeout)`**：
  - 先以常规 `httpx.Client(timeout=timeout)` 构造客户端，完整保留 `HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY`/`NO_PROXY` 与证书等环境变量配置。
  - 对 `client._transport` 及 `client._mounts` 中的每个 `httpx.HTTPTransport` 安装薄包装：
    1. 将其 `httpcore` 连接池的 `_network_backend` 包装为 `TrackedSyncBackend`，其创建的每个连接（含 `start_tls` 升级后的 TLS 连接）均返回 `TrackedSyncStream(httpcore.NetworkStream)`；每次 `read`/`write`/`start_tls` 前后动态向当前 `CancelScope` 登记与摘除底层 socket（天然兼容 HTTP keep-alive 连接复用）。
    2. 包装 `handle_request` 与返回流的 `__iter__`：
       - 请求前作用域已取消，或请求/读流中因 `shutdown` 抛出 `httpx.HTTPError` 且作用域已取消时，清理流后在 worker 线程抛出 `KeyboardInterrupt`，直达 Agno `agent/_run.py` 原生 `except KeyboardInterrupt:` 分支（与 `RunCancelledException` 走完全一致的 `_handle_run_cancellation` + `cleanup_and_store` + `RunCancelledEvent` 收尾，0 次重试、0 秒 sleep）。
    3. 防御式降级：若底层 `httpx`/`httpcore` 结构变化导致无法挂载追踪器，记 debug 日志并回退为原样客户端，绝不破坏正常请求。
- **协议与执行路径边界**：
  - OpenAI 全家（`openai`、`openai-completions`、`deepseek`、`moonshot`、`dashscope`、`minimax`、`openrouter`、`siliconflow`、`glm`）与 Anthropic（`Claude`）在同步模型构造路径启用可中止 `httpx.Client`。
  - 后台异步委派 / Workflow 走 `arun()`，依赖 `asyncio.Task.cancel()` + `acancel_run`；异步子模型不注入同步 `httpx.Client`，避免 SDK 类型告警。
  - Gemini（`google-genai`）不暴露标准 `http_client` 装配口，保持既有协作式取消边界。
  - 宿主压缩（`/compact` 与自动 handoff）保持既有「不可取消、普通输入排队」语义，受超时边界保护。

### 2.3 Controller 与停止态提示细化

- `Controller.start()` 为本轮创建 `CancelScope` 存入 `handle["cancel_scope"]`；`cli/run.py` 的 `stream_run` 在运行期间激活该作用域。
- 立即打断（`Controller.cancel()` 或温和插话升级）立即触发 `cancel_scope.abort()`、`agent.cancel_run(run_id)` 与后台清理。
- 温和插话（`stop_and_send`）保持「当前工具结束后打断」的既有语义，仅在升级为原生取消时触发 `cancel_scope.abort()`。
- 活动行 `phase == "stopping"` 文案细化：
  - 温和插话等工具边界：`等待 <tool> 结束后打断并发送… · Xs（Esc 立即打断）`（无当前工具名时为 `等待当前步骤结束后打断并发送… · Xs（Esc 立即打断）`）
  - 立即停止且正在执行工具：`正在停止（终止 <tool>）… · Xs`
  - 立即停止且处于模型等待/流式/思考：`正在停止（断开模型连接）… · Xs`
  - 其它阶段：`正在停止… · Xs`

---

## 三、Part B：超时治理、小窗口自适应与小模型适配模式

### 3.1 超时治理（`config/settings.py` + `model/provider.py`）

- `model.timeout` 默认值从 `120` 提升至 **`600`** 秒（与 OpenAI/Anthropic SDK 默认读超时一致）。
- `model/provider.py` 将单值超时换算为分项 `httpx.Timeout`：
  - `connect = min(15.0, timeout)`（连不上快速失败）
  - `read = float(timeout)`（prefill 与长思考读超时）
  - `write = min(60.0, timeout)`
  - `pool = min(30.0, timeout)`
- `goal.judge_timeout` 默认值从 `30.0` 提升至 **`60.0`** 秒。

### 3.2 小窗口 5 件套自适应（`context/params.py` + `runtime/agent.py`）

按当前模型有效上下文窗口 `W` 自动缩放，128k 及以上大窗口行为与现行 100% 一致：

1. **压缩阈值 `compact_threshold(W, settings)`**：
   - `effective_reserve = min(reserve, int(W * 0.25))`
   - `threshold = max(1, W - max(int(W * (1.0 - ratio)), effective_reserve))`
   - 效果：16k → `12,288`（75%），32k → `24,576`（75%），128k+ → 85%（不变）。
2. **压缩摘要预算 `compaction_budget(settings, window=W)`**：
   - 传入 `window` 时封顶：`min(budget, max(1024, int(W * 0.20)))`；128k+ 保持 `10,000`。
3. **保留尾轮数 `history_runs(settings, window=W)`**：
   - `W <= 32_768`: `min(n, 4)`；`W <= 65_536`: `min(n, 8)`；`W > 65_536`: `n`（默认 `15`）。
4. **工具结果落盘 `ResultStore`**：
   - `W <= 32_768`（或小模型适配模式激活）：`threshold_chars=4_000, preview_chars=600`
   - `W <= 65_536`：`threshold_chars=8_000, preview_chars=800`
   - `W > 65_536`：`threshold_chars=16_000, preview_chars=1_200`（Agno 默认）
5. **`AGENTS.md` 注入上限**：
   - `W <= 32_768`（或小模型适配模式激活）：`min(cap, 2_000)`
   - `W <= 65_536`：`min(cap, 4_000)`
   - `W > 65_536`：`cap`（默认 `8_000`）

### 3.3 本地模型窗口探测与防误判（`config/loader.py` + 向导）

- `probe_models(base_url, api_key)` 除读取 OpenAI 兼容 `/models` 字段外，补充探测：
  - **LM Studio**：`/api/v0/models` 的 `loaded_context_length` / `max_context_length`；
  - **Ollama**：当 `/v1/models` 未返回窗口时，请求同主机 `/api/show` 读取 `model_info.*context_length`（短超时、失败静默兜底）。
- 本地预置向导未探测到窗口时，明确提示建议填写真实加载窗口（如 `32768`），避免静默落回 1M 默认值。

### 3.4 全局「小模型适配模式」开关

- **配置键**（归 `/config`「模型与上下文」页，走 `APPLY_RUNTIME` 立即重建生效）：
  - `model.small_model_mode`（常用区）：`auto` / `on` / `off`，默认 **`auto`**（窗口 `<= model.small_model_window_threshold` 时自动启用，大窗口自动保持完整模式，零手操；大窗口小参数模型可切 `on` 强开；不需要裁剪可切 `off` 关闭）。
  - `model.small_model_window_threshold`（高级区）：默认 **`32_768`**（`minimum=4_096`）。
  - `model.small_model_tool_call_limit`（高级区）：默认 **`20`**（`minimum=0, maximum=500`，`0` 表示不限）。
- **激活时的精确行为（6 项）**：
  1. **工具精简为核心单兵集**：保留文件 8 工具 + `run_shell_command`（Windows 含 `run_powershell`）+ 用户显式开启的记忆/知识库工具；停装委派、Workflow、Todo、后台作业（`job_output`/`job_kill`）、MCP、非核心扩展工具与网页搜索。若当前角色显式声明 `role.tools` 白名单，仍在裁剪后按角色交集过滤。
  2. **技能仅手动触发**：不向 Agno 传自动技能索引（省去 `<skills_system>` 与 3 个技能读取工具的固定 token），但保留用户显式 `$<技能名>` / `¥<技能名>` 触发的宿主展开路径。
  3. **紧凑系统提示词**：启用 `src/aaa/runtime/prompts/SYSTEM-compact.md`（核心身份 + 当前权限档位一句话约束 + 核心工具铁律）；`AGENTS.md` 上限收紧至 `2,000` 字符；跳过扩展提示词块。
  4. **输出与上下文预算收紧**：`ResultStore(4_000 / 600)`、`file_max_lines=min(cfg, 400)`、`file_max_length=min(cfg, 20_000)`、`shell_tail=min(cfg, 40)`，叠加小窗口 5 件套自适应。
  5. **防死循环兜底**：当 `model.small_model_tool_call_limit > 0` 时，向 Agno `Agent` 传入 `tool_call_limit`。
  6. **后台辅助不抢槽**：
     - 小模型适配模式激活时，若 `prediction` 目标未独立绑定外部非本地快模型，则自动跳过输入预测；
     - 非小模型模式下，若 `prediction` 与当前主 `chat` 指向同一个本地端点（`local` / `localhost` / `127.0.0.1`），同样自动跳过 `prediction`；`recap` 保留。
- **透明展示**：
  - 启动信息、切模型/切开关反馈、`/status` 与 `/insight` 如实标出小模型适配模式状态与触发方式（`auto`/`on`）。

---

## 四、验收标准

### Commit 1（Part A）
- 单测 + 本地假 HTTP 服务器真实集成验证：
  - 卡死 prefill（8s 不返响应头）与卡死 SSE 流（返首块后卡 8s），触发取消后均在 `< 0.5s` 内完整结束，`requests == 1`（0 重试），Agno 发出 `RunCancelledEvent`；
  - 取消后同一 `httpx.Client` 连接池立刻发起下一轮正常请求成功；
  - 并发双请求中取消 A 不影响 B；
  - `build_model` / `build_title_model` 向 OpenAI/Anthropic 均透传 `max_retries=0`；
  - 停止态活动行文案按阶段正确展示；
  - 既有测试与 `ruff` 全通过。

### Commit 2（Part B）
- `model.timeout=600` 分项超时与 `goal.judge_timeout=60` 生效；
- 8k/16k/32k/64k/128k 窗口下 5 件套精确值单测通过；
- Ollama `/api/show` 与 LM Studio `/api/v0/models` 探测单测通过；
- `model.small_model_mode`（`auto`/`on`/`off`）全行为单测通过（核心工具数、保留记忆/知识库、隐藏技能索引但保留 `$skill`、紧凑提示词、工具上限与 `ResultStore`、`tool_call_limit`、权限与沙箱零降级）；
- 本地同端点跳过 `prediction`、独立非本地 `tiny` 不跳过单测通过；
- `/config` 键全覆盖与现有离线回归全通过。
