# 技能

技能是给模型的领域说明：一个含 `SKILL.md` 的目录，发现、索引披露与正文读取由 Agno 原生 `agno.skills` 承担，aaa 只在装配点提供目录、来源标签与技能包过滤。技能还可携带 `references/` 参考文档与 `scripts/`、`bin/` 脚本。

## 位置与命名

- 用户目录：默认只读取当前 Agent 自己的 `skills/`（`skills.user_dirs` 默认 `self`，默认 Main Agent 为 `amaterasu`，路径 `~/.aaa/agent/agents/<当前 Agent>/skills/`）；写入落首项。可通过 `/config` 的 `skills.user_enabled`（默认 `true`，一键启停用户级技能发现）与 `skills.user_dirs`（支持逗号或分号分隔多路径及 `~`，先写者同名优先）调整，均在重启后生效；跨 Agent 共享目录（如 `~/.agents/skills`）需显式配置。
- 随包目录：`aaa/builtin_skills/<技能名>/SKILL.md`（内置技能保持常开）
- 项目目录：仓库 `.aaa/skills/<技能名>/SKILL.md`，需仓库信任（`skills` 类别）
- 技能名取 frontmatter 的 `name`，缺省用目录名；发现任意深度，含 `SKILL.md` 的目录即技能且不再下钻（点目录与 `references/` 等支持目录不进）。同名时后装配的覆盖先装配的：装配时每个技能目录一个 loader，按 builtin → user → project 传入，因此优先级为 project > user（按 `skills.user_dirs` 顺序先写优先）> builtin。

启动时扫描一次，改完要重启 aaa。

## 技能包

技能根下的分组目录就是技能包：`<根>/<包>/<技能名>/SKILL.md` 归该包，平铺的 `<根>/<技能名>/SKILL.md` 无包。包只是目录组织投射出的视图，不改技能名，也不参与仓库信任门控（项目技能仍要先过 `/trust`）。若把用户目录指向 `~/.agents/skills`（被其他工具共用且只认平铺），往里建分类目录会让别的工具看不见这些技能。

- 包描述写在包目录的 `PACK.md` frontmatter `description` 里，说明什么场景该用这个包——它进系统提示词，是模型决定是否深入的唯一依据，写法标准与技能的 `description` 相同。
- 索引是 names-only：每个包渲染成「名字 + 描述 + 成员名单」，包内技能的描述不进索引，名字全部保留，成员照常 `get_skill_instructions(成员名)` 加载。技能多的大包靠这个省索引，小包不值得成包。
- 停用：包目录放 `.disabled` 标记整包停用（`/plugin` 回车或 `/plugin <包名>` 切换），技能目录放 `.disabled` 只停单个技能。停用的技能不装配：不进索引，`/skills` 看不到，模型也读不到。
- 包内可以有更深的嵌套（`<包>/<子目录>/<技能名>/`），子目录不改变包归属。
- 名为 `references`、`scripts`、`templates`、`assets` 的目录不会成为包或技能根；跨根同名时技能归优先级最高的那一份，包标签跟着装配赢家走。
- 治理参考：成包前先写好 `PACK.md` 的触发场景；包内技能少于 5 个时直接平铺更划算。

## 格式

```markdown
---
name: release-check
description: 发布前检查版本、锁文件与变更记录。用户说“发版”“打 tag”时使用。
---

# 发布前检查

正文写方法、约定与示例。模型看到的就是这一段，frontmatter 不会给它。

```

规则：

- frontmatter 由 Agno 按 `yaml.safe_load` 解析，标准 YAML 语法可用；解析失败回落为逐行 `key: value`。
- `description` 必填：它是 `/skills` 展示与模型判断“要不要读”的唯一依据，写清触发场景。
- `name` 与目录名保持一致的目的是避免误解，索引实际用的是发现时的技能名。
- `disable-model-invocation: true`（可选，用户/项目自定义技能适用）：声明为仅限手动调用。该技能不进系统提示词索引，模型调用 `get_skill_instructions` 会被拒绝；用户输入 `$<技能名>` 或 `¥<技能名>` 仍会把正文注入当轮消息。内置技能不声明此字段，均允许模型自主调用。
- 技能没有专属斜杠命令：显式调用统一为消息内的 `$<技能名>` 或 `¥<技能名>`（与 `@文件` 同管线展开），`/skills` 只用于查看清单。

## 模型怎么用它

- 系统提示词由 Agno 注入 `<skills_system>` 索引：技能名、描述与 `references/`、`scripts/`（另含 `bin/`）清单；正文不预载。
- 模型按需调用 `get_skill_instructions(skill_name)` 读取正文（返回含技能目录绝对路径 `skill_path`）；调用 `get_skill_reference(skill_name, reference_path)` 读取 `references/` 下的文档；调用 `get_skill_script(skill_name, script_path)` 读取 `scripts/` 或 `bin/` 下的脚本正文（只读，返回脚本绝对路径）。
- 脚本执行没有独立通道，统一用 `run_shell_command` 运行脚本绝对路径（如 `["node", "<skill_path>/bin/archify.mjs", …]`），从而共用同一套沙箱、审批、提权、超时与输出限制；`get_skill_script(execute=true)` 直接拒绝并提示改用命令工具。
- 引用与脚本各自限定在技能目录的 `references/`、`scripts/` 与 `bin/` 子目录内；发现期列入的文件才可读取，路径解析到技能目录外（含符号链接逃逸）会被安全检查拒绝。`SKILL.md` 本身若是指向目录外的符号链接，Agno 会照常读取链接目标内容，不做拦截。
- `get_skill_instructions`、`get_skill_reference` 与 `get_skill_script`（只读）在所有权限模式可用；标记 `disable-model-invocation: true` 的手动技能不进索引且 `get_skill_instructions` 拒绝，只可通过 `$<技能名>` 或 `¥<技能名>` 由用户显式触发。脚本执行走 `run_shell_command`，按权限轴与交互偏好轴判定。包内 `create-extension` 的引用随 wheel 提供（源码布局是指向 `docs/extending/` 的 `references` 符号链接），使用时不需要检出 aaa 源码。

## 查看

`/skills` 列出发现的技能与各自 description 的第一行，带 `[来源]`，归了包的再带 `[包名]`。

`/plugin` 列出技能包（含已停用的，附 `PACK.md` 描述）与 MCP 插件，回车切换启停；`/plugin <包名>` 直达。

## 创建方式

- 使用内置 `create-skill` 技能：让 agent 创建或修改技能，它会按本指南生成 `SKILL.md` 并调用 `create_skill(name=..., content=...)`，写入当前生效的首个用户级技能目录（`skills.user_dirs` 首项）；若 `skills.user_enabled=false` 则拒绝创建并提示先在 `/config` 开启。每次写入需要确认；同名已存在时默认拒绝，要覆盖须显式确认。
- 或直接建目录写文件。

## 生效

重启 aaa 后生效。技能不修改配置，不触发 Agent 重建；`/plugin` 切换技能包只增删包目录的 `.disabled` 标记，同样重启生效。

## 与命令模板的区别

- 命令模板：用户显式输入 `/name` 才触发，正文直接作为消息发送。
- 技能：模型自己决定何时读取，正文按需进入上下文。
