---
name: create-team
description: 创建团队（Agno Team）：设计成员职责、四种原生工作模式和最终交付物；支持按任务现场定义成员。
---
# 创建可委派的 Team

定义一个只处理跨成员协作、路由或独立对照的 Agno Team；只需主 Agent 派发互不相关任务时，建议批量委派，不建 Team。

1. **写清团队目标与选择理由**：说明团队要交付什么、为什么需要成员分工（协作、路由或独立核对），以及最终结果如何合并。说明所选原生模式的实际保证，不编造执行保证。
2. **选工作模式**：`coordinate` 由 leader 分工并汇总；`route` 选择一位成员并返回其结果；`broadcast` 给所有成员同一任务（同步成员不并行）；`tasks` 由 Team 维护任务清单、推进依赖并汇总。把选择理由写进交付。
3. **确定成员**：按任务选用已有成员或现场定义。现场定义前调用 `get_skill_instructions(skill_name="create-agent")`，复用其职责、指令、输入与交付格式；新成员可直接写入 Team 草案，不必先注册成独立资产。leader 与成员的模型、工具和权限只选宿主允许的项，权限以宿主装配时检查为准。
4. **写定义并交付**：把 Team 写成 `definitions` 中的 `{"kind":"team","mode":"coordinate","instructions":"领队指令","members":["reviewer","public:tester"]}`；`reviewer` 是同包里的 Agent 定义，`public:tester` 是已保存的 Agent。领队可选 `description`、`model`、`tools`。根入口例如 `{"entry":"review-team","definitions":{...}}`；注册、试跑及确认保存沿用 `create-agent` 的流程。交付草案包含名称与团队目标、工作模式与理由、leader 职责、成员引用或内联定义、团队输入、各成员交付与团队最终结果，并说明结果如何反映成员意见冲突或交付缺失。

例如：两位审阅者分别查兼容性和回归风险，由 `coordinate` 的 leader 合并证据并标明未覆盖项；要两人独立审阅同一问题，改选宿主开放的 `broadcast`。

只保存 Team 时，包内成员不会单独公开。
