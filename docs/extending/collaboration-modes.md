# 自定义协作模式

协作模式是当前对话的工作姿态（如规划、答疑、评审），与权限模式（`/mode`）和交互偏好（`/approval`）正交：进入、切换或退出协作模式不改变权限与审批，也不增删任何工具，只把一段协作提示词注入系统提示词。

内置三个模式：`default`（默认态，无附加提示词）、`plan`（规划模式 `/plan`：只做非变更探索，产出 `<proposed_plan>` 计划后经四选一面板确认执行）与 `goal`（目标模式 `/goal`：先给出目标、交付物、验收三行，经批准面板确认后执行）。

## 声明式文件（推荐）

一个模式就是一个 Markdown 文件：

- 用户级：`~/.aaa/modes/<id>.md`，免信任直接加载；
- 项目级：仓库根 `.aaa/modes/<id>.md`，纳入仓库信任（与其他项目级类别合并为一次 `/trust` 询问，或 `--trust-repo` 直接放行）；未信任时整个目录不加载。

`<id>` 即斜杠命令名：`[a-z0-9][a-z0-9_-]*`，不得与内置系统命令或内置模式（`default`、`plan`、`goal`）重名，否则拒载并在启动时告警。

```markdown
---
name: 答疑
description: 只答疑不改代码
badge: ASK
order: 20
---

你在答疑协作模式下：只回答问题、解释代码与给出建议，不修改任何文件。
```

frontmatter 全部可选（`name`、`description`、`badge`、`order`）；正文为空视为无效定义，启动告警跳过。`order` 决定 `Shift+Tab` 循环顺序（`default` 0、`plan` 10、`goal` 15、自定义缺省 100，同权重按 id 字母序）。

- **生效**：启动时发现一次，重启生效；
- **停用**：删除文件，或放置伴生标记 `<id>.md.disabled`；`/plugin` 菜单可切换（重启生效）；
- **覆盖**：已信任仓库中同 id 项目级覆盖用户级，补全与 `/plugin` 标注 `[项目]` 来源；同层重名先到先得并告警。

## 使用

- `/<id>`：切入；已在该模式时再敲一次切回 `default`（toggle）；
- `/<id> <正文>`：切入并把正文作为本轮用户消息直发，回合结束停留在新模式；
- `/default`：显式切回默认；`Shift+Tab` 按 `order` 循环全部已注册模式；
- 跨模式直切：在任意模式下输入另一模式命令即可，无需先回 `default`；
- 运行、审批或停止期间切换被拒绝，空闲后重试。

协作模式是交互主会话的内存运行态：`/new`、`/session`、重启与 `-c`/`-r` 都回到 `default`，`/fork` 保留当前模式；非交互模式（`-p` / `--mode json`）与委派子代理固定 `default`。

## 编程式扩展

Python 扩展在 `activate(ctx)` 里注册（见[编程式扩展](extensions.md)）：

```python
def activate(ctx):
    ctx.register_collaboration_mode(
        "review",
        instructions="你在评审协作模式下……",   # 或 render(info) -> str
        name="评审", description="专注审阅当前变更",
        badge="REVIEW", order=30,
    )
```

与文件声明同 id 时文件声明优先；名称校验、内置保护与失败隔离与 `register_command` 一致。既有回调对象透传当前模式：`Event.payload["collaboration_mode"]`、`ToolCall.collaboration_mode` 与 `RenderInfo.collaboration_mode` 可在事件监听、工具拦截器与提示词块中按模式联动。

## 让助手代劳

直接让助手调用 `create_plugin(kind="mode", ...)` 起草模式文件；每次落盘都需要你确认。
