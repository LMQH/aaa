# CLI 视觉与交互优化：OMP 风格在 Python / prompt_toolkit 栈的可行性分析（临时参考）

> **状态**：临时可行性分析参考，**不提交 Git**；待本轮视觉与交互打磨验收后由 owner 确认删除。
> **结论（高置信）**：在保持 `aaa` 既定形态（Python + `prompt_toolkit` 主屏内联 + Rich 格式化，保留终端原生滚动与复制）的前提下，OMP 风格里约 **70–80% 影响日常观感的核心展示机制**（带状输入区、左右分段沉底状态条、主题化 Markdown、语义化工具行与着色 Diff、低帧率运行态、深浅/16 色主题、逐字符模糊匹配高亮）均可直接、低成本落地；仅依赖自研全屏/半全屏 VT 帧引擎或独立桌面/推理设施的特性（高帧率流光 shimmer、多子代理展开式 live 卡片、resize 历史帧重建、OSC 66 缩放、本地模型幽灵续写）不强求对齐。
> **核实日期**：2026-12-04。依据：`src/aaa/cli/` 源码核实、`docs/research/{omp-cli-design,pi-cli-design,cli-interaction-baseline}.md`，以及对 `openai/codex`、`google-gemini/gemini-cli`、`anomalyco/opencode`、`code.claude.com/docs` 的一手源码/文档调研。

---

## 一、三档可行性矩阵（对照 `aaa` 当前技术栈）

### ✅ 第一档：当前栈可直接做好，高性价比
| 能力项 | 机制要点（不照搬框架，按 Python 栈自然落地） | `aaa` 对应落点 |
|---|---|---|
| **三段式带状操作台** | 对话流（原生 scrollback）→ 顶部极轻全宽语义细线（全权限/降级切暖警色）→ 顶栏 `›` 分段状态条（左段：标识/模型/目录/Git/权限与偏好；右段：花费/上下文条；窄屏整段降级）→ 无左右边框的通栏淡底色带输入区（`band`，16 色降级为细线无底色，保留原生划选复制）→ 紧贴输入区正下方的补全菜单 | `src/aaa/cli/app.py`、`src/aaa/cli/ui.py` |
| **主题化 Markdown（Colorful Markdown）** | 自定义 Rich Theme / Markdown 渲染器，去掉 Rich 默认笨重双线标题框，使标题、引用左竖条、行内码、代码块与列表跟随 `ui.theme` 语义 token；单行超过 4 KB（压缩 JS/base64）跳过语法高亮防卡顿 | `src/aaa/cli/render.py`、`src/aaa/cli/ui.py` |
| **语义化工具行 + 可调粒度 + 着色 Diff** | 按工具类型提取目标摘要（如 `Read path`、`Bash cmd`）替代截断裸 JSON；树形连接符（`·`/`└`）关联输出；新增可调粒度开关（默认极简 `compact`，可切 `verbose` 在行内渲染有行数上限的着色 Diff，复用已有 `render_diff`）；`Ctrl-O` 详情区补齐主题着色与 Diff 渲染 | `src/aaa/cli/run.py`、`src/aaa/cli/render.py`、`src/aaa/cli/tool_details.py` |
| **转录流视觉分层** | 已提交用户消息加左竖条 `▎` 或轻视觉锚点，与助手正文、工具块、报错/警告拉开层次；正式启用 `success` / `warning` / `error` 及 `status.mode` 语义样式类 | `src/aaa/cli/ui.py`、`src/aaa/cli/run.py`、`src/aaa/cli/app.py` |
| **轻量动态运行态** | 低帧率 spinner（~8 fps，`braille`/`dots`）+ 当前阶段/工具名 + 实时耗时（1 fps 更新，如 `⠋ 执行 bash · 3.2s · Esc 打断`）；配套 `ui.motion`（`full`/`reduced`/`none`）降级 | `src/aaa/cli/app.py`、`src/aaa/cli/controller.py` |
| **主题补齐与低色安全降级** | 在 `default`/`contrast`/`neon` 外增补 `light`（浅色终端）与 `ansi`（16 色终端原生色）；16 色终端自动撤除背景色块改前景着色；光标色收入主题 token 不再硬编码 | `src/aaa/cli/ui.py`、`src/aaa/config/settings.py` |
| **选择器与补全细节** | `picker.py` 与行内补全菜单返回模糊匹配字符索引，对命中字符做加粗+强调色高亮；统一圆角边框与 1 列滚动条槽位 | `src/aaa/cli/picker.py`、`src/aaa/cli/ui.py` |

### ⚠️ 第二档：受主屏内联模型限制，仅做轻量替代
| 能力项 | 限制原因（Python + `prompt_toolkit` 内联主屏） | 建议替代方式 |
|---|---|---|
| **后台多子代理展开式 live 卡片** | 主屏内联活动区高度受终端窗口行数约束，多张展开卡片频繁重绘会挤压可见区并造成滚动闪烁 | 活动区放**紧凑单行摘要**（如 `⑂ 后台 2/4 完成 · 运行中: qa`），明细由工具完成行与 `/session results` 承接 |
| **窗口 resize 精确重绘历史帧** | 原生 scrollback 由终端托管而非自建 cell buffer（DECSTBM/alt-screen），resize 重排由终端完成 | 保持原生滚动与干净复制，活动区按当前列宽自适应重排即可 |

### ❌ 第三档：当前栈/范围不做（及简要理由）
| 能力项 | 不做理由 |
|---|---|
| **30fps 文字流光 Shimmer 扫过** | 主屏内联全行高频重绘在 tmux / SSH 下会产生大量 ANSI 字节流与闪烁（Rust 实现的 Codex 同样需节流或关闭） |
| **Kitty OSC 66 双倍字号 H1** | 仅极少数终端支持，且会破坏 `prompt_toolkit` 的单行高度与光标列宽估算 |
| **ASCII Mermaid / 数值表自动画图（autoGraph）** | 已有外部渲染器（`mmdc` 转 PNG）覆盖 Mermaid；纯文本 ASCII 图质量有限、自动画图属小众特性 |
| **本地小模型预测幽灵文本 / 全屏 Git UI / HTML 表单 `ask`** | 属于独立推理基础设施或另一个全屏子产品，超出 CLI 交互与视觉打磨边界 |

---

## 二、跨项目一手机制摘录（来自并行调研）

- **Composer 边界**（`openai/codex` `bottom_pane/chat_composer.rs`、`code.claude.com/docs`）：内联终端避免给输入区加左右竖线 `│`，否则鼠标划选复制会带入边框字符；普遍采用上下细线或极轻背景带。
- **状态条位置与降级**（`google-gemini/gemini-cli` `Footer.tsx`、`openai/codex` `footer.rs`）：统一沉底作 footer；窄屏按**整段优先级丢弃**，避免把单词截断成残缺省略号。
- **低色与超长行保护**（`openai/codex` `style.rs`、`diff_render.rs`）：16 色终端自动撤背景改前景；超过 4 KB（`MAX_HIGHLIGHT_LINE_BYTES`）的单行跳过语法高亮，避免压缩代码或 base64 拖死帧率。
- **审批体验**（`openai/codex` `approval_overlay.rs`、`google-gemini/gemini-cli` `ToolConfirmationMessage.tsx`）：一律纵向列表 + 明确动词文案；避免因动态选项增减导致数字快捷键 `1/2/3` 含义漂移；允许审批挂起时按快捷键查看完整 Diff/上下文而不退出审批。
- **模糊匹配高亮**（`openai/codex` `selection_popup_common.rs`）：匹配器返回精确命中下标，逐字符拆分高亮片段。

---

## 三、独立拆出备忘：`/config` 设置页重组（另开会话专项处理）

本轮核查发现的现状缺陷（不在本轮深究，留作下个独立会话的输入）：
1. **遗漏 3 组共 12 个键**：`settings_view.py` 的 `TABS` 漏掉 `knowledge.*`（10 项）、`images.max_per_request`、`cli.confirm_detail`，在面板里不可见也不可搜索。
2. **页签截断与列表难扫读**：10+ 个横向页签在 80–100 列终端静默截断；列表行只显示英文键后缀且误用暗边框色 `status.sep`，中文说明全压在底栏单行。
3. **主次未分 + 预览失色**：日常开关与底层超时/字节上限混排；外观页预览把样式全剥成纯文本，切主题看不到配色变化。

**初步收口方向（供下个会话起手）**：收拢为 6 个语义页签并自动校验零遗漏；每页“常用在前、调优在后”分组；列表行同时展示短中文名 + 键名 + 高亮值；外观页支持真实着色预览。
