# 四层模型治理与思考强度设计

状态：**已实现（2026-12-07）**。本文件维护 `aaa` 四层模型治理、`llm`/`embedding` 双种类隔离、条目级思考强度、跨渠道账本归因与控制面分工的跨模块设计；单模块机制与不变量落位至各自 `DESIGN.md`，实施规格见 `docs/plans/model-slots-spec.md`（留存用于审核与校对）。

关联：`docs/architecture.md`、`docs/commands.md`、`docs/memory.md`、`docs/delegation-design.md`、`src/aaa/model/DESIGN.md`、`src/aaa/config/DESIGN.md`、`src/aaa/runtime/DESIGN.md`、`src/aaa/memory/DESIGN.md`、`src/aaa/knowledge/DESIGN.md`、`src/aaa/usage/DESIGN.md`、`src/aaa/cli/DESIGN.md`。

## 一、四层单向架构与两条核心宗旨

1. **档位管理与业务消费彻底解耦，按种类强类型隔离**：解析链严格单向——`任务消费 → 模型类型 → 模型清单表或具体模型 → 模型条目 → Provider`，无旁路。
2. **控制面单一入口**：渠道凭据归 `/provide`，模型切换、清单表、类型绑定与能力字典统一归 `/model` 家族（均不进 `/config`），`/config` 只留底层数值调优与无专属命令的设置。

| 层 | 职责 | 落盘与管理入口 |
| :--- | :--- | :--- |
| 1 模型源 | 渠道连接、密钥、模型条目（含 `kind`：`llm`/`embedding`，嵌入模型附 `dimensions`）与能力/价目档案 | `~/.aaa/secret.yaml` · `/provide` |
| 2 模型清单表 | 按种类分表：`llm` 三张（`fast` / `default` / `deep`）+ `embedding` 单张（`embedding`） | `~/.aaa/config.toml` `[model_tables.*]` · `/model list` |
| 3 模型类型 | 6 类固定用途，显式标注服务类型（`Agent` / `AI 服务`）与种类；绑定清单表或具体模型 | `~/.aaa/config.toml` `[model_types]` · `/model types` |
| 4 任务消费 | 主对话（含委派执行，按角色或委派定义可覆盖模型）、判定、记忆、基础功能、知识库与记忆向量化，由消费模块指定 | 零配置面 |

## 二、清单表与种类不变量（第 2 层）

- **`llm` 三表（`fast` / `default` / `deep`）**：每张表对用户是一条有序列表。首位有效项为主模型，失效按序顺延；仅 `Agent` 角色在运行期将剩余有效项作为 Agno 原生 `Agent(fallback_models=...)` 顺序候选（允许显式跨渠道候选）。每条模型项独立携带可选思考档 `thinking`。
- **`embedding` 单表（`embedding`）**：配置期按序取首位有效嵌入模型，**运行期严格禁止跨模型 fallback**（不同嵌入模型的向量维度与语义空间不兼容）；变更重启生效，换渠道、换模型或换维度即切换向量索引空间，旧数据不迁移也不自动删除。
- **跨种类强制隔离**：`llm` 表/模型类型拒收 `embedding` 模型，`embedding` 表/模型类型拒收 `llm` 模型。
- **空表回落语义**：
  - `default` 空/全失效 → 兜底 `secret.yaml` 默认 `llm` 模型；
  - `fast` 空/全失效 → 自动回落 `default` 表（未配置时静默，配置全失效时告警）；
  - `deep` 空/全失效 → 主动请求（`/model deep`、`--model deep`、新委派）直接拒绝并提示配置，绝不静默降级；但清空在用/已绑定 `deep` 或 `/provide` 删渠道致 `deep` 全失效时，保证正常运行优先，自动将指向 `deep` 的角色退回 `default` 表并落盘明示；
  - `embedding` 空/全失效 → 不造假默认，内置知识库降级关闭并提示。
- **主备能力差与跨渠道同名审计**：主模型 `vision` 或 `context_window` 强于候选、或跨渠道存在同名 `model_id` 时输出可见告警，绝不阉割主模型能力。

## 三、六类模型与消费边界（第 3 层）

| 服务类型 | 种类 | 模型类型 | 默认绑定 | 生效方式 | 关键边界 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| Agent | `llm` | `chat` | `default` 表 | `runtime` | `/model` 切换持久化更新 `chat`，跨会话生效且不改 `default` 表；`--model` 单次不写盘；委派默认解析 `chat`，可由 Agent 角色或委派定义的 `model` 覆盖 |
| AI 服务 | `llm` | `memory` | `fast` 表 | `runtime`（内置）/ `restart`（外置） | 仅取首位有效主模型，不自建重试循环 |
| AI 服务 | `llm` | `tiny` | `fast` 表 | `immediate` | 会话标题、空闲回顾与输入预测，无重试，失败静默降级 |
| AI 服务 | `llm` | `judge` | `fast` 表 | `immediate` | 工作模式判定与阻塞解除判断，独立调用，不带工具 |
| AI 服务 | `embedding` | `knowledge_embed` | `embedding` 表 | `restart` | 内置知识库索引按 `<provider>-<model>-<dimensions>-<身份哈希>` 无歧义隔离，仅支持 OpenAI 兼容端点 |
| AI 服务 | `embedding` | `memory_embed` | `embedding` 表 | `restart` | 外置记忆语义向量化；`miniviking` 本地 GGUF 归插件自管，保持 `aaa` 本体轻量 |

`subagent` 不再是模型类型：它是调用场景而不是模型能力，委派默认与主对话一样解析 `chat`；需要给委派换模型时用 Agent 角色或委派定义 `model` 指定表/具体模型。旧配置中的 `model_types.subagent` 读取时忽略并告警，不阻断启动。

## 四、外置记忆显式 Opt-In 交付

宿主向外置记忆插件交付 `HostModels(chat, embed)` 须同时满足双重显式条件：插件工厂显式声明 `accepts_host_models = True`（或模块级 `ACCEPTS_HOST_MODELS = True`），且签名包含具名参数 `host_models`（**明确排除仅靠 `**kwargs` 匹配的工厂**）。未同时满足的插件一律仅收 `data_dir`，零密钥泄露风险。`miniviking` 显式 opt-in，支持 `embedding.provider = local | host | api`，自身显式配置始终优先，遇非 OpenAI 兼容原生协议（如 `anthropic`/`gemini`）显式中文告警并安全降级。

## 五、受控条目级思考强度

统一 9 档枚举：`default` / `off` / `on` / `minimal` / `low` / `medium` / `high` / `xhigh` / `max`。`on` 表示开启思考、不指定强度：兼容端点（`openai-completions`/`openrouter`/`siliconflow`/`minimax`/`glm`）透传 `on`（适配 LM Studio 等只支持 `on`/`off` 的端点）；需枚举强度的协议映射默认档（`openai`/`gemini-3/4` → `medium`，`anthropic` → `medium` 预算 4096，`gemini-2.5` → 动态预算 `-1`）；开关型协议 `deepseek`/`moonshot` 传 `use_thinking=True`、`dashscope` 传 `enable_thinking=True`；映射附说明文字，兼容端点仍保持未验证风险提示。`default` 严格零注入；仅对经 Agno 实际请求载荷验证（`get_request_params()`）的协议/代际标 `supported=True`（`openai`、`deepseek`、`anthropic` 排除非思考模型、`dashscope`、`moonshot` 纯开关、`gemini` 按 2.5 `thinking_budget` 与 3/4 `thinking_level` 分流；此处「已验证载荷」指客户端请求体符合协议规格，不等价于远端厂商端点实网接受），其余兼容/聚合端点明确标示未验证并提示端点可能返回 400。模型身份始终保持 `ModelRef(provider, model_id)` 不变。

## 六、账本精确归因与原子保存

- **账本「未知不猜」**：正常轮次（`stream_run`）与 `/edit`、`/redo`（`stream_continue`）共用同一份归因元数据：`role_channels` 按角色独立记录渠道（含 `memory_model`），`model_channels` 仅记录唯一归属渠道——同一表内跨渠道存在同名 `model_id` 时显式写 `None`，账本据此记 `channel=None` / `cost_total=None`（未定价），绝不按主序猜。
- **保存前试构与写盘失败回滚**：`/model`、`/model list`、`/model types` 与 `/provide` 均先在内存按候选配置试解析并试构受影响执行体，通过后再先写盘、成功后才更新内存状态，单文件写盘失败绝不污染内存。`/provide` 删渠道触发 `deep` 自动回退涉及双文件（`secret.yaml` + `config.toml`）时，若第二步写盘失败自动以旧配置回写 `secret.yaml` 恢复，若回滚也失败则抛出明确部分落盘错误。重建判定基于实际解析结果（`effective_table`、`primary`、`fallbacks`），覆盖间接表依赖（如空 `fast` 回落 `default` 时修改 `default`）。非交互 `--mode json` 下启动选项失败（如 `--model deep` 空表）先输出结构化 `error` JSON 事件再以退出码 2 退出。
