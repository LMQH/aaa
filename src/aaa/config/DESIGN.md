# config — 配置

## 边界与目标

两个文件、两类事实：

- 路径布局集中在 `config/paths.py`：`~/.aaa/agent/agents/<标识>/` 是每个 Agent 的完整家目录，`~/.aaa/agent/roles/` 是共享角色库，`~/.aaa/agent/agents.json` 保存 Agent 注册表、编号计数与 Main Agent 指针；旧版根布局经一次确认迁移（仅保留 `secret.yaml` 与 `config.toml`）。
- `~/.aaa/.aaa-layout-migration/` 仅在迁移期间存在，迁移锁位于全局数据根的同级目录，进程退出后仍保留该锁文件；先在 `new/` 备好新目录，再将旧条目移入 `old/`。`new/` 整体改名为 `agent/` 是生效点；中断后按注册表是否已发布决定恢复旧目录或仅清理暂存数据，暂存未清完时不能报告成功。
- 每个 Agent 的 `secret.yaml`：渠道（协议、地址、api_key、模型清单）、默认模型、可切换范围。密钥只在这里。
- 每个 Agent 的 `config.toml`：其余所有可调设置（记忆、上下文、模型参数、工具上限、默认权限模式、日志、界面、会话语义）。

`secret.yaml` 只做 IO、归一与 v1→v2 迁移；`config.toml` 由程序写入。一般设置经 `/config`，记忆引擎仅经 `/memory` 菜单选择。

## 拥有者与不变量

- 路径只在这里定义（`paths.py`）：家目录、数据、日志、`sessions.db`、`secret.yaml`、`config.toml`、输入历史。
- 落盘 schema 恒为 v2：`version`、`default: {provider, model}` 两键、`enabled_models`、`providers` 映射。
- `secret.yaml` 读时不改用户文件：v1 只内存归一，下次保存才落 v2；保存原子且 `0600`。
- `secret.yaml` 存在但读不出有效配置时抛 `ConfigError`，绝不进向导（向导会覆盖原文件）；只有文件不存在才视为未配置。
- `config.toml` 的键表是唯一来源（`settings.py` 的 `KEYS`）：路径、默认值、类型、范围、生效方式、规范化与校验（含 `log.level` 枚举及大写归一），以及纯数据界面元信息（`title`、`common`、`readonly_hint`、`hidden`、`option_descriptions`）都在一处声明；`/config` 视图与命令直接消费 `Key` 描述符，不另维护平行影子表，且 `config` 保持零 `cli` 依赖。
- 共享配置用短锁执行版本核对与原子写入；磁盘内容已变时拒绝覆盖，提示重启重载。Agent 注册表、信任记录等共享索引在短锁内重新读取并合并本次更新。
- `config.toml` 全量写回（原子替换）；未知键忽略，缺失或非法值使用默认值，非法值记入 `Settings.warnings`。
- **计划（工作模式与目标配置，待实施）**：设计见 [docs/work-mode-design.md](../../../docs/work-mode-design.md)，规格见 [docs/plans/work-mode-spec.md](../../../docs/plans/work-mode-spec.md)。新增 `modes.order`（逗号/分号分隔的全局 `Shift+Tab` 顺序，未列出按模式 `order` 兜底）；新增 `goal.no_progress_turns`（默认 8）、`goal.failure_retries`（3）、`goal.judge_retries`（1）、`goal.judge_evidence_chars`（32_000）；`goal.max_turns` 默认改为 250；删除 `goal.token_budget` 与 `goal.max_consecutive_failures`；不新增全局 token/金额/并发实例硬上限。模型类型 `judge` 的绑定归统一模型治理，不进 `/config`。
- 上下文自动压缩开关：`context.auto_compact`（默认 `true`，立即生效，归「模型与上下文」页）控制宿主在模型/会话/角色/续接/分叉切换与轮前预检时调用 Agno `agent.compact()`；关闭后不触发宿主自动压缩，但保留 Agno 原生阈值压缩、溢出恢复与手动 `/compact`。机制见 [docs/compaction-design.md](../../../docs/compaction-design.md)。
- 生效方式三分：`runtime`（立即重建执行体）、`immediate`（下次使用生效）、`restart`（下次启动生效）。
- 用户级技能控制：`skills.user_enabled`（默认 `true`）一键启停用户级技能发现；`skills.user_dirs`（默认 `self`，即当前 Agent 自己的 `skills/` 目录）声明用户级技能目录（支持逗号/分号分隔多路径与 `~`，POSIX 另支持冒号，拒绝空值），均重启生效；内置技能常开，`create_skill` 写首目录且在关闭用户级时拒绝创建。
- `memory.source` 默认 `off`，另外可选 `builtin` 或 `external:<id>`，重启生效。外置引擎不可用时保留已保存选择，本进程以关闭状态运行。`memory.data_root` 指定外置数据根目录，重启生效。
- 旧键迁移：`memory.enabled` / `memory.engine` 读取时静默换算为 `memory.source`（`enabled=false` → `off`；`agno-native`/`builtin` → `builtin`；其余 → `external:<值>`），`memory.source` 存在时以它为准；迁移不告警，文件在下一次保存时自然归一。

## 对外接口

- `load_config(settings) -> Optional[Dict]`：`None` 表示文件不存在；不可解析或无可用渠道抛 `ConfigError`。
- `save_config(config)`：写 `secret.yaml`（0600 原子）。
- `normalize_config(data, settings)`：v1 渠道 id 取主机名首段（`api.deepseek.com` → `deepseek`），冲突加序号；保留窗口缺省，运行时优先使用正数声明、能力表，最后回落 `model.default_context_window`；默认模型失效时回落到第一个渠道的第一个模型。
- `probe_models(base_url, api_key, *, api=DEFAULT_API)`：兼容端点使用 `/models`，Anthropic 与 Gemini 使用原生列表与分页。探测共享 15 秒请求预算；本机兼容端点在预算内补查 LM Studio 与 Ollama。只返回服务声明的正整数窗口，未知窗口省略。
- `Settings`：`get(path)`、`set(path, raw)`（校验并抛 `ValueError`）、`groups()`、`keys_of(group)`、`describe(path)`、`to_toml()`。
- `config.toml` 同时托管 `[model_tables.*]` 与 `[model_types]`（模型清单表与六类模型绑定，经 `Settings.governance()` / `with_governance()` / `set_governance()` 读写与原子写回），绝不进 `KEYS` 与 `/config` 键菜单，仅由 `/model` 家族独占管理（`/model list`、`/model types`）；旧 `[model_roles]` 与 `main` 模型类型在读取时迁移为 `[model_types]` 与 `chat`。旧 `model.fallbacks` 与 `knowledge.embed_{base_url,model,api_key_env,dimensions}` 已移除。
- `load_settings()` / `save(settings)`。


