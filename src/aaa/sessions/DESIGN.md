# sessions — 模块设计

## 边界与目标

会话查询、命名、标题生成与分叉，是 Agno `SqliteDb` 的薄封装。不拥有会话内容（Agno 写库），只回答三件事：哪个会话是本目录最近的、「-c/-r」该续接哪个；会话标题怎么来；会话怎么回到某一轮之前。

## 拥有者与不变量

- 会话库的 SQLite 连接装配将 Agno 的首次建表和建索引 DDL 设为幂等，避免多个新终端同时初始化；读写会话与运行记录沿用原生适配器。
- 终端写锁按会话库的真实路径与完整会话 ID 隔离，一次只允许一个写进程。切换先锁新会话，失败保留旧会话；分叉发布和删除也经同一准入。进程结束由 OS 释放锁，保留锁文件。

- 会话 id 由 `new_session_id(settings)` 生成：uuid hex 前 `sessions.id_length` 位，短且可读。
- 会话侧自建表（目录索引、会话角色、目标角色快照、工作模式状态）共用 `sessions/store.py`：5 秒锁等待、读失败返回缺省值、写入按需建表、唯一跨表互斥锁 `control_lock`。
- 「本目录最近会话」由库内索引表 `aaa_cwd_session(cwd PK, session_id, seq)` 维护，与 Agno 的会话表同库。`seq` 单调递增，用来在 `updated_at` 只有秒级精度时仍能定序；主键查询走 B-tree，等价于按键取值的索引。
- 会话名称格式 `"{title_prefix} {TAG: summary}"`：`TAG` 为 3–5 位大写 ASCII，摘要不超过 12 词；标题截断长度取 `sessions.title_length`；生成失败返回空串，不报错、不改名。
- 已命名的会话不重复生成（进程内 `named` 集合 + `get_session_name` 双重判断）。
- 会话内容与排序完全复用 Agno 的数据库接口；本模块只额外拥有索引表 `aaa_cwd_session` 这一小块数据，不缓存会话列表。
- 会话列表、新建、续聊与导出都以 Agent 会话为范围。
- 会话分叉（`fork.py`）用于回到某一轮之前换个问法：把当前会话整份复制成新会话，在副本里删掉目标轮次及其之后的轮次，原会话不动。Agno 按轮次列表线性回放、没有「当前路径」，所以同一会话内不做树状导航；`/edit` 与 `/redo` 仍是最后一轮的原生分叉与重生成。
- 分叉只用 Agno 公开接口：`fork_session`、`delete_runs`。副本的 `session_state` 取最后一个保留轮次的快照，不带入之后轮次的状态；副本不继承原会话的压缩记录，从完整历史重新压缩。
- 分叉会话的 id 由 Agno `fork_session` 生成，是完整 UUID，不经 `new_session_id`；`/session <前缀>` 与 `-r` 的前缀匹配照常适用。
- 目标契约由 `goals.py` 通过工作模式状态存储持久化为 `mode_id=goal` 记录（`aaa_session_work_mode` 新表），支持 `load` / `save` / `delete` / `pause` / `copy`；旧 `aaa_session_goal` 表已弃用，初始化新结构时直接删除，不做迁移。与 Agno 同库、沿用 5 秒锁等待；一个会话至多一条当前目标，`fork` 复制活动/暂停目标为暂停副本，删除会话一并删除；加载不自动续跑，进行中目标在切会话或恢复时一律转暂停。
- **工作模式状态**：设计见 [docs/work-mode-design.md](../../../docs/work-mode-design.md)，规格见 [docs/plans/work-mode-spec.md](../../../docs/plans/work-mode-spec.md)。`work_modes.py` 按 `(agent_id, session_id, mode_id)` 隔离，状态逻辑归属为 Agent 实例→会话→工作模式任务；一个实例一个独立进程，运行状态留在所属实例进程的会话存储，不提供跨实例访问旁路；保存契约、关键决策、验收项与证据、未完成事项、阻塞、运行授权、暂停原因、模式可用性与统计字段及 `active|paused|completed|stopped` 状态，并按实例+会话记录当前带状态模式。运行授权与任务阻塞分离；同一会话可保留多模式暂停状态，同一实例同一时刻只有一个活动任务运行；`stop` 保留记录不可恢复，`clear` 删除，失效模式保留记录并标注不可用。切换/会话离开/关闭进程安全暂停，重启恢复暂停不自动运行；任务状态独立于会话压缩并在恢复时重注入。旧 `aaa_session_goal` 表与数据直接删除、不迁移、不兼容。

## 对外接口

- `new_session_id(settings)`、`remember_session(cwd, session_id)`、`list_sessions(runnable, limit)`。
- `latest_session_for_cwd(runnable, cwd, settings)`：仅续接 Agent。索引命中 Agent 则使用它；否则回落到 `metadata.cwd` 匹配的 Agent 记录。索引实现见 `sessions/index.py`。
- `find_session(runnable, prefix, settings)`：完整 id 优先，其次前缀；多个前缀命中取最近的一个。
- `session_label(session)`：标题 · id · 更新时间。
- `generate_title(channel, model, text, max_length, *, session_id=None, cwd=None)`：经宿主层裸请求辅助走 `build_title_model` 一次非流式 `response`，并把响应真实用量记入 `aaa_aux_usage`；输出清洗为 ASCII 起始、按配置截断。
- `ensure_session_name(..., settings, *, cwd=None)`：首次发言后命名，所有失败静默返回。
- `aux_usage`（`aaa_aux_usage` 表，与 sessions.db 同库）：记录宿主层裸模型调用（标题、回顾、预测、判定）的用途、模型类型、会话、渠道、模型与真实 token；由 `usage/ledger.py` 同步进 `usage.db`。
- `fork.user_turns(runnable, session_id)`：已完成且带用户输入的轮次，按轮次顺序。
- `fork.fork_before(runnable, session_id, run_id, user_id)`：返回新会话 id，新会话只保留 `run_id` 之前的轮次。
- `goals.load(session_id, db_file)` / `save(session_id, goal, db_file)` / `delete` / `pause` / `copy`：目标契约持久化；`Goal.injection()` 只在进行中或暂停时返回 `<condition>` 段。


