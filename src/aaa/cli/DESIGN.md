# cli — 模块设计

首屏保留历史，欢迎行显示当前路径，附自然语言任务示例。默认状态只显示模型、目录、已有分支及必要提示。已测用量达到压缩阈值的 90%（`ui.context_warning_ratio`）即提醒，`ui.status_detail` 即时展开完整状态。

## 设计铁律

**owner 决议原则，实现者在原则内选择具体机制，并在动手前反馈选择与理由、交付时报告偏差。** 新原则、跨模块取舍、呈现形态改变必须先获 owner 批准。

- **运行底座与 CLI 分开设计**：Agno 拥有执行循环与持久化；CLI 负责交互体验与丰富呈现，不把「内核极简」解释成「界面只能输出纯文本」。
- **已定形态**：主屏内联交互、保留终端滚动历史；Python + prompt_toolkit，不迁移全屏接管式框架。
- **CLI 交互第一原则**：见名知意、极简单键、零复杂组合键。正式交互面只依赖 8 个习惯性单键（`↑` `↓` `←` `→` `Enter` `Space` `Tab` `Esc`）+ 直接打字筛选 + `Ctrl-C` 放弃；`Home`/`End`/`PgUp`/`PgDn` 仅作外接全尺寸键盘静默兼容、不上底栏提示、不作必需键；不为高频动作设计 `F2`/`Alt+X` 等难按组合键。
- **四层模型治理控制面**：契约见 [docs/model-governance-design.md](../../../docs/model-governance-design.md)。顶层模型入口收口为 `/provide`（渠道、密钥、`llm`/`embedding` 种类与维度，先试构再写盘）与 `/model` 家族（`/model` 持久更新 `chat` 模型类型跨会话生效且选具体模型后两步选思考档、`/model list` 管第 2 层清单表、`/model types` 管第 3 层 6 类模型类型 `chat/judge/memory/tiny/knowledge_embed/memory_embed`、`/model info`/`refresh` 取代原 `/models` 且不留别名）；`--model` 保持单次不写盘并支持表名与冒号安全解析；所有保存前先试构受影响消费端，清空或删渠道致在用 `deep` 全失效时自动安全退回 `default`；清单表与模型类型绑定不进 `/config`。
- **项目状态条**：检测到 Git 工作目录才启动状态轮询。进入新目录或回合结束时重查，离开后清除旧状态并回收轮询；普通文件夹从提示词与信任发现共用项目定位结果。
- **多终端会话**：每个终端默认生成新会话。续接、切换、分叉与删除需要目标会话写权；忙时提示新建或稍后重试，脚本以原 JSON 错误格式退出。旧会话的迟到标题在换会话后丢弃。
- **审批卡片与无系统隔离本会话放行**：审批卡片以通俗中文显示动作、目标摘要与风险说明（详情抽屉保留安全处理后的完整命令与路径）；500ms 防误触期间 Enter 无副作用并显示等待提示，到时自动刷新，换单、关闭或退出取消定时器。真实 OS 沙箱不可用时，仅主交互、默认工作模式、`workspace-write` + `on-request` 的常规前台命令提供内存态「本会话信任常规命令执行（无系统隔离）」，绑定 `(session_id, resolved_cwd)`，切会话/切目录/改权限/改模式/重启/沙箱恢复即刻撤销；输入顶线与状态条持续醒目标明「无系统隔离（· 已放行）」，工具层执行前全量复核一次性令牌与身份；后台、委派、Workflow、只读计划、扩展、`hitl`/`never`、提权、关键路径删除与内置越界写绝不复用。
- **首次接入**：只在交互启动且没有渠道文件时展示环境密钥选项。内置云平台使用预设标识，选模型时空勾选确认取高亮项，按列表顺序取首个对话模型作为默认；高级渠道编辑可清除窗口覆盖。启动试装配成功后才以私有文件权限保存所选密钥与配置。
- **计划（择期讨论）**：呈现形态级升级（可选全屏模式、鼠标、组件库）是独立的大工程，不在当前范围；渲染耗时远低于一帧，限制是工作量而不是 Python。
- **粘贴处理菜单**：整包粘贴达到 `ui.paste_trigger_lines`（默认 10）或 `ui.paste_trigger_chars`（默认 1000）时，`ask` 模式在编辑器下方弹三项选择（折叠粘贴 / 原样粘贴 / 存为文件），`silent` 模式直接执行 `ui.paste_default`（默认折叠）。折叠用 `cli/paste.py` 的轻量标签结构记录范围与原文，`PasteBufferGuard` 让光标不进入标签、左右跨过、退格/删除整块删、选区整块包含、多标签独立；发送时由 `dispatch` 在标签原位置还原全文（不新增消息格式）。命令/`>` 透传判定只看标签外用户输入，纯折叠内容即使以 `/` 或 `>` 开头也按普通消息发送；命令分支不随发粘贴内容并提示。`Esc`/`Ctrl-C` 放弃本次粘贴且不动已有草稿；`ask` 模式遇审批、计划审查面板或详情抽屉占用按键时直接取消并提示，窗口过矮时保留待决并提示、放大后恢复菜单。文件档写入进程级系统临时目录（`aaa-paste-*`），正常退出清理，`/new` 与 `/session` 切换不删。输入历史、`Ctrl-C` 清空召回与 `Ctrl-G` 都使用展开后的纯文本，重启不出现失效标签；`Alt+Enter` 排队、运行中插话与 `/fork` 均使用已展开消息。设计见 [paste-design.md](paste-design.md)。
- **工作模式调度**：设计见 [工作模式](../../../docs/work-mode-design.md)，规格见 [实施规格](../../../docs/plans/work-mode-spec.md)。真实输入依次经过 `on_user_message`、`before_turn`，自动轮跳过用户消息钩子；轮末独立执行 `after_turn`。`require_contract` 在首轮调用模型前挂起，`/work` 展示具体草案，显式批准只绑定当前会话、模式定义与该份草案。`resume` 不替代批准。面板与命令都由同一控制器发起续跑；切走撤销授权，切回不自启。`goal` 按验收项引用工具结果，过期项须用新证据复验。累计耗时取实际工作和判定的单调时钟增量，扣除工具审批等待，轮间等待不补钟；持久化为 `elapsed_ms`，角标、面板、报告共用。
- **工作模式与 `$` 显式技能调用**：内置 `default`、`plan`、`goal`，声明式 `~/.aaa/agent/agents/<标识>/modes/<id>.md` 与项目级 `.aaa/modes/<id>.md`（纳入 `/trust` 一次合并信任）与 `ExtensionContext.register_work_mode` 汇聚同一注册表；`/<id>` 切入/直发、`/default` 回默认、`Shift+Tab` 按 `modes.order` 循环，运行中拒绝切换。切换重建执行体同步 `<work_mode>` 提示词，不改会话 id。`plan` 在轮末解析 `<proposed_plan>` 渲染计划卡片并挂四选一审查面板（默认高亮「执行当前会话」，优先于排队消息，面板关闭即清除，不自动写用户仓库）；`$` 前缀仅扫描用户原始输入并展开已发现技能正文且支持补全（`/skills` 保持清单命令不变）。
- **目标模式（`/goal`）**：`goal` 内置工作模式。`/goal <初始目标>` 进入只读澄清阶段，模型产出五项 `<goal_contract>` 契约草案，经 `/goal` 面板“批准并开始 / 继续修改 / 取消”显式批准后才开始无人值守；目标状态存于工作模式状态表（旧 `aaa_session_goal` 已弃用并删除），切换模式/会话/重启恢复为暂停且不自动续跑。每轮结束后由独立模型类型 `judge`（不带工具）基于契约、滚动证据和逐项验收状态给出 `met / continue / needs_user / blocked`；`needs_user` 用户回复后由 `judge` 判断阻塞是否解除。护栏：无 token 硬停，轮次默认 250 且上限暂停后显式继续清零当前额度、保留累计轮次，连续 8 轮无工具调用暂停，瞬时失败退避重试与 Agno 原生续接，验收项支持待验证/已验证/需复验并在变更后要求复验。`/work` 与 `/goal` 共用暂停/继续/停止/解除控制，结束后输出验收报告或阶段报告。
- **`>` 透传**：契约见 [docs/plans/passthrough-spec.md](../../../docs/plans/passthrough-spec.md)。行首 `>`（去首尾空白后判定，与斜杠命令同一入口）的输入直接进用户 shell（`$SHELL -c`，Windows 沿用 PowerShell），不经模型、工具与权限面——审批、沙箱、危险命令清单与权限档都不约束它，命令是用户亲手敲的。子进程在独立进程组里运行，输出经管道读取、剥掉终端控制序列与控制字符后流式打印，只留末尾 `cli.passthrough_output_max_chars` 字符作记录；没有结尾的字符串序列攒到 4096 字符后边读边丢，内存不随输出量增长；没有输出或退出码非零时打一行摘要。执行期间临时接管 SIGINT 并在结束后还原：asyncio 的处理器收到 Ctrl-C 只会取消主任务，而主任务此刻卡在同步的命令处理器里，取消要等命令跑完才生效；接管后的第一下抛 `KeyboardInterrupt`、之后宽限期内忽略，取消时向子进程组发 SIGINT、宽限后对整组补 SIGKILL，任何出错路径都不留孤儿进程。记录以 `<shell_output>` 块在 `@`、`$` 展开**之后**接到下一条普通消息尾部（输出里的内容不参与展开，块首声明是数据不是指令），只走普通消息通道，切换会话即清空；`expand_user_message` 对消息里已经带着的 `<file>`、`<skill>`、`<shell_output>` 块不扫描，打断后重发不会二次展开，三种块拼装时都把正文里的闭合标签改写掉（`neutralize_tag`），块不会被提前闭合。裸 `cd`（tree-sitter 判定：整条命令只有一次 `cd`，参数里没有命令替换）成功后由同一个 shell 回报最终目录，输出不逐行打印；`cd -` 换成会话记下的上一目录（`AppState.previous_cwd`）——每条透传都是新起的 shell，环境里的 `OLDPWD` 它不认。`state.migrate_cwd` 依次完成换目录并同步 `PWD`、项目级声明式扩展重扫（只对技能与工作模式两类走一次合并信任询问，文件清单先打印再选择；项目根未变则跳过；沿用 `--trust-repo`，所以带该参数启动后进入的其他仓库同样按「始终信任」批准）、当前工作模式失效时回落 `default`、重建执行体、刷新补全；重建必须排在重扫之后，失败时连同执行体一起回到迁移前。MCP、Python 扩展、记忆引擎与动画保持启动时的装配。运行/审批/停止中提交 `>` 输入一律拒绝，不排队也不打断；审批待决时 `>` 草稿不走「拒绝并发送」（`approval_enter` 只提示），Alt+Enter 带来的 Esc 由 `_DeferredReject` 延迟 0.2 秒、被随后的 Enter 撤销，其余草稿的 Esc 仍是立即拒绝。非交互模式不拦截，启动参数里以 `>` 开头的首条消息按普通消息发送；状态条的目录每次渲染现取。
- **遵循 Agno 原生历史语义**：含已取消运行的处理方式。凡需自造上下文回放层才能达成的目标不做，也不提供半成品命令。
- **自动 handoff、压缩可见性与生成提示文案**：机制见 [docs/compaction-design.md](../../../docs/compaction-design.md)。宿主发起的上下文压缩（切模型/会话/角色/续接/分叉 handoff、轮前预检、手动 `/compact`）经 `Controller.start_compaction` 在后台线程调用 Agno `agent.compact()`，活动行显示「正在压缩上下文…」，不提供取消（Agno 不支持中断），期间普通输入排队、`/exit` 等沿用运行中规则；`CompactionResult` 状态统一映射中文结果（`cli/compaction.py`），成功清空 `context_tokens`，切换失败不回滚、同一真实 token 值预检只尝试一次。摘要用量经辅助账本按 `chat` 归组入账；`context.auto_compact`（默认开）只控制宿主自动触发，Agno 原生阈值压缩、溢出恢复（不额外探测，按 Agno 自身行为展示既有等待状态）与手动压缩始终保留。活动行/活动标签文案统一为 `正在准备…` / `模型预填充…` / `思考中…` ± 词元 / `正在输出…` / 工具名（兜底 `正在执行工具…`）/ `正在压缩上下文…` / `正在整理记忆…` / `正在压缩工具结果…` / `正在生成会话摘要…` / `正在收尾…`。
- 交互启动默认播放品牌横幅；总边界见 [总架构](../../../docs/architecture.md)。

## 一、范围与交付边界

目标：在不接管全屏、不重写 Agno 的前提下，提供可打断、可排队、审批不抢输入、富文本与局部 diff 高亮、TODO 树形任务区、Git 状态与启动动画。

包含：输入与运行状态协调、命令统一分派、错误反馈、主屏渲染、状态条、TODO 呈现、工具详情、终端兼容、非交互隔离、会话分叉与打断并发出。保持既有命令名、权限模式、插件目录与重启生效约定。

**终端内图片（已定）**：环境变量探测协议（`TERM_PROGRAM` iTerm.app/WezTerm → OSC 1337；`KITTY_WINDOW_ID`/`-kitty`/ghostty → kitty graphics），不做阻塞查询；tmux 内与未知终端一律文本降级（`[图片] 名称 WxH NKB`）。工具结果中「整行即存在的图片路径」与工具返回的图片事件自动渲染（整行路径只认整行，避免 JSON 误伤）；用户发送文件与图片统一走 `@路径`，粘贴或拖入单个本地图片或文本文件路径会自动转换为该写法；粘贴生成的 `@路径` 在输入框内作为整体编辑单元，手打 `@` 不参与。体积上限 `ui.image_max_kb`，开关 `ui.images`；编码/探测在 `cli/images.py`，带转义序列的写入必须走 `app.output.write_raw`（`write` 会把 `ESC` 换成 `?`），随后 `invalidate`。

**图片预算（已定）**：发送前按 `images.max_per_request`（默认 5，渠道/模型可覆盖）裁剪消息附件，超出从最早的开始换成一行占位文本，只保留最新的；模型看不了图时整批不发送、同样以占位文本说明。裁剪只作用于本轮请求，不报错、不重试。

**可插拔外部渲染器（已定）**：`cli/renderers.py` 把「内容 → 外部命令流水线 → PNG」做成规格表，每步是一个外部命令（`RenderStep`），流水线命令齐全该内容才注册——默认不安装任何渲染器，渲染不是必需能力。内置两条：`mermaid → mmdc`（mermaid-cli）；`math → latex` 再 `dvipng`（需 TeX Live 或 MacTeX，含 standalone 类）。公式包成 `standalone` 最小文档，正文必须写成 `$\displaystyle …$`：standalone 把正文装进盒子，行间公式标记在其中非法（真实 TeX 报 `Missing $ inserted`）；公式自带的外层行间标记先剥掉。`MarkdownStream.on_code_block` 在块落地时把整块交给钩子：认带语言的代码围栏与 `$$…$$` 公式块（模型写公式更常用后者，块内再含 `$$` 的散文不认）。命令齐全且终端支持图片协议时，后台线程执行流水线，产物按「流水线 + 源码」哈希缓存，成功后走图片输出；任一步失败、超时（`ui.render_timeout`）或未安装时原样显示源码块，对未安装者零影响。开关 `ui.external_renderers`。公式链已在真实 TeX Live 2026 上验收；`RealTexTest` 在装有 latex 与 dvipng 的机器上用真 TeX 复验包装写法，未安装则跳过。

不包含：新增 agent 执行循环、运行中插话注入、Vim/鼠标/语音、多窗格全屏应用、MCP 实测、发布部署。

## 二、外观

### 启动图案与品牌

- 启动动画是可替换的单文件单元：`cli/animations/<name>.py` 与 `~/.aaa/animations/<name>.py`，同名时用户目录覆盖包内；`cli/banner.py` 只做宿主，不含动画素材。
- 契约：模块级导出 `ANIMATION`。函数等同于 `frames(ctx)`；对象需有 `frames(ctx)`，可选 `min_columns`、`min_rows`、`static(ctx)`。`frames(ctx)` 每项产出 `Frame(delay, content)`，`content` 是字符串或 `columns -> 字符串`，绘制推迟到需要那一帧时。动画不接触终端。
- 宿主负责空间判定、按单调时钟调度并跳过已过期帧、缩窗中止、超宽行拦截，以及加载失败时回退单行标题；任何异常都不阻断 CLI 启动。
- 默认动画 `default`：左侧 6 行块状像素 `A`，右侧前 3 行半块字标 `AAA`，版本号贴标识最后一行右侧，整组按终端列数居中。只有标识走品红 → 紫 → 青的斜向渐变，渐变相位按标识自身格子归一：列除以「宽−1」、行除以「高−1」后对角平均；字标固定为加粗的终端前景色（深色主题下即白色）。动效：渐变色相以 ease-out 旋转 2.5 圈，一道白色高光独立扫过 3 次并淡出；尾段（剩余相位 < 0.5）整幅按落定权重（三次方升到 1）压回静止渐变，右下角回绕格平滑落定、终帧无跳变；静止帧不做取模，右下角收在渐变终点（青）。30fps 采样，总时长取 `ui.banner_duration`（默认 2 秒）。至少需要 30 列、7 行；空间不足时显示单行标题。
- 可选动画 `sharingan`：左侧写轮眼以 28×28 色点输出 28 列 × 14 行，圆外半格保留终端背景。右侧为 26 列像素字标 `AAA`，从左到右是冷白电蓝的雷电、墨紫亮边的黑炎、金橙到火红的火焰。空一行后显示版本和项目全称。整组按列居中，至少 58 列、17 行；不足时只显示单行标题。
- 写轮眼从三勾玉顺时针延展成旋涡，六瓣绽放、脉冲，三向黑纹和红瞳成形后定格。眼睛按确认的 2 秒、每秒 25 个时隙的色点序列内嵌，按 `ui.banner_duration` 等比播放；无需启动时旋转、插值或读取外部图片。脉冲触发字标从左向右点亮，版本与全称随后渐显。静态模式直接显示同一终帧。
- 可选动画 `skyblock`（空岛）：樱桃粉、电光紫、冰晶青三枚 A 与岛基从四边飞入，减速拼合。字母与下方三座悬岛之间留一整行。每座岛顶铺 5 块鲜绿草地，下方暖棕泥土按 5、3、1 块逐层收窄。晶石从左到右点亮，扫光不染岛基，灰色版本号居中淡入。图案 38 列 × 9 行，空一行后显示版本号，至少需要 39 列、12 行；时长取 `ui.banner_duration`，关闭动效时直接显示末帧。
- 启动动画默认关。启用时在编辑器就绪后使用同一输入循环绘制，按键中断且照常输入，项目动画须先获得信任。低色与禁色终端仅显示欢迎文字。
- 选择与预览：`/config start` 直接弹动画选择器（发现结果，`↑↓` 选择、`Enter` 确认、`Esc` 返回），`/config start <动画名>` 是等价快捷路径；`ui.banner_animation` 的修改都走同一列表，未知名字报错而不是静默回落。修改下次启动生效；`python -m aaa.cli.banner --animation <名或路径> --duration <秒>` 单独预览，动画文件出错时打印 traceback 并返回 1。
- `ui.startup_info` 默认关，显式开启时额外打印连接与装配计数。

### 状态条与正文

文件夹信任说明列出范围与内容指纹，权限先列中文三档。等待阶段显示正在理解、正在思考。简洁输出只合并相邻同类成功读取，失败、写入、正文与轮末结算，Ctrl-O 仍逐条查看，verbose 保留原名。终端隐藏凭据和控制字符。

- 操作台三段式：`顶部全宽语义细线` → `状态条` → `通栏淡底色带输入区`，补全菜单紧贴输入区正下方展开。顶细线常规走暗边框色，`danger-full-access` 或无沙箱降级时切换暖警色。详细状态按 `标识 → 工作模式 → 沙箱图标 → 模型[ 思考水位图标] → 目录 → Git → 用量 → 上下文` 排列，段间用暗色中点 ` · ` 分隔；标识默认 `α`（`ui.logo` 可配）；工作模式展示当前模式名（`default` 走暗色 `status.work_mode`，`plan`/`goal`/自定义走强调色 `status.work_mode.active`；上方角标行仅 `default` 不显示，`plan`/自定义保留角标，`goal` 保留动态进度）；沙箱写边界以全平台单宽符号紧凑编码（`▢` 只读、`▣` 工作区可写、`▲` 全权限，无沙箱降级追加 `!`，`/permissions` 菜单同步附带图例）；审批偏好不做图标，非默认（`hitl`/`never`）以文本附带（如 `▣ · hitl`），按风险着色——只读中性、工作区可写强调色、全权限与无沙箱降级暖警加粗（`status.mode.read/write/danger`）；思考强度在模型名后以圆形扇面水位与实心五角星单宽图标呈现（`default` 不显示、`off` `○`、`on` `◉`、`minimal`/`low` `◔`、`medium` `◑`、`high` `◕`、`xhigh` `●`、`ultra`/`max` `★`，`/model` 思考强度菜单同步图例），空闲时 `off` 走暗色 `status.thinking.off`、其余开启档统一走常规前景色 `status.thinking.idle`（不抢安全告警色），运行中（`ui.motion=full` 且真彩非 `NO_COLOR`）复用现有 `_motion_tick` 点亮并做平滑呼吸灯与高档流光变色（空闲零常驻定时器）；上下文以方块进度条呈现（`■` 已用、`□` 未用、`▧` 压缩区间，与 `/insight` 同一族，未测量时只标容量，格子数随剩余宽度缩放）；下行左侧用 `❯` 箭头，右侧显示当前可用快捷键。窄屏让位顺序：缩目录 → Git 降级 → 用量四段 → 撤上下文条 → 隐 Git/路径/标识/工作模式 → 权限图标最后。输入区仅在自身窗口铺极淡底色带（`band_bg`，无左右边框字符，划选复制零污染），16 色与更低色深自动降级为无底色。运行、停止和排队提示按需出现在细线上方。

- Git：分支（detached 显短提交号）、已跟踪改动与未跟踪文件数；只读 `git status --porcelain=v1 -z --branch`，异步按 `ui.git_interval` 刷新，超时隐藏并记日志。
- 用量：本会话累计的 `↓ 新输入 · ≡ 缓存读 · ↑ 输出 · Σ 合计`（`ui.token_counters`，默认开，立即生效；会话还没有用量时整组不出）。主代理每次模型请求结束即累加，委派子任务在终态整包并入本会话。Agno 的输入 token 已含缓存命中，故 `↓ = 输入 − 缓存读`、`Σ = 输入 + 输出`（恰为三项之和，与 `/usage` 的合计同口径）；缓存写入与推理不进状态条。`/new` 归零，`/fork`（第 2 轮及以后）继承分叉时的累计，`/fork 1` 等同新会话，`/compact` 不清零；切换会话与重启续接时先同步账本，再回填「本会话及其子任务的合计 + 分叉时落账的继承值」。窄屏时整组让位（先于上下文条与权限段）。
- 上下文：已知窗口时显示容量；百分比和占用条仅由实际 token 统计产生。
- 宽度按终端显示列计算；缩窄时先压缩目录、隐藏 Git 明细与上下文图形，必要时省略次要字段。
- 用户提交消息行与输入区共用 `band_bg` 通栏底色，以强调色左竖条 `▎` 锚定回合起点，回合间保留 1 空行；多行消息换行前缀对齐左竖条。输入框提交后固化的行保留该底色；审批暂存后的补显行走 `token_ansi("band_bg", …, bg=True)` 铺同款底色，低色深与 `NO_COLOR` 下退回无底色。`default` 和 `neon` 使用低对比灰（`#242a34`，D3.5 档），`light` 使用冷灰（`#dcdfe5`）。
- 正文渲染跟随主题：标题紧凑层级配色、引用暗色左竖条、行内码与代码块映射语义 token；代码块不铺不透明底色（真彩语法主题输出剥离背景 SGR，浅色终端用浅底友好主题，`ansi` 主题用终端原生 16 色）；任一行超 4 KB 时该块跳过词法高亮直出普通文本，防压缩代码与大块数据阻塞渲染。
- **运行过程显露（三独立配置，均在 `/config`「外观」页即时调整，不单开一级命令）**：
  - `ui.thinking_detail`（`off` / `summary`（默认）/ `full`）：统一消费 Agno 原生推理通道（`RunContentEvent.reasoning_content` / `redacted_reasoning_content`）与步进推理通道（`ReasoningStarted/ContentDelta/Step/CompletedEvent`）。`off` 仅状态行显示思考中；`summary` 思考中状态行显示已思考词元数（`ModelRequestCompletedEvent.reasoning_tokens` 服务端口径，逐请求累计），每段思考结束顺流落一行摘要（`╎ 思考 耗时 · 首句摘要`）；`full` 在对话主流流式输出完整弱化斜体思考块（左导引 `╎`）。密文推理块统一以弱化占位行展示，不输出原文。
  - `ui.tool_detail`（`minimal` / `compact`（默认）/ `verbose`）：`minimal` 仅落合并单行结果；`compact` 树状两行（`▸ 语义摘要` + `└ ✔/✘ 耗时与摘要`，失败展开前 4 行错误，工具产出 `images` 在 `ui.images=true` 时自动内联预览）；`verbose` 展开结构化键值参数、`edit_file` 拟议修改片段（最多 30 行）与工具返回正文前 N 行预览（上限 `ui.tool_preview_lines`，默认 8 行，超出提示按 `Ctrl-O` 查看全文）。已知文件工具的错误文本不标作成功。
  - `ui.activity_detail`（`off` / `compact`（默认）/ `verbose`）：消费自动压缩（`Compaction*`）、内置记忆更新（`MemoryUpdate*`）、前后置钩子（`Pre/PostHook*`）、每步模型请求指标（`ModelRequestCompleted`）、来源引用（`Citations`）及兜底事件（`Compression*` / `SessionSummary*` / `CustomEvent`）。`ModelRequestStarted` 检测到触发 `fallback_models` 降级换模型时在所有档位强制暖警提示；`compact` 落压缩/记忆更新与文末引用来源；`verbose` 额外展示钩子起止耗时与每步请求指标。非交互模式（`PlainEmitter` / `JsonEmitter`）保持既有输出契约不变。
- `cli/render.py` 的 diff 渲染器含文件头、片段行号、`+/-`、红绿行级颜色与配对行词级反显（无颜色保留符号与行号）；`Ctrl-O` 详情抽屉按时间线收录当前/上一轮的全部思考段与工具调用，展开默认停在最新条目，支持 `←→` 切换条目、`↑↓` 逐行滚动（`PgUp`/`PgDn` 静默兼容按页滚动）、`Esc` 收起。

### TODO 树形任务区

- 位置在输入区上方；标题 `TODO`，阶段标题旁显示 `完成数/总数`，子任务用树线连接。
- 当前任务加醒目标记与强调色；完成项绿色勾选、弱化并加删除线；待办用中性色；无颜色/无删除线终端靠标记区分。
- 默认只展开当前阶段；当前阶段由显式进行中任务决定，没有进行中任务时以第一个未完成任务的阶段为焦点，不伪标进行中；全部完成时展示最后阶段。
- 任务文字按显示宽度折行；高度不足先折叠非当前内容，保留当前任务与隐藏提示，且不挤占编辑器、审批区与工具详情。
- `/todos` 输出按阶段分组的完整只读清单，编号全局一致。
- 任务变化、终态与切会话时刷新；空清单隐藏常驻区域。刷新不清草稿、不移动光标、不抢审批按键。

## 三、交互键位

按键语义只按「当前层级」判定，补全菜单、审批和普通草稿共用同一套。

| 操作 | 补全菜单打开 | 审批待决 | 普通草稿 |
|---|---|---|---|
| ↑ / ↓ | 移动菜单选择 | 在「批准 / 拒绝」间移动 | 历史记录 |
| Enter | 已用 ↑↓ 选中时接受；命令名随后提交，参数与 `@` 文件只插入 | 确认选中项（挂载 500ms 后生效）；草稿非空时改判「拒绝并发送」 | 空闲提交；运行中提交 = 温和插话（见「插话与打断」），`>` 透传除外——一律拒绝并提示空闲后重试 |
| Tab | 接受补全但不提交 | — | 补全 |
| Esc | 关闭补全 | 详情抽屉展开时先收起抽屉，否则拒绝 | 收起详情抽屉；运行中立即打断，温和插话挂起时升级为立即打断 |
| Ctrl-C | 清草稿并允许 Up 取回 | 草稿非空先清空，否则拒绝 | 首次清草稿并允许 Up 取回；窗口期内再次按下退出 |
| Shift+Enter | 插入换行，绝不发送 | 插入换行 | 插入换行 |
| 整包粘贴 | 长文本关补全后弹粘贴菜单；审批/计划/详情占用时不弹并提示 | 审批待决或详情抽屉展开时取消本次粘贴并提示 | 长文本弹菜单或按静默默认处理；短文本原样插入；内容中的回车不执行 |
| Ctrl-D | — | — | 仅空闲空草稿退出 |
| Ctrl-G | — | — | 用 `$VISUAL`/`$EDITOR` 编辑草稿，失败保留原稿 |
| Alt+Up | — | — | 从当前会话的暂停队列取回最近一条；草稿非空时不覆盖 |
| Alt+Enter | — | — | 运行中把草稿加入队列，等待中的轮次结束后自动执行；空闲时提示 |
| Ctrl-O | — | 展开/收起本轮详情（不拒绝审批） | 展开/收起本轮思考段与全部工具调用详情（`←→` 切条目、`↑↓` 滚动）；不改变输入焦点 |
| PgUp / PgDn | 菜单翻页 | — | 详情抽屉展开时按页滚动（静默兼容） |
| Shift+Tab | — | — | 空闲循环工作模式（`default → plan → 自定义`，按 `order`）；运行中拒绝 |
| /exit | — | — | 优雅退出（别名 `/q`）：有运行先取消并等待实际结束，再释放资源退出；`/exit!` / `/q!` 强制退出（强杀本实例受管子进程组、还原终端并立即退出） |
| /restart | — | — | 空闲时优雅清理资源并原地重启 `aaa`（有历史轮次自动 `-r` 续接当前会话）；运行中拒绝 |

- 审批区为纵向选项列表：标题、判定理由按列宽折行、逐行选项（`❯ 批准`…），高度按内容自适应并按终端高度封顶（超出折叠理由行并提示按 Ctrl-O 查看完整详情）；`↑↓` 与排布方向一致。审批挂起期间 `Ctrl-O` 展开/收起本轮详情（展开时 `←→` 切条目、PgUp/PgDn 翻页，`Esc` 优先收起抽屉不误拒审批），不退出、不拒绝当前审批。
- 审批不需要额外聚焦键：审批区出现即接管 ↑↓/Enter/Esc，草稿仍可输入；新审批挂载 500ms 内不接受确认键，防止误放行。
- 审批按权限约束轴（`SandboxPolicy`，默认 `workspace-write`）× 交互偏好轴（`ApprovalPolicy`：`hitl` / `on-request` / `never`，默认 `on-request`）经 `boundary.judge` 判定，统一通过 `/permissions` 查看沙箱实况并切换（切换即持久化写盘为启动默认，切入 `danger-full-access` 需二次确认；`--permission`/`--approval` 保留为单次进程覆盖；`/config` 不重复展示权限项）。越界写、危险命令、显式提权、无沙箱降级命令与 `ALWAYS_ASK_TOOLS` 每次单独询问，只提供批准与拒绝两项、不进「本会话总是允许」缓存，拒绝只废掉该次调用并在界面留一行提示、本轮继续；普通 `hitl` 确认可提供「本会话总是允许」（按工具名记在当前会话内存，切权限模式或交互偏好即清空）。交互中用户拒绝不再中止本轮：不渲染「已中止」，也不按取消收尾。goal 模式的授权门叠加在这条判定之上：目标获批前且偏好为 `on-request` 时，原本放行的写文件、跑命令与派子任务也逐次询问（`approve_requirements` 的 `gate_note`），只提供批准与拒绝。
- 补全菜单打开时 ↑↓ 永远优先于历史；命令名只按输入文本提交，不会因补全刷新而误执行参数。
- 退出等待期间显示真实状态，不用超时杀工作线程。
- Ctrl-C 清行/二次退出与 Esc 取消是两件事。

### 修饰键协议

终端默认不区分 Shift+Enter：两者都发同一个 CR。CLI 在会话启动时对已实现 xterm `modifyOtherKeys` 的终端（iTerm2、WezTerm、ghostty、VS Code；tmux 内还需 `extended-keys` 与外层终端支持）写 `ESC[>4;2m`，正常退出与 Python 异常都写 `ESC[>4m` 还原；进程被信号杀死时不还原。不在名单内的终端保持原样（kitty 不实现该协议，尚未接入），需用户自行映射。启动不主动查询 tmux。

已知限制（只说明、不修，owner 2026-11-25 决定）：终端类型靠 `TERM_PROGRAM` 等环境变量判断，而 ssh 默认不转发它们，所以经 ssh 直连远端时远端的 aaa 认不出终端、不开启扩展键，Shift+Enter 不可用；套一层 tmux 时 `TERM_PROGRAM=tmux` 由 tmux 自己设置，不受影响。用户文档指向 `Ctrl-J` 换行。

开启后终端把所有带修饰键的按键重新编码为 `ESC[27;<mod>;<cp>~`（Kitty 为 `ESC[<cp>;<mod>u`），prompt_toolkit 3.0.53 几乎不认。`cli/key_input.py` 在字节层把它们还原成既有绑定认得的传统字节：Ctrl+字母与 Ctrl+`@ [ \ ] ^ _`/数字 → 控制字节（含 Ctrl+[ 即 Esc）、Shift+字母 → 大写字符、Alt+字母 → `ESC`+字符、Backspace（码 8/127）→ `DEL`（Alt 加 `ESC` 前缀，走 backward-kill-word）、Shift+Tab → `ESC[Z`；Ctrl+Shift+Tab 等同 Tab，不改权限模式；Alt+Enter（`ESC[27;3;13~`）还原成 `ESC`+CR。Super/Meta 组合、Kitty 松键事件与无法表示的组合被吞掉，避免原始序列泄漏成字面文本。Shift/Ctrl+Enter 归一为携带原始序列的换行标记（`KeyPress.data`），`enter_action` 与审批的 Enter 据此只插入换行、绝不提交或授权；Alt+Enter 不做字节层融合，`ESC`+CR 原样交给 prompt_toolkit——一次读取内解析为 `escape`+`enter` 组合键（运行中排队），跨读取保持「先取消、再提交」两键。Bracketed paste 内容不翻译。代价是 Option+字母 在开启后按 Alt 语义处理，不再输入组合字符。

主草稿、补全菜单、选择器与命令表单共用同一条适配后的输入流，键位语义一致。

### 输出期间的命令

所有提交先解析为普通消息、内置命令或自定义命令；队列消费重走同一分派器，不把 `/…` 当文本发给模型。

- 排队的消息（Alt+Enter）：FIFO，快照保存文本、附件与来源会话；运行中敲 Enter 的普通消息走温和插话（见「插话与打断」），不入队列。
- `/exit`、`/q`：立即进入优雅退出流程，不排队；`/exit!`、`/q!`：立即强制退出（跳过卡死等待，强杀本实例受管子进程组、有界关停 MCP、还原终端转义与光标色后 `os._exit(0)`）。
- `/restart`：运行/审批/停止时拒绝；空闲时优雅释放资源并按原启动器前缀原地重启（保留 `--trust-repo`，有历史轮次自动附加 `-r <session_id>` 续接）。
- 只读且不弹菜单的 `/help`、`/todos`、`/usage`、`/skills` 与 `/memory`、`/knowledge`（运行中只显示状态）：由 UI 调度显示，不触碰活动 Agent。
- `/new`、`/compact`、会话切换、模型/权限切换、`/redo`、`/edit`、`/memory` 与 `/knowledge` 的引擎菜单、配置修改、插件启停及其他交互菜单：运行/审批/停止时拒绝并提示空闲后重试，未分类命令默认拒绝。
- `>` 透传：运行/审批/停止时拒绝并提示空闲后重试，不入队、不登记为插话；空闲时在两次输入之间同步执行，期间 Ctrl-C 只停子进程组。
- 取消后不自动发送排队消息；队列原样保留供取回。正常完成才自动派发下一条；失败后暂停队列并显示原因。

### 插话与打断

运行中有两个动作把用户输入送出去，键位分开：**Enter = 温和插话**，**Alt+Enter = 排队**；**Esc = 打断**。

- **温和插话**：登记为「停止后发送」并进入停止阶段，但不立即请求原生取消——worker 在工具边界（当前工具结束、或模型要发起新工具时）才请求取消；审批暂停点没有正在执行的工具，直接升级为原生取消。取消终态确认后，消息带上现场发出。温和插话挂起时再按 Esc 升级为立即打断。
- **彻底停止**：`Cancel`/温和插话发起停止时同时取消当前会话的后台委派与 Workflow（`BackgroundDelegation.cancel_owner`）并终止全部受管后台进程（`shutdown_all_managed_jobs`）；前台 `run_shell_command`/`run_powershell`/POSIX 沙箱子进程通过 Agno 注入的 `run_context.run_id` + 公开 `is_cancelled` 协作取消，命中后立即终止进程组并进入 Agno 原生取消收尾；在途同步模型请求（OpenAI 全家与 Anthropic）通过每轮独立的 `CancelScope` 对阻塞 socket 执行 `shutdown(SHUT_RDWR)` 立即唤醒并触发 Agno 原生取消收尾（0 重试、0 秒退避，保留连接池健康，机制见 [`docs/stop-and-small-model-design.md`](../../../docs/stop-and-small-model-design.md)）；Gemini 等无 `http_client` 装配口协议与宿主压缩保持既有边界。停止阶段活动行文案由 `Controller.stopping_label()` 按现场细分为温和插话等待工具、终止工具、断开模型连接与通用停止。
- **排队**：消息进 FIFO 队列，等待中的轮次正常结束后自动派发下一条，不打断当前轮。插话轮结束后队列继续消费。
- 插话挂起时再提交的消息自动转为排队，不覆盖前一条。
- 正在 `wait_agent` 时，提交插话或按 Esc 会立即结束等待，沿用各自的主轮取消规则；只输入草稿不触发。

两个通道共用的发送规则：只有收到原生取消终态才发送。运行没被取消而是正常跑完（温和插话等到了完成），这条消息按普通消息发出；取消未确认或运行出错，消息退回队首并暂停队列，与既有规则一致。

- 被取消的轮次不进入模型上下文（Agno 原生语义）。停止后发送的消息由宿主拼接三段：打断前的请求、打断前已发生的工具调用及其状态、新指示；缺哪段省哪段。模型据此知道之前要做什么、已经做了什么。
- 审批待决时不适用：那一层的 Enter 仍是「拒绝并发送」。
- 单纯打断（草稿为空的 Esc）不触发发送；退出流程中登记的消息不发送。
- Agno 3.1.12 没有轮内消息注入挂点（`tool_hooks` 的 `run_context.messages` 为浅拷贝且显式防写），轮内 steer 需要上游提供装配点，当前不做（owner 2026-11-26 确认温和打断版）。

### 会话分叉 `/fork`

`/fork` 列出当前会话里已完成、带用户输入的轮次。选中某一轮即回到那一轮之前：当前会话分叉成新会话并切过去，原句预填进草稿供改写，原会话不动。`/fork <轮次>` 直达；`/fork <轮次> <新消息>` 分叉后直接发送。回到第一轮之前等同 `/new`。机制见 `sessions/DESIGN.md`。

### 命令交互形态

- **三类容器分工与统一键位契约**：全站命令收敛为「即时短回显（单动作命令）/ 轻量内联选择器（`cli/picker.py`）/ 全屏独立工作台（`/config` 与只读报告）」。跨组件严格统一键位：`Enter` 为唯一确认/进入键（`Tab` 仅切焦点/切分组/补全，绝不当作确认）、`Space` 为布尔翻转/多选勾选、`←/→` 无文本光标时切页签、文本编辑中移动光标、`Esc` 严格按最内层优先逐级退回（关闭子编辑器并撤销预览 → 清空筛选词 → 返回上一级 → 关闭面板）、`Ctrl-C` 放弃整个命令。底栏按键提示全站统一易读键名（`↑↓`、`←→`、`Enter`、`Space`、`Tab`、`Esc`），反馈文案全中文。
- **有界选择集的命令同时提供引导与快捷路径**：裸命令直达最高频引导（`/session` 直接进入可筛选会话列表，`Enter` 一步切换，重命名/删除/后台结果经 `/session rename|delete|results` 子命令引导与补全可见；`/plugin` 进入分组驻留勾选列表，`Space` 连续启停写盘、`Enter`/`Esc` 结束并汇总重启提示；`/permissions` 进入含顶部沙箱实况、3 档快捷预设与双轴微调的统一面板并写盘设为默认；`/config`、`/memory`、`/knowledge`、`/model`、`/fork`、`/mcp`、`/export` 均支持无参引导与带参直达）。
- **空闲选择器统一由 `cli/picker.py` 承载**：提供 `choose`（单选）、`choose_many`（多选/驻留批量开关）、`ask_text`（含 `secret=True` 密钥遮蔽输入）与 `confirm`。`❯` 前缀 + 主题强调色、无背景色块，`↑↓` 移动、输入即筛选、命中字符加粗强调高亮（`picker.match`），支持不可选分组标题 `Item(header=True)`。`Esc` 先清空筛选词再返回上一级，`Ctrl-C` 放弃整个命令。首次启动与 `/provide` 渠道向导全部使用自建 `picker`，不再混用 `questionary`。

- **主题用语义 token 表达（已定）**：`cli/ui.py` 的 `THEME_TOKENS` 为每个主题定义 21 个 token（`fg`/`bright`/`muted`/`meta`/`dim`/`border`/`surface`/`accent`/`prompt`/`activity`/`success`/`warning`/`error`、`c1`–`c6`、`band_bg` 与 `cursor`；`band_bg` 是输入带与转录中用户消息行共用的底色，`contrast`/`ansi` 维持无底色填充），五套主题：`default`（深色）、`contrast`（高对比）、`neon`（霓虹）、`light`（浅色终端）、`ansi`（终端原生 16 色，撤除背景填充与硬编码光标）。`CLASS_TEMPLATES` 把界面类名映射到样式模板（`{token}` 占位），个别主题的取舍差异集中在 `THEME_CLASS_OVERRIDES`。改配色只动 token，新增界面元素只加一行模板；最终样式串由 `PT_STYLES` 生成，16 色与更低色深终端经 `style_for(theme, low_color=True)` 撤除通栏底色与补全菜单背景。光标色经 OSC 12 随主题 `cursor` token 设置（写底层 TTY 绕过 `patch_stdout` 转义），`default` 恢复终端默认；`ui.theme` 修改即时生效（重建样式对象与 Markdown 主题、刷新光标色，不重建 Agent）。滚动历史里的语义色经 `token_ansi` 解析。
- **行内补全菜单自建渲染**（`ui.completion_rows`）：选中行用 `❯` 指针 + 强调色，命令列按最长项对齐，描述列紧随其后（状态类命令 `/permissions`、`/memory`、`/knowledge` 与激活工作模式附带当前实时值），最右一列是 `█`/`│` 滚动条；`/session`、`/mcp`、`/usage`、`/model`、`/memory`、`/knowledge`、`/permissions`、`/config` 均提供参数/子命令补全。`/config` 按层级渐进：`/config ` 只给 start 与分组、输入分组名只给「组.」、带「.」后才列组内键（按前缀过滤），`start` 后空格列动画名（含展示名）——命令没打完不冒下级候选。prompt_toolkit 自带浮层被关闭，避免两套菜单叠加。回车仍只在用 `↑↓` 主动选中后才接受补全，直接回车照常提交。
- **只读报告进全屏面板**：`/help`、`/todos`、`/skills`、`/insight`、`/trust`、`/usage` 由 `cli/report.py` 渲染带标题的边框面板，不写进滚动历史；`Esc` 或 `Ctrl-C` 关闭后回到输入区。独立循环的全屏面板统一使用 `ui.FullScreenApplication`，退出时直接离开副屏，不在副屏内先清屏——避免 iTerm2 默认「清屏时写入滚动历史」把整块面板写进 scrollback。单页报告底部提示滚动与关闭键，多页报告导航放顶部。其余命令的短结果、错误与动作确认保持行内打印。
- **用量面板**：`/usage` 打开时同步一次账本，以同一截止时间按需加载各页，面板内复用结果，缩放只重排。渠道和模型组合首次出现时按当页总量分配固定颜色，色板用尽后新组合归「其他」，明细仍逐一列出。四个时序页共用五项摘要、八行堆叠柱与明细；柱顶按八分之一格取整，字符能力有限时用整格。累计页以概况、活跃日均值、会话与记录均值、峰值替换图表。顶部新增模型类型页签（全部/对话/记忆/基础功能/目标判定/知识向量/记忆向量），用 `Tab`/`Shift+Tab` 切换，周期页签保留 `←→`；每个类型页签只聚合该类型用量，向量两类暂无采集显示空状态。窄屏先缩间距与渠道，再依次收起占比、缓存命中、输入与输出，保留总量与费用。
- **输入预测与空闲回顾**：正常用户轮次完成后按 `prediction.enabled` 用 `tiny` 模型请求下一句预测，以输入框 ghost text 显示（模型预测优先于历史建议），`Tab` 或行末 `→` 填入但不发送；空闲 `recap.idle_seconds` 秒后按 `recap.enabled` 生成一行 `※ recap:` 弱化回顾输出，不阻塞输入。提交新消息、开始新轮或切换会话时丢弃过期结果；两类辅助调用的真实用量进入账本与会话累计。
- **`/config` 是 6 页签全覆盖设置工作台**（`cli/settings_view.py`）：收拢为 6 个语义页签（外观 / 模型与上下文 / 记忆与知识 / 工具与委派 / 会话与确认 / 扩展与日志），单测门禁保证覆盖全部 `/config` 管辖键 100% 零遗漏（`boundary.default_mode`/`default_approval` 归 `/permissions` 独占，不在 `/config` 重复展示）；窄屏优先将远离当前页的页签缩成纯图标，永不静默丢页。每页按「常用设置」在前、「▸ 高级调优（N 项）」默认折叠（`Enter` 展开/收起，搜索自动穿透）；`memory.source` 与 `knowledge.source` 作为只读引导行。列表行展示「短中文名 + 淡色键名 + 高亮值（非默认值标 `·` 强调）」，底部固定多行完整说明区并标注生效方式。控件严格分化：布尔 `Enter`/`Space` 就地翻转；所有枚举/预设项 `Enter` 展开子菜单（列出全量选项、中文说明与 `(默认)` 标记，`ui.theme` 支持面板与底部状态条真实配色实时预览与 `Esc` 撤销）；文本/数值 `Enter` 进入独立行编辑框（`←/→` 移光标、粘贴、就地校验、留空回车恢复默认）。列表态直接打字触发全局模糊搜索（顶栏标各页签命中数、`←/→` 在命中页签间跳转，`Esc` 退出搜索自动落到当前命中项所在页签并保持选中）；关闭面板时若有修改在主屏补打一行变更汇总。`/config <键> [值]` 与 `/config start` 快捷路径保留。
- **自由文本与单动作命令不做菜单**：`/edit` 的内容是用户输入；`/redo`、`/compact`、`/new`、`/restart`、`/exit`（`/q`）只有单一动作；`/todos`、`/skills`、`/usage`、`/help` 是只读展示，套菜单是噪音。
- 裸 `/` 与 `/help` 展示八个常用操作，`/help all` 展开专业命令、模式与扩展。非空前缀检索全表。补全按使用频次排序：补全输入过滤时前缀命中优先于子串模糊命中，同层内按次数降序优先、同次数按字母 A→Z；`/exit` 不参与裸 `/` 的频次加权（运行中被拒命令也不计次）；频次账本是本地 `~/.aaa/data/command_usage.json`，损坏或缺失回退字母序，用户自定义斜杠命令与工作模式一并参与。切换或新建会话（`/new`、`/session` 切换、`/fork`、Plan 的「清空上下文并执行」）在 TTY 下清空当前终端可视区（`\x1b[2J\x1b[H`，保留滚动历史）再打印新会话提示。新增命令按本准则选择形态。

## 四、薄契约与所有权

Agno 拥有执行点；CLI 只改调度、事件投影与审批通道，不改授权规则、签名缓存或插件信任政策。

| 拥有者 | 持有与写入 |
|---|---|
| `AppState` | 会话、选模、权限、配置、主 Agent、扩展发现结果、会话工作目录与待发的透传记录；配置/治理变更经统一 `_commit_runtime_change` 试构→原子落盘→状态交换事务 |
| `InteractiveCoordinator`（`cli/session_coordinator.py`） | 无头交互协调器（零 `prompt_toolkit` 依赖）：输入分派状态机、宿主自动压缩（handoff/preflight）、轮次/续跑/分叉/计划审查与空闲预测/回顾调度；经 `SessionUI` 窄协议驱动终端外壳与无 TTY 单元测试 |
| `Controller` | 当前运行、生命周期、队列、停止后发送的消息、当前运行的请求与工具调用记录、审批选择状态、退出意图；单个 UI 事件循环串行修改 |
| `run` 工作线程 | 经 `_RunContextScopes` 与 `_EventStreamReducer` 消费 Agno 原生迭代器，按 Emitter 能力协议（`interactive_events`/`supports_approval_prompt`/`emit_partial_warning`，零 `isinstance` 嗅探）发布视图事件；不读终端、不改界面 |
| `ui` / `tool_details` / `app` 外壳 | 主屏布局、键位、样式、宽度与最近工具详情；不装配 Agent、不写会话库 |
| Agno / usage | 保存会话与运行；usage 拥有金额与账本，CLI 只读显示 |

- 运行记录结构：`token + session_id + run_id（可空）+ cancel_requested + cancel_gentle + cancel_native`；阶段 `idle → starting → running ↔ approval → stopping → idle`。
- 取消请求与取消完成分开：只有收到原生取消终态才算已取消，否则如实报告未确认。
- 视图事件按 **call id** 对应工具调用，不按工具名合并；工作线程经 `loop.call_soon_threadsafe` 投递。
- 工具详情只保留最近一次调用：`tool_start` 选中新调用并复位滚动，结束事件必须与保留调用的 `call_id` 一致（双方都无 id 时才按名称回退），陈旧完成不能覆盖新调用。展开状态不改变输出历史。
- 正文、终态、取消和审批续跑来自原生 Agent run。Agno 日志只落文件，保证 JSON 输出为纯 JSONL。

### TODO 数据与显示契约

- 唯一事实源是 `RunContext.session_state["todos"]`，Agno 随会话保存；CLI 只持显示快照。
- 规范条目：`{"text": str, "phase": str | null, "status": "pending" | "in_progress" | "completed"}`；完成数由 status 推导，同一会话最多一个进行中。
- 旧 `text/done` 条目在入口归一，不虚构进行中状态，不批量改库。
- 工具：`todo_add(items, phase=None)`、`todo_start(index)`、`todo_done(index)`、`todo_list()`；开始一个待办会把原进行中项转回 pending；越界或重复操作返回错误且不改清单。
- 工具统一返回 JSON `{"ok","message","todos"}`；CLI 仅在 ok=true 时用结果快照刷新，失败保留原快照。

### 主屏渲染

- 单终端读写拥有者：稳定输出进入终端滚动历史，未完成的 Markdown 块留在缓冲；状态、正在编辑的草稿、审批和工具详情在活动区重绘，提交时不把状态行写进历史。
- Rich 只作 Markdown/Text 格式化器；模型、工具和 diff 文本经 `render.sanitize`。只有格式化器生成的样式交给终端绘制，普通 stdout 不开启 raw。
- 主布局按实际终端行数与草稿渲染高度分配，活动区自上而下：TODO、工具详情、审批、活动提示、扩展面板、顶细线、状态行、编辑器、补全菜单。高度预算计入顶细线 1 行与审批区动态行数；保留一行滚动余量，长草稿在编辑器内滚动；补全仅在有候选且编辑器有焦点时占用预算。窄窗优先压缩辅助区，打开工具详情时先收缩 TODO。终端在 resize 时自行重排行，不回收其已保留的旧活动行。
- 运行态活动行：低帧率 spinner（约 8fps）或静态图标 + 当前阶段或正在执行的工具名 + 按秒计时。轮内展示阶段是互斥状态机（`controller.stage`：starting/prefill/thinking/streaming/tooling/activity/wrapping，`prefill` 为请求发出至首个流式块的 TTFT 窗口），由事件显式迁移，活动行只做状态名到文案的映射（`正在准备…` / `模型预填充…` / `思考中…` ± 词元 / `正在输出…` / 工具名（兜底 `正在执行工具…`）/ `正在压缩上下文…` / `正在整理记忆…` / `正在压缩工具结果…` / `正在生成会话摘要…` / `正在收尾…`），无兜底猜测，附排队条数与后台委派单行汇总（`⑂ 后台 运行中/待领取`）；宿主压缩任务活动行同样显示「正在压缩上下文…」+ 计时且不提供取消提示。`ui.motion` 三档降级（`reduced` 仅秒级刷新计时，`none` 纯事件驱动静态文案），空闲、审批与退出路径零定时器残留。
- 空闲菜单（`/model`、`/permissions`、`/memory`、`/plugin`、`/session` 等）由 `cli/picker.py` 在独立循环运行，避免嵌套事件循环；`Esc` 逐级返回、根层取消，`Ctrl-C` 放弃整个命令。全屏面板（设置、只读报告）同样在独立循环运行。
- 不完整代码围栏留在活动尾部，闭合后提交；无颜色模式移除样式但不丢文本。

### 持久化与非交互

- `user_id`、channel、session_id 在交互、print、json 与 continue 分支保持一致；显示重构不改变身份、记忆归属或会话生命周期。
- Agno 原生历史是唯一回放来源；不提供清空上下文的命令，也不伪造运行成功或自建回放层。
- print 只输出正文；json 保持既有事件协议，无横幅、ANSI、Git 与交互审批。
- 错误标识：运行错误透传 Agno 的 `error_type` / `error_id`，配置与插件错误用异常类名；只进日志与 json，界面显示中文结论。Agno 3.1.12 的流式事件只带 `error_type`：鉴权有独立类型，限流与上下文超限退化为 `model_provider_error`（细分 `error_id` 不进事件），界面显示「上游渠道错误」加原话。不新建码表，不改退出码。
- 退出码：成功 0、运行失败 1、用法/配置 2、被 Ctrl-C 取消 130。非交互 `--mode json` 下启动选项失败（含 `--model deep` 空表、未知/歧义模型或会话缺失）先向 stdout 输出结构化 `error` 事件，再写 stderr 并以退出码 2 退出。
- 空输出终态：非交互模式收到完成终态但本轮没有可读输出（纯空白也不算）时，原样重发同一轮一次，向 stderr（print 模式）或事件流（json 模式 `warning` 事件）通报；重试后仍为空才按运行失败处理——先输出 `error_type=EmptyFinalResponse` 的 `error` 事件再给 `result`，退出码 1。上游瞬时故障可能返回空响应，非交互没有人工复核，不能当作成功；交互模式用户直接看得到空回复，不做此检查。
- **卸载交接**。`aaa uninstall` 不装配会话、不加载渠道或插件，也不触发数据迁移检查。先列出删除范围并单行确认默认否，非交互环境必须 `--yes`；删除 `BASE_HOME_DIR`（尊重 `AAA_BASE_HOME`）整棵目录、配置中位于其外的自定义记忆/知识数据根目录（拒绝根目录、用户主目录、祖先目录等不安全目标）与临时渲染缓存 `aaa-render`，再经 `uv tool uninstall` 移除工具环境与命令；Windows 上从工具环境运行时改为退出后延迟移除。取消、无终端或删除失败不报完成；共享的 uv、uv 缓存、系统包 bubblewrap 与项目级 `.aaa/` 不删除。`scripts/uninstall.sh` / `uninstall.ps1`（CMD 入口 `uninstall.cmd`）确认后优先委托新版的 `aaa uninstall --yes`，旧版无该子命令时直接执行 uv 移除与数据目录删除。
- **升级交接**。`aaa update` 不装配会话、不加载渠道或插件。按包名安装时由更新器在 `uv tool install PACKAGE@latest` 成功后调用 uv 工具目录里的新版 `aaa --post-install`；uv tool install 会记录精确版本锁定，普通 `uv tool upgrade` 无法越过该锁定升级包本身。Release wheel 由安装脚本调用同一入口（uv receipt 来源为 `url` 或本地 `path`），更新器只接收脚本结果。重试同一版本也检查。新版负责迁移，启动仅兜底。先完整显示删除范围，再单行选择，默认否。无需迁移或明确同意并完成迁移才返回成功；取消、无终端、失败均不报升级完成，不回退已安装的程序。
- 配置落盘原子性：`/model` 与 `/model list`/`types` 单文件修改先试构候选执行体、再写盘，写盘成功后才更新内存状态，写盘失败不污染内存；`/provide` 删渠道触发 `deep` 自动回退涉及双文件（`secret.yaml` + `config.toml`）时，若第二步写 `config.toml` 失败自动用旧配置回写 `secret.yaml` 恢复，若回滚也失败则抛出 `PartialConfigSaveError` 明示部分落盘，不误报「配置未保存」。

## 五、设置

| 设置 | 默认 | 生效 |
|---|---|---|
| `ui.theme` | `default`（另有 `contrast`、`neon`、`light`、`ansi`） | 立即 |
| `ui.tool_detail` | `compact`（另有 `verbose`） | 立即 |
| `ui.motion` | `full`（另有 `reduced`、`none`） | 立即 |
| `ui.logo` | `α` | 立即 |
| `ui.git_interval` / `ui.git_timeout` | 2 秒 / 1 秒 | 立即 |
| `ui.exit_confirm_window` | 0.5 秒 | 立即 |
| `ui.tool_detail_lines` | 10（3–40） | 立即 |
| `ui.completion_rows` | 10（3–20） | 立即 |
| `ui.paste_mode` | `ask`（另有 `silent`） | 立即 |
| `ui.paste_default` | `fold`（另有 `raw`、`file`） | 立即 |
| `ui.paste_trigger_lines` / `ui.paste_trigger_chars` | 10（2–200）/ 1000（100–100000） | 立即 |
| `ui.banner_enabled` / `ui.banner_animate` | true / false | 下次启动 |
| `ui.banner_duration` | 2.0 秒 | 下次启动 |
| `ui.banner_animation` | `default` | 下次启动 |
| `ui.startup_info` | false | 下次启动 |
| `cli.passthrough_output_max_chars` | 20000（500 以上） | 立即 |

输入区与横幅都按终端能力取色：真彩直出；256 色终端由 prompt_toolkit 量化到最接近的色号；16 色终端时横幅退化为单行标题。`NO_COLOR` 时不输出颜色。失败规则：Git 或格式化失败不终止 Agent；审批/调度失败不自动批准、不自动续发队列；编辑器失败恢复原草稿；取消未完成如实显示；持久化失败必须可见。

## 六、保留边界

- 会话管理、导出、图片、选模、权限、`/compact`、`/memory`、`/knowledge` 与 `/config` 继续经现有入口。
- 命令模板 `~/.aaa/commands/<name>.md`、MCP 扩展 `~/.aaa/extensions/`、技能目录与随包技能保持发现与重启约定。
- 非交互无法询问：强制落 `ApprovalPolicy=never`——沙箱边界内的合法操作直接执行，需要审批的越界写、危险命令、提权、未声明只读外部工具与无沙箱降级命令拒绝该次调用并把理由回填模型，本轮继续、不产生 130；只有交互模式下用户明确拒绝才中止本轮。

## 七、`/memory`

`/memory` 空闲时显示当前记忆引擎与条目数，并弹出操作菜单（切换引擎；外置引擎附「引擎配置」「用户认知」「用户认知权限」「禁止记忆内容」）；启用 `miniviking` 时，启动与 `/memory` 均显式展示实际蒸馏状态（`已启用 / 机械摘要 / 未知`）与脱敏原因（旧服务缺字段显示未知）。`/memory engine [引擎]` 直达切换，跳过菜单。`/memory config [键] [值]` 编辑当前外置引擎的配置面（引擎经 `config_specs()` 声明、`apply_config()` 落盘，写引擎自己的配置文件，重启生效；密钥遮蔽显示）。`/memory embedding [install|status]` 安装/查看嵌入增强（区分依赖安装失败与模型权重下载失败，异常/超时归位可重试）。`/memory cognition [list|delete|edit|resolve|export|import|promote]` 管理用户认知，`/memory access [agent] read|contribute on|off` 管理按 Agent 权限，`/memory block [list|add|remove]` 管理禁记词表。运行中只显示状态，不弹菜单。记忆引擎互斥：启用外置时不启用内置。

- **原地重启提示**：`/memory`（引擎、配置、嵌入安装）、`/plugin`、`/mcp`（`add`/`remove`）、`/knowledge`（引擎切换）仅在操作成功且确实需要重启生效时，统一提示「输入 /restart 即可原地重启并保留当前对话」；失败或即时生效操作不误提示。
- **多行换行兼容提示**：`cli/key_input.newline_hint` 在 SSH（`SSH_TTY`/`SSH_CONNECTION`/`SSH_CLIENT`）、tmux 或键盘增强协议能力未知的终端下（零子进程探测、不抛出 `extended-keys` 配置参数），在空闲输入提示中附加 `· Ctrl+J 换行`，同时完整保留 `Shift+Enter`。

`/memory service [list|add|edit|remove|test]` 管理第三方服务记录：`add <id> <endpoint>` 支持 `--auth bearer --token <token>`、`--account <id>`、`--insecure-http`；`edit` 留空 token 时保留原值；`list` 脱敏；`test` 执行握手与可选健康检查但不写记录；`remove` 只删 aaa 侧记录，不停止外部服务。

## 八、`/knowledge`

`/knowledge` 空闲时显示当前来源与内置索引路径，并弹出引擎菜单（关闭 / 内置 / 外置引擎）。`/knowledge engine [引擎]` 直达切换，只保存、重启生效。`/knowledge add <路径>` 入库：交给当前引擎——内置确认后走 Agno 原生 `insert`（切块、嵌入、写入 `contents.db` 与 LanceDB），外置转给插件的 `insert`；重复入库由引擎按内容去重。知识检索是主动面：没有轮前注入；内置检索工具由 Agno 原生注入，外置经宿主适配成同一协议。内置缺少嵌入模型、缺维度或协议不兼容时启动即关闭并提示通过 `/provide` 与 `/model list` 配置 `embedding` 表。

## 委派批次确认与批后汇总

- `delegate_task` 在需确认场景下的弹窗分两档：概览（默认：入口名、任务数、声明的工具名与输入摘录）与详情（`cli.confirm_detail=true`，加长输入摘录）；不整段展示 tasks 参数，不提供「本会话总是允许」。拒绝则整批不执行，本轮继续。`run_workflow` 审批同走此路径，描述器展示 Workflow 定义、脚本预览与输入摘录。
- `delegate_task` / `run_workflow` 只返回运行回执。终态到达先显示状态；`wait_agent` 领取时在工具完成行下展示改动与拒绝摘要，未领取则在正常空闲时自动开启一轮处理。同一份结果不会走两条交付路径。后台 Workflow 结果与委派共用信箱和用量并入。

## `/workflow` 独立 Workflow 资产

- `/workflow` 或 `/workflow list` 列出当前会话可见的临时/已保存 Workflow 与说明；`/workflow show <名>` 展示定义摘要（actors、步骤树、输入 schema、脚本预览）；`/workflow runs [名称|run_id]` 查看当前会话运行记录，带 run_id 时展开内容与步骤树。
- `/workflow run <名> [输入]` 为交互式前台运行：继承主会话当前 `SandboxPolicy` 与审批偏好，声明 `inputs` schema 时解析 JSON 对象输入，否则作为文本输入；通过独立工作线程运行以不阻塞 REPL 事件循环，步骤事件实时回显，最终写入 `workflow-runs.db`。步骤级 `human_review` 经同一审批/输入回调暂停，批准后由 Agno 原生 `continue_run`/`acontinue_run` 续跑；非交互模式使用 `PlainEmitter`、审批一律拒绝。工具/委派与后台运行含 `human_review`（含嵌套）在启动前直接拒绝。

