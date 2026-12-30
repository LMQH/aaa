# 过期设计归档（`docs/archive/`）

- **用途**：存放已移出主线或已被现行设计完全取代的历史顶层设计稿，仅供追溯参考，**不作为现行实现基线**，活跃文档与代码不得反向依赖或引用本目录内容。
- **结束与清理方式**：当归档文档已无审核或历史追溯价值时，列清单经 owner 确认后删除。

## 当前归档清单

| 文件 | 原主题 | 归档原因 | 现行替代文档 |
|---|---|---|---|
| `agent-runtime-design.md` | 常驻运行与多入口控制（IM 网关） | 产品总战略定调为「一核多面」（现阶段以终端默认面为主阵地，外部程序集成后续通过标准协议承接），多端/常驻守护与 IM 网关移出主线 | [`docs/product-design.md`](../product-design.md)、[`docs/acp-design.md`](../acp-design.md) |
| `router-design.md` | 独立前置 System-1 Router 层 | 同上，前置多任务路由层移出主线 | [`docs/product-design.md`](../product-design.md) |
| `collaboration-mode-design.md` | 旧协作模式与目标模式 v2 | 协作模式与目标模式已由工作模式重构取代；`$` 显式技能调用与内置工程技能已沉淀至模块设计 | [`docs/work-mode-design.md`](../work-mode-design.md)、[`src/aaa/cli/DESIGN.md`](../../src/aaa/cli/DESIGN.md) |
| `permissions-design.md` | 旧 `workspace-write` 审批制近似权限规格 | 已由 OS 级硬沙箱 + 双轴策略 + 统一工具面全面取代 | [`docs/sandbox-design.md`](../sandbox-design.md)、[`src/aaa/boundary/DESIGN.md`](../../src/aaa/boundary/DESIGN.md) |
