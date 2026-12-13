# 并行线：状态条会话累计用量

- 更新日期：2026-12-10
- 状态：已实现，owner 验收同意提交。独立 QA 第 1 轮不通过后修复，第 2、3、5 轮通过；第 4 轮不通过（计价修复引入）后修复，第 6 轮通过。
- 起因：owner 要把 OMP 状态条上的 `↓ 输入 › ≡ 缓存读 › ↑ 输出 › Σ 合计` 搬进 aaa，并要求委派子代理的用量也算在本会话里；随后批准修掉「缓存读被收两次」的计价问题，历史金额不动。

## 对外可见变化

- 状态条在权限之后多出四段 `↓ 新输入 · ≡ 缓存读 · ↑ 输出 · Σ 合计`，开关 `ui.token_counters`（`/config` 外观页「状态条用量计数」，默认开，立即生效）。会话还没有用量时整组不出；窄屏时整组让出（先于上下文条与权限段）。
- 主代理每次模型请求结束即累加，委派子任务在终态整包并入本会话。Agno 的输入 token 已含缓存命中，所以显示上 `↓ = 输入 − 缓存读`、`Σ = 输入 + 输出`（即三项之和，与 `/usage` 的合计同口径）。
- 花费段已从状态条移除（2026-12-14 owner 决定），`/usage` 与账本计费不受影响；历史口径说明：按请求累加并含子任务（审批暂停后 `continue_run` 新增的那段 run 不再漏算），切换会话与重启续接时从账本回填该会话的合计（原先直接清空）。
- 花费口径修正：输入已含缓存读的协议（OpenAI 兼容一族、Gemini），缓存读只按缓存读单价收一次，不再在输入单价里再收一次；Anthropic 协议输入本就不含缓存读，不受影响。token 的显示与入账不变。
- 归零规则：`/new` 归零；`/fork`（第 2 轮及以后）继承分叉时的累计与花费并把继承值落账，之后切走再切回或重启续接都不变；`/fork 1` 等同新会话；`/compact` 不清零。
- `/usage` 与账本现在包含委派子任务：子任务 run 记在自己的随机会话下，靠 run metadata 归到派出它的主会话。

机制与不变量在 `src/aaa/cli/DESIGN.md`「状态条与正文」的「用量」「花费」两条与 `src/aaa/usage/DESIGN.md` 的「子任务归主会话」「分叉继承值单独落账」「缓存读只收一次」「对外接口」，这里不复述。

## 改动文件

- CLI：`cli/{ui,app,controller,run,settings_view}.py`、`cli/commands/usage.py`、`cli/DESIGN.md`
- 用量：`usage/ledger.py`、`usage/cost.py`、`usage/DESIGN.md`
- 委派与治理：`runtime/{delegation,delegation_background}.py`、`model/governance.py`
- 配置：`config/settings.py`
- 测试：新增 `tests/test_usage_ledger.py`、`tests/test_delegation_usage.py`；增补 `tests/test_cli_todo_git.py`、`tests/test_cli_run_lifecycle.py`、`tests/test_delegation.py`
- 根 `HANDOFF.md` 只多了一段指向本文件的导航。
- 验证期间 owner 另行提交了 `94ea41e`（只改 `README.md` 与 `scripts/install.sh`），与本线无关；本线改动叠在它之上，没碰这两个文件。

## 验证

- 日期与环境：2026-12-10，macOS arm64，项目 `.venv`（Python 3.13，Agno 3.1.12）；离线假模型 + 临时 HOME + 真实 PTY，不联网。
- 命令或人工步骤：
  1. `uvx --offline ruff check src tests scripts`
  2. `./tests/run.sh`
  3. PTY 实看（临时脚本经标准输入运行，未落盘；假模型用 `response_usage` 报用量，窗口宽度用 `TIOCSWINSZ` 设定，靠改窗口行数触发整屏重画后读最后一条状态行）。
  4. 真实账本只读核查与副本试迁移（临时目录自清）。
- 预期依据：`src/aaa/cli/DESIGN.md`「状态条与正文」的「用量」「花费」两条；`src/aaa/usage/DESIGN.md` 的各条不变量与「对外接口」。
- 结果（最终修订）：
  - ruff 全过；`./tests/run.sh` **888 项通过（跳过 1）**，比基线多 22 项即本次新增用例。
  - 状态条 PTY 36 项检查符合预期，覆盖：首轮与带缓存命中的次轮、一轮未结束即计入、94 列整组让出与拉宽恢复、`/config` 即时开关、`/new` 归零、`-c`/`-r` 续接回填、委派子任务并入（完成、失败、取消由 QA 覆盖）、`/fork` 继承（含带新消息、`/fork 1` 归零、进程内切回、重启续接）。
  - 计价 PTY：同一组带缓存命中的用量，状态条花费由旧算法的 `$0.1081` 变为 `$0.0149`，重启回填一致；账本行记原值（输入 94085、缓存读 93120）、计费输入 965、金额 0.013533。
  - 历史不动：真实账本的副本试迁移后 60 行历史金额、输入、缓存读逐行一致，60 行都仍是旧口径（计费输入为空）；`/redo` 场景下升级前的那一行重读后金额不变，实时与回填一致。
- 证据位置：`tests/test_usage_ledger.py`（委派归属、分叉继承、缓存读只收一次、补价、历史行保持与重读、增量同步）、`tests/test_delegation_usage.py`（终态用量提取、交付顺序、并入归属）、`tests/test_delegation.py::DelegationTest.test_child_run_is_attributed_to_the_parent_session`、`tests/test_cli_run_lifecycle.py::LifecycleTests::test_usage_callback_*`、`tests/test_cli_todo_git.py::EditorStatusTest::test_usage_counters_sit_before_cost_and_drop_as_one_group`。
- 独立 QA：[StatusUsageQa](agent://StatusUsageQa)。六轮用的都是默认任务模型（owner 给 QA 指定的模型当时额度用完），owner 已确认算数。
  - 第 1 轮：指纹 `d819696b305b070b5e4185bc1212e52860a23a398d6f50a7d77eaf2a2a527701`，**Fail**——`/fork` 后累计归零。
  - 第 2 轮（修 `/fork`）：指纹 `195b254ec923d4ae16989db0b97124d3fb918722a982529c39bd96670f07d8ad`，**Pass**。
  - 第 3 轮（分叉继承落账）：指纹 `e9fb1bf8f6f38898f4307f891a1557d48e415a5e2928d55ae87121a02049fff1`，**Pass**。
  - 第 4 轮（计价修复）：指纹 `0923eee7453bc79d99824ea964f6af37a0349294f443c3879280073e05d149e3`，**Fail**——升级前入账的行被重读（如 `/redo`）后会换成新算法；四条计价路径本身都通过。
  - 第 5 轮（修重读）：指纹 `daa99bb257997c6572d3175a14a0b92bfef3478f462850075c3a31b641ece797`，**Pass**，但指出残余风险：修复只挡住第一次重读。
  - 第 6 轮（标记改为永久）：指纹 `8d71ee61b78b2106a0df13a04e3487c4627a851a4da2b1e1ab733f79f6c58aaa`，**Pass**——升级前的行连续重读三次仍是旧算法，升级后的行仍走新算法；真实 CLI 的 `/redo` 步骤两次都通过。受验修订是 `94ea41e` 加工作树改动。
  - QA 各轮证据目录多数已按 owner 指示清理，报告原文见上面的链接。

## 计价问题的来龙去脉

- 现象：旧算法是「输入 × 输入单价 + 缓存读 × 缓存读单价 + …」，而 Agno 对 OpenAI 兼容协议与 Gemini 报的输入已经包含缓存读，于是缓存命中的那部分被收了两次；Anthropic 协议分开报，没有这个问题。
- 证据：Agno 3.1.12 取数源码（`agno/models/openai/chat.py`、`anthropic/claude.py`、`google/gemini.py`）；真实账本只读拟合，`deepseek/deepseek-flash` 的 10 行按 0.15 / 0.60 / 0.003 美元每百万精确复现记账金额。
- 影响范围（修前）：只有配了非零价目、又走上述协议的渠道。本机只有 `deepseek/deepseek-flash`——记账 0.042579 美元，按厂商口径应为 0.012723 美元（3.35 倍）；`zhipu-coding-plan` 的 47 行价目为 0，金额不受影响。
- 修法：`usage.cost.billable_input` 按协议算出计费输入，账本、补价、状态条实时、子任务四条路径都先过它；账本另存计费输入。
- 历史不动的实现：升级前入账的行计费输入为空，空就是「旧算法」的永久标记——补价、重读都沿用旧算法，重读后继续留空。这 10 行历史金额因此保持原样（仍是旧算法的数）。

## 已知边界（未覆盖风险）

- `/fork` 继承的进程内那一段没有自动化用例，只靠 PTY 与独立 QA 覆盖；账本函数本身有单测。
- 子任务终态「结果读取失败」时不即时计入状态条，账本在下次同步时补上，两处会差这一笔。
- `↓ = 输入 − 缓存读` 按 OpenAI 兼容协议的口径推出来；若接入输入本身不含缓存读的原生协议渠道（如 Anthropic），`↓` 会被少报一段缓存读（`Σ` 不受影响）。真实 Anthropic 渠道没有跑过，计价的「不扣」分支只用假模型的协议名验证。
- 账本删掉重建后分叉继承值无法还原；删除会话不会清理账本里的行或继承值（既有缺口，新表沿用）。
- 历史金额里缓存读重复计价的部分保留（owner 决定历史不动）；真实账本中有 3 行未定价的旧行，以后配上价目也按旧算法补价。
- 既有偏差未动：主代理触发备用模型时价目仍按当前选中的渠道与模型取。
- 既有行为（QA 第 6 轮指出）：被重读的行（如 `/redo` 之后）按重读那一刻的价目重算，「金额冻结」只对没被重读的行成立。owner 决定不做成真正冻结，已在 `usage/DESIGN.md`「成本在入账时算好并冻结」补了这句说明。
- 未覆盖：真实渠道对话、Windows 真机、峰谷乘数与本次改动的组合、`/edit` 路径、多级分叉、应用内取消后台子任务。

## 清理记录

- 2026-12-10 按 owner 确认的清单分两批删除 80 项临时目录与文件（第一批 75 项、第二批 5 项），删后清单内无残留；`/var/tmp/aaa-qa-probe-s.md`（11 月 27 日的旧文件）不在清单内，保留未动。
- QA 第 3 至 5 轮另行留下 28 个目录（约 7 MB，都在 `/var/tmp` 下），不在第一批清单里；经 owner 再次确认后删除，删后 `/var/tmp` 下只剩未列入清单的 `aaa-qa-probe-s.md`。QA 各轮证据目录至此全部清掉，证据以独立 QA 的报告为准。

## 提交

- 一次提交，范围见「改动文件」。独立 QA 通过的指纹 `8d71ee61b78b2106a0df13a04e3487c4627a851a4da2b1e1ab733f79f6c58aaa` 与提交内容只差两处文档：`usage/DESIGN.md` 里按 owner 要求补的一句既有行为说明，以及本文件与根 `HANDOFF.md` 的导航段。
