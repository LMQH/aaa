# aaa

[![ci](https://img.shields.io/github/check-runs/LMQH/aaa/main?label=ci)](https://github.com/LMQH/aaa/actions/workflows/ci.yml)
[![pypi](https://img.shields.io/pypi/v/amaterasu-agno-agent?label=pypi)](https://pypi.org/project/amaterasu-agno-agent/)
![python](https://img.shields.io/badge/python-3.11--3.13-blue)
![license](https://img.shields.io/badge/license-Apache--2.0-green)

**终端 AI 助手（`Amaterasu-Agno-Agent`），基于 [Agno](https://github.com/agno-agi/agno) 构建，中文优先。**

在当前目录读写文件、执行命令；内置可复用的 Agent / Team / Workflow 执行结构、三轴权限控制、分层模型配置与扩展开放面。安装与第一次使用见 [快速开始](docs/quickstart.md)。

## 设计要点

- **依托 Agno 执行路径扩展**：全部能力经装配点与数据接入，复用 Agno 的循环与工具执行；扩展不覆写执行点，升级与行为可预期。见 [系统架构](docs/architecture.md)。
- **操作系统级文件写隔离**：macOS（Seatbelt）与 Linux（`bubblewrap`）在受限模式下由内核把子进程写入限制在工作区与系统临时目录；`.git`、`.agents`、`.aws` 等关键目录同样受写保护，越界改动需显式确认后单次放行；无 OS 沙箱环境自动降级为逐条审批。见 [OS 沙箱设计](docs/sandbox-design.md)。
- **三条正交轴**：写边界（`read-only` / `workspace-write` / `danger-full-access`）、审批偏好（`hitl` / `on-request` / `never`）与工作模式（`default` / `plan` / `goal` 及自定义模式）各自独立；工作模式只收窄当前阶段允许的操作，最终许可取用户权限与模式阶段约束的交集；常规工作区操作直接执行，危险命令与越界写入始终经审批或在静默模式下拒绝。见 [权限设计](docs/permissions-design.md)。
- **统一的工作模式协议**：内置 `default`、`plan`、`goal` 与自定义模式走同一注册、校验与运行协议，各自只定义行为（澄清与契约、请求批准、回合判定、暂停恢复、切换、完成与报告），调度、状态持久化、权限交集、审批面板与续跑由宿主负责。`plan` 先摸清现状、产出计划，再由确认卡片选择执行或继续修改；`goal` 先只读澄清、生成契约并经批准后开始，每轮由不带工具的 `judge` 模型类型判定达成、继续、需要用户或阻塞，验收按条目记录工具证据、过期必须复验。`/work` 统一管理当前会话任务，运行时按 `Esc` 暂停。自定义模式可写声明式 Markdown frontmatter，或用 Python 扩展 API 接入完整生命周期；轮次上限有限可调，暂停、停止、解除与切换立即生效，模型没有创建、修改、暂停或解除模式与目标的入口。见 [工作模式设计](docs/work-mode-design.md)。
- **四层模型治理**：模型源（渠道，模型条目分 LLM（`llm`）/ Embedding（`embedding`）两种类）→ 清单表（LLM 档位三张：`FAST` / `DEFAULT` / `DEEP`，自带跨渠道有序备选，主模型故障自动顺延；`embedding` 单独一张嵌入表，不跨模型回退）→ 模型类型绑定（`chat` / `judge` / `subagent` / `memory` / `tiny` 绑定 LLM 档位表，`knowledge_embed` / `memory_embed` 绑定 `embedding` 表）→ 任务消费；配置改动保存前先在内存中试构校验，失败不写入磁盘。见 [模型治理设计](docs/model-governance-design.md)。
- **多 Agent 实例与共享角色库**：每个 Agent 拥有独立的配置、钥匙、会话、记忆、知识库与用量，数据隔离在 `~/.aaa/agent/agents/<id>/`；角色定义（职责、模型绑定、工具范围、自动技能）跨 Agent 共享，`aaa --agent <标识>` 选择实例。见 [Agent 路径与角色体系](docs/plans/agent-instance-spec.md)。
- **可复用且后台并发的执行结构**：Agent / Team / Workflow 在当前会话后台并发执行、结果自动回流，不占主聊天窗口；试跑满意并经确认后落库，跨对话、跨目录复用。见 [委派设计](docs/delegation-design.md)。
- **分层的扩展开放面**：从 Markdown 技能、命令模板、工作模式到 MCP 与可插拔引擎，均可按约定目录或入口点接入，文件类扩展在启动时自动发现；项目级 `.aaa/` 扩展经仓库信任门控后加载。见 [扩展与自定义](docs/extending/README.md)。

## 快速开始

macOS / Linux / WSL：

```bash
curl -fsSL https://github.com/LMQH/aaa/releases/latest/download/install.sh | sh
```

Windows（PowerShell）：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://github.com/LMQH/aaa/releases/latest/download/install.ps1 | iex"
```

已安装 [uv](https://docs.astral.sh/uv/) 时也可一行安装：

```bash
uv tool install amaterasu-agno-agent
```

升级：`aaa update`（或重新运行安装命令），配置、会话与已保存流程保留。镜像加速、Linux 沙箱组件与首次配置向导见 [快速开始教程](docs/quickstart.md)。

## 支持范围与安全边界

| 维度 | 当前版本实际情况 |
|---|---|
| **支持平台** | **macOS / Linux / WSL（POSIX）** 为核心支持平台：WSL2 与原生 Linux 同享 `bubblewrap` 沙箱（安装脚本会主动补装）。Windows 原生提供 PowerShell / CMD 安装脚本（`install.ps1` / `install.cmd`）；真实终端交互走查与 Windows OS 沙箱列为后续专项。 |
| **沙箱隔离强度** | macOS（Seatbelt）与 Linux（`bubblewrap`）提供受限模式下的 **OS 级子进程文件写隔离**，读与网络不在沙箱层拦截；内置文件工具在全平台做进程内路径强校验；无 OS 沙箱环境会显式提示并降级为逐条审批（非交互与子代理硬拒）。 |
| **后台委派范围** | 支持单会话内原生后台并发执行与结果自动回流；后台任务状态仅保存在当前进程内存中，退出终端即清理，暂不支持跨重启常驻。 |
| **记忆与知识库** | 默认关闭、按需启用；随包附带的外置记忆引擎 [MiniViking](src/miniviking/README.md) 当前为默认关闭的实验特性，不影响主程序轻量化使用。 |

## 从源码运行（面向开发者与贡献者）

需要 Python 3.11–3.13 与 [uv](https://docs.astral.sh/uv/)；开发与完整离线回归用 `uv sync --frozen --extra embedding`（`embedding` 增强组供语义检索测试使用，仅启动核心 CLI 可只用 `uv sync --frozen`）：

```bash
git clone https://github.com/LMQH/aaa.git
cd aaa
uv sync --frozen --extra embedding
scripts/aaa-dev.sh
```

Windows 原生（PowerShell / CMD）前置步骤相同，最后一步换成 `scripts\aaa-dev.cmd`。入口直接以源码运行、不构建 wheel，以当前目录为工作区；可在任意目录调用脚本的绝对路径，或把调用脚本的 wrapper 放进 `PATH`。离线回归在 macOS / Linux / WSL / Git Bash 用 `./tests/run.sh`，Windows 原生用 `scripts\aaa-test.cmd`。完整环境、测试与提交约定见 [贡献指南](CONTRIBUTING.md)。

## 更多文档

- [快速开始](docs/quickstart.md)：安装、首次配置与最常用操作。
- [贡献指南](CONTRIBUTING.md)：开发环境、源码启动、测试与提交约定。
- [命令手册](docs/commands.md)：完整启动参数、交互键位、非交互 JSON 协议与斜杠命令说明。
- [扩展与自定义](docs/extending/README.md)：编写技能、工作模式、命令模板、MCP、记忆/知识库引擎与渠道配置。
- [项目级扩展](docs/extending/project-extensions.md)：仓库内 `.aaa/` 扩展目录与信任门控规则。
- [系统架构](docs/architecture.md)：五层职责边界、模块依赖方向与运行期契约。
- [核心子系统设计](docs/delegation-design.md)：[委派机制](docs/delegation-design.md) · [OS 沙箱](docs/sandbox-design.md) · [工作模式](docs/work-mode-design.md) · [四层模型治理](docs/model-governance-design.md) · [权限](docs/permissions-design.md)。
- [构建与发布](docs/release.md)：发版门、安装脚本与发布渠道说明。
- [开发验证](tests/README.md)：离线回归、PTY 交互测试与真实渠道验收指南。

## 声明与致谢

- 本项目为独立社区开源项目，基于 [Agno](https://github.com/agno-agi/agno) SDK 构建，与 Agno 官方无隶属、赞助或背书关系。
- 内置模型能力目录数据源自 [models.dev](https://models.dev) 公开目录；智能指数与输出速度来自 [Artificial Analysis](https://artificialanalysis.ai)。

## 许可证

本项目基于 [Apache-2.0](LICENSE) 许可证开源。
