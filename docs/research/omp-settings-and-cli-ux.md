# OMP Settings 设计与 CLI 斜杠命令交互逻辑调研

**结论（高置信）**：OMP（`can1357/oh-my-pi`）之所以在 700+ 配置项与数十个斜杠命令规模下依然顺手，不是靠堆砌视觉特效，而是靠四条清晰的交互骨架：**① 设置项严格按控件类型分化交互**（仅布尔和无描述短枚举才 `Enter/Space` 就地切换；带说明枚举、预设档位、主题与多选一律展开子菜单，支持实时预览与 `Esc` 撤销）；**② 声明式显隐与克制展示**（底层纯数字/内部键不进面板，按环境与前置开关条件显隐，非默认值高亮并支持一键恢复默认）；**③ 统一的按键语义契约与逐级退出栈**（全组件统一 `tui.select.*` 逻辑动作，绝不把 `Tab` 绑成确认，文本编辑具完整光标移动，`Esc` 严格按「子编辑器 → 搜索词 → 上级视图 → 关面板」逐层回退）；**④ 按任务深度匹配四类交互容器**（即时短回显 / 底部快切层 / 全屏工作台 / 确认模态），把高频动作压到一步直达（如 `/resume` 直接搜索+快捷键改名删除，模型快切器同屏 `←/→` 调思考强度），避免多层中转菜单。

**核实基线与日期**：2026-12-07。
- **OMP 一手源码**：`can1357/oh-my-pi` `main` 分支，提交 `5499cf379e5db359deb901200e3e24c4e6ee1137`（直读 `packages/tui/src/term/{widgets,painters}/`、`packages/coding-agent/src/{config,modes,slash-commands,ui/overlays}/`）。
- **AAA 现行源码**：本仓库 `src/aaa/cli/{settings_view,picker,report,ui,app}.py` 与 `src/aaa/cli/commands/*.py`。
- **横向参考（中置信，官方文档与既往一手取样）**：Claude Code 官方 `/config` 与 `/keybindings` 文档、Codex CLI 与 Hermes CLI（引自同目录既有源码取样 `cli-interaction-baseline.md` 与 `cli-omp-tui-feasibility.md`，不混作未核实细节）。

---

## 一、OMP `/settings` 架构与交互逻辑（源码实证）

OMP 的设置面板实现分为三层：**配置注册层**（各模块 `register(...)` + `config/settings-defs.ts` + `config/settings-ui.ts`）→ **状态与预览编排层**（`ui/overlays/settings/settings.tsx`）→ **终端通用 `prefs` 控件与绘制器**（`packages/tui/src/term/widgets/prefs.ts` + `painters/prefs.ts` + `painters/tabs.ts`）。

### 1. 声明式元数据与「克制暴露」

OMP 在 700+ 配置键之上坚持**不把底层全量键倾倒进设置 UI**：

- **无 `ui` 不上屏**：`entryToSettingDef()` 遇到没有 `ui` 元数据的键直接返回 `null`（`config/settings-defs.ts:196-198`）。
- **无预设档位的纯数字不进面板**：`schemaType === "number"` 若未声明具名 `options` 档位，明确注释 `// Numbers without options are intentionally hidden from the UI` 并过滤（`config/settings-defs.ts:229-233`），避免把几十个底层字节上限、超时毫秒数堆到用户面前。
- **上下文条件显隐（`condition`）**：`config/settings-ui.ts:29-51` 维护 20+ 显隐谓词（如 `macOS`、`hasImageProtocol`、`planModeEnabled`、`vimModeEnabled`、`hindsightActive`、`autoThinkingActive` 等）。未开启的功能其子选项自动隐藏；已被项目层覆写的键自动隐藏全局编辑器（注释明确说明防止把项目级列表误写进全局层）。
- **环境覆写透明 + 风险提示 + 改过高亮**：
  - 对应环境变量生效时，自动在描述末尾拼出 `envNote` 告知当前被 `$ENV` 覆写或回落，且绝不把环境凭据预填/落盘（`config/settings-ui.ts:54-65`）。
  - 真正有封号/限流风险的项支持 `warning` 字段，行尾标警告符号并在说明区顶部用警告色渲染（`config/settings-defs.ts:87-92`、`painters/prefs.ts:506-510`）。
  - 非默认值行整行用醒目色（`statusLineGitDirty`）标出「已修改」（`painters/prefs.ts:330-339`），且文本框清空提交即调用 `settings.unset(path)` 恢复默认/下层继承（`settings.tsx:700`）。

### 2. 六类控件的差异化交互契约（核心）

OMP 严禁对所有设置项套用同一种「回车循环」逻辑，而是按控件类型严格分化（`config/settings-defs.ts:148-188`、`widgets/prefs.ts:98-219`、`painters/prefs.ts:531-613`）：

| 控件类型 | 适用场景 | 列表行 `Enter`/`Space` 行为 | 子视图内交互 |
|---|---|---|---|
| **Switch (`boolean`)** | 开关类布尔项 | **就地翻转**并立即生效 | 无子视图 |
| **Plain Choice (`enum` 无说明)** | 2–3 个自解释短值 | **就地循环**下一个值（`cyclesInPlace`，`prefs-model.ts:166-168`） | 仍支持 `activate` 打开菜单 |
| **Submenu (`submenu` / 带说明枚举 / 预设数字 / 运行时选项)** | 主题、状态栏预设、思考强度、压缩阈值等 | **就地替换列表区为独立选项菜单**，展示每个选项的 `label` + `description` | `↑/↓` 移动高亮并触发**实时预览**（如 `theme.dark/light`、`statusLine.*`、`composer.shape`，`settings.tsx:69-77,527-542`）；`Enter` 确认保存；**`Esc` 撤销预览并退回刚才那行** |
| **Text (`text`)** | 自由文本 / 密钥（自动掩码 `••••••••`） | **替换列表区为完整表单**：标题 + 多行说明 + 带反色光标的输入框 + 校验错误行 + 操作提示 | 完整行编辑（`line-edit.ts`：左右移光标、Home/End、粘贴、删除词）；`Enter` 校验保存，失败就地红字提示不退出；空串提交=`unset` 恢复默认；`Esc` 取消 |
| **MultiSelect (`multiselect`)** | 多选开关 / 有序列表（如搜索源优先级） | **替换列表区为多选表**：无序用 `●`/`○`，有序用 `1. 2.` 序号 | `Space`/`Enter` 切换勾选；有序列表额外支持 `←/→` 移动位次、`1–9` 直置第 N 位；改动即时生效，`Esc` 返回 |
| **Embedded Page / Action** | `Plugins` 页签、结构化键值编辑（如 `providerLimits`） | 页签体或子编辑器直接接管当前主区 | 统一 `Tab`/`←/→` 切页、`Esc` 退回 |

> **关键设计原则**：**只有结果完全可预测、无歧义的二态开关与极简短枚举才允许就地盲切；凡是选项超过 2–3 个、带语义差异说明或影响视觉观感的项，一律展开子菜单让用户「先看见全貌（+ 预览），再回车确认」。**

### 3. 布局、焦点与搜索闭环

1. **页签栏永不静默截断（`painters/tabs.ts:68-80`）**：
   - 顶栏显示 11 个页签（10 个设置域 + `Plugins`）。
   - 终端变窄放不下一行时，**按距离当前活动页签从远到近的顺序，依次把非活动页签收缩成纯图标（`short`）**，活动页签始终保持「图标 + 全名」；所有非活动页签全缩完仍超宽才折行——用户永远能看见并切到每一个页签。
2. **双栏自适应与分组焦点（`painters/prefs.ts:436-495`、`settings.tsx:890-902`）**：
   - 宽屏（右栏 `paneWidth >= 60`）自动启用「左侧分组目录 + 右侧设置行」双栏布局，且**非当前分组的行整段置淡（`dimmed`）**，焦点极其集中；窄屏自动退化为单栏内联分组标题。
   - 导航键位分工彻底清晰：
     - `↑/↓`：移动行焦点（单步首尾循环；翻页 `PgUp/PgDn` 按分组跳或夹紧翻页）。
     - `←/→`：切换顶部页签（不在搜索态/子编辑器态时）。
     - `Tab` / `Shift+Tab`：多分组页面在「左侧分组列 ↔ 右侧设置行」间切换焦点（单分组页直接切页签）；在分组焦点态下 `↑/↓` 快速跨分组跳，`Enter`/`Esc`/`Tab` 回到行焦点。
3. **全局搜索与页签联动（`settings.tsx:413-435,757-813`、`painters/prefs.ts:656-694`）**：
   - 列表态直接打字即触发全页签模糊搜索（匹配标签、键名、当前值、说明、风险词与候选值）。
   - **搜索时页签栏不消失**，而是重排为「有命中的页签在前并带计数徽章 `(N)`，无命中的置灰」，且当前选中结果所属页签实时高亮；`Tab` 在有结果的页签间跳转。
   - 按 `Esc` 退出搜索时调用 `endSearch(true)`：**自动落到当前选中结果所在的真实页签并保持该行选中**，而不是粗暴丢回搜索前的位置！
4. **固定 3 行说明区 + 动态语境 Footer（`painters/prefs.ts:498-519,623-651`）**：
   - 列表下方固定保留 3 行高度渲染当前选中项的完整折行说明（及警告），避免长说明被截断成半句话，也避免行高抖动。
   - 底部 Footer 按当前态动态变化（浏览态 / 分组焦点态 / 搜索态 / 单选子菜单 / 多选 / 文本编辑），只显示当下实际可用的按键，零过时提示。

---

## 二、OMP CLI 斜杠命令与交互体系设计逻辑

### 1. 四类交互容器的分工（按任务频次与深度）

从 `modes/controllers/selector-controller.ts`、`selector-views.tsx`、`ui/overlays/sheet.tsx` 与 `slash-commands/builtin-*.ts` 看，OMP 对斜杠命令的 UI 形态有清晰分级：

| 形态 | 适用命令 | 特征与体验目的 |
|---|---|---|
| **即时执行（无浮层）** | `/new`、`/compact`、`/plan [prompt]`、`/effort <level>`、`/force:<tool>` | 执行后只输出一行带语义图标的状态反馈并立即归还输入区；带正文参数可直接触发该模式对话 |
| **底部快切弹层（Bottom Sheet）** | `Alt+P` 模型快切器（`model-picker.tsx`）、轻量单选（`select-sheet.tsx`） | 占约 40% 终端高度从输入区上方升起，不切备用屏，保持对话上下文可见 |
| **全屏工作台（Fullscreen Overlay）** | `/settings`、`/resume`（`session-selector.tsx`）、`/model` 管理中心（`model-hub.tsx`）、`/usage`、`/context` | 走 alternate screen，不污染主屏滚动历史；退出后主对话流丝毫不动 |
| **模态确认/表单（Modal Dialog）** | 工具审批（`approval-dialog.tsx`）、Plan 审查、删除二次确认 | 聚焦决策，明确动词选项，防误触 |

### 2. 高频交互的人性化打磨细节

1. **一步直达，消灭多余中转菜单**：
   - **会话恢复 `/resume`**（`session-selector.tsx:1-10`）：打开即直接进入可搜索会话列表（同时展示时间、目录与匹配正文摘录），`Enter` 直接续聊；次级操作用快捷键就地承接（`Tab` 切换「当前目录 / 全部项目」、`F2` 就地改名、`Backspace` 空查询触发删除确认、`Alt+K` 置顶）——**不需要先弹一个「切换 / 搜索 / 改名 / 删除」的多选一中转菜单**。
   - **模型切换 `Alt+P` / `/model`**（`model-picker.tsx:1-14`）：快切弹层把「最近使用」「Provider 过滤栏（`Tab`/`Shift+Tab` 切换）」「模糊搜索」和**「思考强度滑块（`←/→` 直接调档）」**做在同一屏内；`Enter` 一次同时确认模型 + 思考强度，避免选完模型再弹二层菜单；重度角色/预设管理才放进全屏 Model Hub。
   - **插件管理纳入 `/settings` 末页**（`ui/overlays/plugins/settings.tsx`）：支持在列表里连续开关多个插件或进入详情编辑插件自身配置，不再「切换一个就退出整个面板」。
2. **斜杠命令声明式注册与实时补全体验（`slash-commands/builtin-registry.ts`）**：
   - 统一声明 `name`、`aliases`、`allowArgs`、`subcommands`、`inlineHint`、`getTuiAutocompleteDescription`。
   - **动态状态描述**：在 `/` 补全列表里直接显示命令当前状态（例如 `/plan` 实时显示 `Plan: on (xxx.md)` 或 `Plan: off`，`/force` 显示当前激活工具数），用户不用敲完命令才知道当前开关状态。
   - **行内参数幽灵提示 + 动态参数补全**：如 `/mcp`、`/effort` 按当前会话真实状态裁剪候选，下拉里绝不出现选完会被拒绝的无效值。
   - **无参交互 + 有参直达双轨一致**：有参走快路径，参数不对给出清晰 `Usage:` 提示并**保全用户草稿不丢失**（`restoreDetachedDraft`）。
3. **跨全产品的统一按键契约（`packages/tui/src/term/widgets/{picker,tabs,prefs}.ts`）**：
   - 所有列表/选择器共用逻辑动作 `tui.select.up/down/pageUp/pageDown/confirm/cancel`，支持用户自定义键位覆盖。
   - **`Tab` 绝不等于 `Enter`**：`Tab` 在所有组件中语义统一为「切换焦点 / 切换范围 / 补全」，`Enter` 才是「确认 / 进入」，`Space` 用于「开关 / 勾选」。
   - **`Esc` 严格逐层退回**：先关子编辑器（回滚预览）→ 再清搜索词 → 再退上级视图 → 最后关面板；`Ctrl+C` 表示中断/直接退出。
   - **列表定位稳定性**：筛选词变化时，如果原先选中的行仍在新结果中，**保持选中该行不跳回第一行**（`settings.tsx:485-497`）。

---

## 三、横向共性对照（Claude Code / Codex CLI / Hermes CLI）

结合公开官方文档与本目录既有源码核查（`cli-interaction-baseline.md`、`cli-omp-tui-feasibility.md`），成熟终端 Agent Harness 在斜杠命令与设置交互上的**共同共识**可浓缩为 5 条：

| 维度 | OMP | Claude Code | Codex CLI | Hermes CLI | 共识提炼 |
|---|---|---|---|---|---|
| **`/config` `/settings` 修改方式** | 按控件分化：布尔就地翻，多值/带说明项开子菜单 + 实时预览 | 交互列表，开关就地切、枚举展开选项，即时落盘 | 独立命令分治（`/model` `/theme` 各自带专属预览选择器） | 配置向导/命令行 + 交互菜单 | **多值枚举/外观项不盲循环，须让用户看见全部候选及说明** |
| **高频选择器形态** | 底部快切层 + 全屏工作台分离；扁平直达 + 快捷键承接次级动作 | 统一搜索选择器；上下文分区键位（`Chat`/`Settings`/`Tabs`/`Confirmation`） | `/resume` 直达可搜线程列表；`/theme` 带实时预览；`Tab` 补全子命令参数 | 非全屏内联列表 + 独立条件模态 | **高频命令（切会话/切模型）一步直达、自带筛选，不套多层中转菜单** |
| **`Tab` 与 `Enter` 分工** | `Tab` 切焦点/切范围/补全；`Enter` 确认 | `Tab` 切页签/补全；`Enter` 确认 | `Tab` 补全参数；`Enter` 确认 | `Tab` 补全；`Enter` 确认 | **`Tab` 绝不当作提交确认键** |
| **`Esc` 退回语义** | 严格逐层：子编辑→清空搜索→上一级→关闭 | 逐层取消当前模态/状态 | 逐层关闭浮层/取消输入 | 优先关覆盖层/清草稿，再中断 | **`Esc` 总是撤回最内层临时态，不越级全退** |
| **命令发现与反馈** | 动态补全描述 + 参数幽灵提示 + 参数错误保留草稿 | `/` 过滤 + 清晰状态回显 | `/` 即时过滤 + `Tab` 参数补全 | `/` 本地直派 + 清晰回显 | **补全菜单提供状态感知与参数引导** |

---

## 四、对照 `aaa` 现状的系统性体验诊断（源码逐项核实）

对照上述基线审计 `aaa` 现有代码，暴露出 **4 组共性体验问题**，解释了实测中“交互乱、不顺手”的根源：

### 1. `/config` 设置面板（[settings_view.py](../../src/aaa/cli/settings_view.py)）
- **回车盲循环，缺少子选择与预览**（`L413-425`）：凡是有 `choices()` 的配置项（5 套主题、13 家网页搜索、多个启动动画、权限档、交互偏好、动效档），按 `Enter`/`Space` 一律直接跳到下一个值并立即落盘——用户看不到全部选项、看不到每个选项的含义、无法反悔取消，外观页 `preview()`（`L331-353`）甚至把主题样式全剥成纯文本，切主题看不到配色变化。
- **按键语义冲突与编辑体验简陋**（`L446-510`）：
  - `←/→` 切页签时会直接清空当前搜索词（`L451`）；
  - `Tab` 只做组内跳分组，在没有分组的页签上按了毫无反应（`L470-472`）；
  - 文本/数字编辑挤在底部 1 行提示栏里，**不支持左右键移光标、不支持粘贴、不支持恢复默认**，只能从末尾逐字 Backspace（`L493-509`）；
  - 无法区分哪些键被改过（与默认值同色），也没有恢复默认入口。
- **信息呈现缺陷**（`L23-40, 207-231, 287-291`）：
  - 10 个页签在 80–100 列终端静默丢弃后排页签（`L223-224` 直接 `return`）；
  - 遗漏 `knowledge.*`（10 项）、`images.max_per_request`、`cli.confirm_detail` 共 12 个键在面板里彻底不可见；
  - 列表行只显示英文键后缀且非选中项误用极暗边框色 `status.sep`，中文说明全压在底栏单行截断。

### 2. 通用选择器（[picker.py](../../src/aaa/cli/picker.py)）
- **`Tab` 被误绑成确认提交**（`L312-317`：`@kb.add("enter") @kb.add("tab")`）：这是最反直觉的全局隐患，几乎所有斜杠命令（`/model` `/session` `/plugin` `/mode` `/approval` `/memory` `/knowledge`）都受影响——用户在选择器里按 `Tab` 本想切焦点或补全，结果直接把高亮项提交执行了。
- **`Esc` 不先清筛选词**（`L319-321`）：用户打字筛选后想清空关键字重选，按 `Esc` 直接把整个选择器关掉了，而不是先清空 `query`。
- **缺少轻量多选与辅助快捷键能力**：导致 `/provide` 不得不混入 `questionary` 多选表单（[channel.py](../../src/aaa/cli/commands/channel.py#L11)），造成键位与视觉风格割裂；导致列表类命令无法支持就地开关或快捷操作。

### 3. 各斜杠命令的交互流程与一致性问题
- **`/session` 多了一层中转菜单**（[session.py](../../src/aaa/cli/commands/session.py#L23-L35)）：敲 `/session` 先弹「切换/搜索/重命名/删除/后台结果」五选一，点「切换」再弹会话列表（而且 `picker` 本身就支持输入即筛选，菜单里又单独做了一个「搜索会话…」再弹一层输入框，功能重叠、路径冗长）。
- **`/plugin` 单次切换即退出**（[extensions.py](../../src/aaa/cli/commands/extensions.py#L82-L111)）：选中某项按回车切换启停后立即退出命令。用户若要批量关闭多个技能包或 MCP 插件，必须反复输入 `/plugin`。
- **`/model` 层级偏深**（[model.py](../../src/aaa/cli/commands/model.py#L45-L67,L126-L160)）：切换/添加模型后固定弹二层菜单选思考强度；主入口、清单表、角色绑定之间跳转步数较多。
- **跨命令反馈风格与语言不统一**（[dispatch.py](../../src/aaa/cli/commands/dispatch.py#L51,L133,L154)、[session.py](../../src/aaa/cli/commands/session.py#L20)）：`/new` 输出 `New session started`、`/session` 输出 `Switched to session ...`、`/mode` 输出 `Mode: ...`、`/approval` 输出 `Approval: ...`，而其余命令全部为中文反馈；`/mode` 选择器只列出英文代号没有中文解释（对比 `/approval` 每项都带中文解释）。
- **三种呈现壳体割裂**：只读报告用全屏边框（`report.py`）、`/config` 用全屏自定义边框（`settings_view.py`）、选择器用无边框内联列表（`picker.py`）、`/provide` 多选用 `questionary`，缺乏一套统一的边框/页脚按键提示语式（有的写 `⏎/␣`，有的写 `Enter`，有的写 `Esc 返回`，有的写 `Esc 取消`）。
- **补全菜单偏静态**：[ui.py](../../src/aaa/cli/ui.py#L23-L50) 的命令描述是静态常量，无法提示当前生效模式/记忆/知识库状态；缺少参数级补全与行内用法提示。

---

## 五、下一步：供讨论与拍板的「AAA CLI 交互设计准则」议题清单

本调研不直接作为实现规格；建议下一轮按以下 6 个设计准则逐条拍板，收敛进 `src/aaa/cli/DESIGN.md` 后再分切片改造：

1. **统一按键语义契约**：
   - 全产品确立 `Enter`（确认/进入）、`Space`（开关/勾选）、`Tab`（切焦点/切范围/补全，**彻底解除 `picker` 的 `Tab=确认`**）、`←/→`（切页签或同屏滑块调档）、`Esc`（严格逐层退回：子编辑→清筛选→上级→关闭）、`Ctrl+C`（放弃整个命令）。
2. **`/config` 控件分化与信息重组**：
   - 仅布尔开关 `Enter/Space` 就地翻转；所有枚举/预设选项改为**子菜单展开展示全量选项与说明**，外观项支持真实配色实时预览与 `Esc` 回滚；文本/数字改用完整行编辑（支持光标移动与恢复默认）。
   - 页签收拢（消除 10 页签窄屏截断与 12 个遗漏键），支持「常用/底层」分层或隐藏纯调优底层键，高亮非默认值。
3. **高频斜杠命令扁平化改造优先级**：
   - `/session`：改为直达可筛选会话列表（`Enter` 切会话，快捷键承接改名/删除，取消冗余的「搜索」与五选一中转）。
   - `/plugin`：改为多选/驻留开关列表（`Space` 连续启停、`Esc` 关闭并汇总提示需重启）。
   - `/model`：评估是否在单选模型列表内支持同屏 `←/→` 调思考强度，减少二次弹窗。
   - `/provide`：用自建多选替代 `questionary`，彻底消灭异构 UI 库。
4. **容器与视觉语式统一**：
   - 统一全屏面板 vs 轻量内联弹层的适用边界、统一底部按键提示格式（例如全站统一 `↑↓ 选择 · Enter 确认 · Esc 返回`，不再混用 `⏎/␣` 与 `Enter`），统一全中文反馈文案（消除残留英文 `Switched to session` / `New session started` 等）。
5. **补全菜单体验升级**：
   - 为状态类命令（`/mode` `/approval` `/memory` `/knowledge` `/plan` 等）提供动态当前值描述，并补齐高频命令的子命令/参数补全。
6. **实施节奏**：
   - 建议拆为 3 个可独立验收的小切片：**① 通用控件底座（`picker` 键位修正 + 多选/行编辑原语 + 统一文案规范） → ② `/config` 重构 → ③ 高频命令扁平化（`/session` `/plugin` `/model` `/provide`）**。
