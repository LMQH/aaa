# Agno 空响应与截断处理上游追踪

> **结论**：模型上游（DeepSeek）的瞬时故障会返回空响应或截断正文，Agno 3.1.12 在解析层丢弃 `finish_reason` 并把空响应当正常完成，这是 aaa-bench 2026-12-11 评测中 5 起空终态事故的机制根源。AAA 已在自有边界落地兜底（非交互空终态检测 + 单次重试 + `EmptyFinalResponse` 退出码 1），未触碰 Agno 执行路径。剩余缺口有二：正文被截断（`finish_reason=length`）仍按正常完成收尾、交互模式空回复无提示；均不修，等上游。Agno 侧对症修复是 PR [#11837](https://github.com/agno-agi/agno/pull/11837)（2026-11-23 提出，截至 2026-12-13 查证仍 Open 未合并，最新 release v3.3.3 不含）。**置信度：高**——机制结论有本地源码核查与 60 题原始评测数据双重支撑；上游状态以当日 GitHub 查证为准，会随时间失效。

## 一、事故事实（2026-12-11 Terminal-Bench 4.1 正式评测）

60 题中 5 题以「进程退出 0、运行状态 COMPLETED、最后一条模型消息为空、题目未完成」收尾。五道题的起跑时间、时长、任务类型各不相同，最终空响应却全部落在 UTC 04:26–04:43 同一 16 分钟窗口内；同一窗口另一道题拿到 DeepSeek 显式「Service is too busy」错误（exit 1）。判定为上游瞬时故障窗，非 AAA 逻辑错误的独立重复。

两种亚型：

| 亚型 | 特征 | 题例 |
|---|---|---|
| A 型（4 起） | 无 provider id、无 metrics，疑似传输层未收到完整响应对象 | biped-contact-dynamics、ks-solver-cpp、sound-change-cascade、telecom-entity-resolution |
| B 型（1 起） | 有响应 id、有 metrics：首 token 等待 605 秒、输出 1 token、reasoning 1 token，恰为图片多模态回合——「推理吃满输出预算」形态 | layout-config-recreation |

## 二、机制定位（源码核查，2026-12-13）

**Agno 侧（3.1.12）**：`finish_reason` 在整个包中仅两处出现——`models/google/gemini.py` 的 malformed-function-call 检测、`models/openai/chat.py` 的 `_should_collect_metrics`（仅决定是否收 metrics）。非流式解析 `_parse_provider_response` 只取 content/tool_calls/citations/reasoning/usage；`provider_data` 只含 `id`、`system_fingerprint`、`model_extra`（与评测会话库所见一致）；流式带 `finish_reason` 的末 chunk 同样被丢弃。空响应被解析为空助手消息，run 标记 COMPLETED，无任何告警。

**AAA 渠道链**：`agno.models.deepseek.DeepSeek → OpenAILike → OpenAIChat`，全程继承上述解析行为。

**AAA 侧原状**：`src/aaa/cli/app.py` 的 `run_once` 对「收到完成终态但输出为空」无检查——`content=""`、`error=false`、退出码 0。这是评测适配器把 5 题记录为 exit 0、官方判题 0 分的链路。用 `tests/fixtures.py` 的 FakeModel 脚本化回放已确定性复现（空响应 → COMPLETED → exit 0，reasoning-only 亚型同样静默）。

## 三、AAA 已落地的兜底（现行代码，2026-12-13）

`run_once` 收尾处：完成终态但输出为空/纯空白时，**原样重发同一轮一次**（json 模式发 `warning` 事件、print 模式写 stderr 通报）；重试后仍为空才按运行失败处理——`error_type=EmptyFinalResponse`、退出码 1。取消、报错、有内容的轮次不触发重试；交互模式不做此检查（用户直接看得到空回复）。

| 场景 | 现状 |
|---|---|
| 流干净结束但内容全空（空终态） | ✅ 已兜住：重试一次 + 显式失败 |
| 硬断流（连接异常，SDK 抛错） | ✅ 本就走 Agno 异常路径，报错 |
| 正文被截断（`finish_reason=length`） | ❌ 不修，按正常完成收尾（见第四节裁决） |
| 交互模式空回复 | 观察项，无提示；恢复方式为用户说「继续」，无数据损失 |

设计文档已同步：`src/aaa/cli/DESIGN.md`「空输出终态」条目、`docs/architecture.md` 退出码节。回归用例在 `tests/test_cli_run_lifecycle.py`（重试耗尽、重试恢复、正常不重试三态），离线全量 890 项通过。

## 四、Owner 裁决（2026-12-13）

截断检测的可靠判据只有 `finish_reason`，Agno 不透传；获取它的唯一位置是模型解析钩子。候选方案为子类化 `OpenAIChat`、在 `_parse_provider_response` / `_parse_provider_response_delta` 中把 `finish_reason` 附进 `provider_data`（调用 super() 保留原解析；Agno 官方 provider 均以同模式附数据，如 openrouter 的 `reasoning_details`、gemini 的 `thought_signature`）。

**裁决：不做。** 认定子类化 Agno 模型类覆写解析钩子会改变 Agno 原生 Provider 语义，属「Agno 拥有执行路径」红线范围；官方 provider 有此先例不构成对 AAA 的授权。半截正文截断检测因此搁置，等上游原生透传 `finish_reason` 后在 AAA 自有边界读取。

## 五、上游追踪：PR [#11837](https://github.com/agno-agi/agno/pull/11837)

`fix: raise when an OpenAI response is cut off before any output`，2026-11-23 由 agno 成员 ysolanky 提出，**截至 2026-12-13 仍 Open 未合并**；最新 release v3.3.3（2026-12-11）不含。AAA 所装 3.1.12 亦不含。

方案与本项目事故的对应关系：

- 描述的 bug 与本次评测事故一致：截断响应被解析成空消息、run 报告完成。
- `OpenAIResponses` 与 `OpenAIChat`（OpenAI 兼容 provider 的基类，DeepSeek 继承覆盖）在四条路径上改为抛 `ModelResponseIncompleteError`（`ModelProviderError` 子类，带 `reason` 原值；不重试、不归类为上下文溢出）。
- **边界与 AAA 侧一致**：只在「全空且被截断」（`length`/`content_filter`）时报错；有文本或工具调用的截断原样返回；正常结束的空响应不算错。半截正文场景明确不改变。
- 标记 breaking：原先「空内容正常完成」的 run 将变为 `status=ERROR`。届时 AAA `_drain` 收到 RunError 走现有错误路径，自有空态检查退居第二道保险，互不冲突；可评估把重试扩展到该错误类型。
- **对 A 型不生效**：PR 只覆盖「响应存在但被截断」；本次事故的 4 起 A 型（无响应对象）按其语义仍会静默完成——AAA 自有兜底不可拆。

## 六、残留缺口与重开条件

| 缺口 | 状态 | 重开条件 |
|---|---|---|
| 正文截断（`length`）静默成功 | 搁置（owner 裁决） | Agno 透传 `finish_reason`（关注 #11837 合并及所在版本）后，在 AAA 边界读取 `provider_data`/metrics 实现；升级须按仓库规矩走真实渠道 e2e，不为单一功能从 3.1.12 跨多个 breaking 版本 |
| A 型空响应（无响应对象） | AAA 兜底已覆盖非交互；交互仍静默 | 同上；即便 #11837 合并，自有兜底仍需保留 |
| 交互模式空回复无提示 | 观察项 | 真实使用中频繁撞上或实际造成迷惑时，在 `_drain` 收尾加纯 AAA 边界提示（注意区分 reasoning-only 回复的误报） |

## 七、证据位置

- 评测原始数据：`/Users/lmqhx/code_space/aaa-bench/runs/formal/formal-aaa2/`（各题 `agent/sessions.db`、`trajectory.jsonl`、`result.json`）；评测分析：同目录 `docs/local/terminal-bench-4.1-analysis.md`（aaa 主仓）。
- 源码核查（agno 3.1.12，本机 `.venv`）：`models/openai/chat.py`（`_parse_provider_response`、`_should_collect_metrics`、provider_data 装配）、`models/deepseek/deepseek.py`（`DeepSeek(OpenAILike)`）。
- AAA 改动：`src/aaa/cli/app.py`（`run_once`）、`tests/test_cli_run_lifecycle.py`、`src/aaa/cli/DESIGN.md`、`docs/architecture.md`。
- 上游：PR <https://github.com/agno-agi/agno/pull/11837>；releases <https://github.com/agno-agi/agno/releases>。
