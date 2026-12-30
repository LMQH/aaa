# aaa

[![ci](https://img.shields.io/github/check-runs/LMQH/aaa/main?label=ci)](https://github.com/LMQH/aaa/actions/workflows/ci.yml) [![pypi](https://img.shields.io/pypi/v/amaterasu-agno-agent?label=pypi)](https://pypi.org/project/amaterasu-agno-agent/) ![python](https://img.shields.io/badge/python-3.11--3.13-blue) [![license](https://img.shields.io/badge/license-MITNC--1.0-red)](https://github.com/the-shop/mitnc/blob/main/LICENSE)

<p align="center">
  <img src="docs/assets/aaa-symbol.svg" alt="AAA 写轮眼三色像素字标" width="460">
</p>

**AAA（Amaterasu-Agno-Agent）是一个本地优先的终端 AI 助手（一核多面）：默认开箱为极简、零 Git 负担的个人通用面，同时保留多智能体协作、工作流复用、模型治理与细粒度权限控制等专业能力，输入命令即可按需唤出。**

在任意本地文件夹（含非 Git 目录）直接用中文整理文档、查资料、改代码、跑命令；验证满意的做法经你确认后可保存为可跨项目复用的流程。

基于 [Agno](https://github.com/agno-agi/agno) 构建，中文优先，支持通过技能、插件与 MCP 扩展能力。

安装与第一次使用见 [快速开始](docs/quickstart.md)。

<p align="center">
  <img src="docs/assets/aaa-demo-boundary.svg" alt="AAA 终端演示：三轴正交控制与 OS 沙箱写拦截审批" width="920">
</p>
<p align="center">
  <sub>三轴正交控制（工作模式 × 沙箱写边界 × 审批偏好）与越界写入 <code>.git/config</code> 的实时 HITL 审批拦截。</sub>
</p>

<details>
<summary>更多真实终端交互演示：独立 Workflow 与后台并发委派 · 四层模型治理与旁路用量账本</summary>

<p align="center">
  <img src="docs/assets/aaa-demo-workflow.svg" alt="AAA 终端演示：独立 Workflow 与后台并发委派回流" width="920">
</p>
<p align="center">
  <sub>独立声明式 Workflow（只读沙箱命令步骤实时回显）与后台并发委派（<code>APPROVAL_NEVER</code>）在回合边界自动回流。</sub>
</p>

<p align="center">
  <img src="docs/assets/aaa-demo-governance.svg" alt="AAA 终端演示：四层模型治理、多实例角色库与旁路用量账本" width="920">
</p>
<p align="center">
  <sub>四层模型治理（<code>/model types show</code>）、多实例与共享角色库（<code>/agents</code>）以及独立只读用量账本（<code>/usage</code>）。</sub>
</p>

</details>

## 设计要点

- **AAA 建立在成熟底座上，不重写基础引擎。** AAA 以 [Agno](https://github.com/agno-agi/agno) 作为执行底座，通过公开接口与数据接入能力，而不另造一套执行循环。这样新能力可以持续增加，基础执行保持稳定，升级也更可预期。
- **终端里直接干活，复杂工作分步来。** 在当前目录读写文件、执行命令，就是你的日常工作现场。遇到复杂任务，可以先让智能体调研并给出计划，或约定完成条件后持续推进；随时可以暂停、停止或回到普通对话。
- **多个智能体同时工作，结果自动回到当前会话。** 把查代码、写实现、跑测试等任务交给后台的 Agent / Team / Workflow 并发执行，不必开更多对话窗口抢占注意力。结果自动回流；验证满意后可以保存下来，在新对话和新项目里继续复用。
- **每个智能体有自己的空间，角色预设可以共享。** 每个智能体实例拥有独立的配置、密钥、会话、记忆、知识库与用量，彼此不混用；职责、模型与工具范围这类角色预设可以共享，常用分工不必在每个实例里重复配置。
- **单入口渐进披露，默认清爽不打扰。** 默认首屏不清空终端历史、零阻塞直达对话，仅展示常用 8 项命令与简洁中文提示；普通用户无需理解 Git 或工程术语。所有专业编码与诊断命令（`/plan`、`/goal`、`/insight`、`/usage`、`/workflow`、`/mcp` 等）随时输入前缀即达。
- **权限和审批始终由你掌控。** 写权限、审批方式和工作模式可以分开设置。在 macOS 和 Linux 上，受限任务的写入由系统级隔离限制在工作目录与临时目录；常规区内文件清理顺畅放行，关键路径删除与越界操作始终拦截确认。当前 Windows 尚未支持系统级写入隔离：界面会持续显式提示无系统隔离，并提供仅限本会话常规前台命令的知情快捷放行（关键路径删除与内置越界写仍强拦截）；非交互运行和后台委派中的越界操作直接拒绝。
- **模型按任务选择，故障时切换到备用模型。** 不同角色和任务可以选用不同模型，主模型不可用时按预设顺序切换到备用模型。更换模型不会丢失智能体身份、已有会话和可复用结构。
- **能力按需启用，过程与成本看得见。** 技能、命令、工作模式、MCP、记忆与知识库都可以按需开启，不污染日常使用。你可以查看上下文构成、执行细节与用量记录；每次任务的用量与花费会独立记录，完成后可以查看和核对，不影响任务本身的执行。

<p align="center">
  <img src="docs/assets/aaa-architecture.svg" alt="AAA 系统架构：基于 Agno 3.1.12 的五层职责边界与旁路用量账本" width="920">
</p>
<p align="center">
  <sub>Agno 拥有执行循环，AAA 只在装配点与数据层扩展；完整模块边界与运行期契约见 <a href="docs/architecture.md">系统架构</a>。</sub>
</p>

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

卸载：`aaa uninstall` 移除程序并彻底清理 `~/.aaa` 数据目录（需确认，`--yes` 跳过）；macOS / Linux / WSL 也可运行 `curl -fsSL https://github.com/LMQH/aaa/releases/latest/download/uninstall.sh | sh`，Windows 运行 `powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://github.com/LMQH/aaa/releases/latest/download/uninstall.ps1 | iex"`（或 `uninstall.cmd`，交互确认，非交互环境加 `-Yes`）。

## 支持范围与安全边界

| 维度 | 当前版本实际情况 |
|---|---|
| **支持平台** | **主要支持 macOS / Linux / WSL**：提供完整终端交互与系统级写隔离（WSL2 与原生 Linux 同享 `bubblewrap` 沙箱，安装脚本会自动补齐）。**Windows 原生**提供 PowerShell / CMD 安装脚本（`install.ps1` / `install.cmd`）；终端交互仍在完善，系统级写入隔离尚未支持，将在后续版本跟进。 |
| **沙箱隔离强度** | macOS（Seatbelt）与 Linux（`bubblewrap`）提供受限模式下的 **OS 级子进程文件写隔离**，读与网络不在沙箱层拦截；内置文件工具在全平台做进程内路径强校验；无 OS 沙箱环境会显式提示并降级为逐条审批，非交互运行与后台委派的越界操作会被直接拒绝。 |
| **后台委派范围** | 支持单会话内原生后台并发执行与结果自动回流；后台任务只在当前终端会话内有效，退出后不会保留，尚不支持重启后继续。 |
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
- [核心子系统设计](docs/delegation-design.md)：[委派机制](docs/delegation-design.md) · [独立 Workflow](src/aaa/workflow/DESIGN.md) · [OS 沙箱](docs/sandbox-design.md) · [工作模式](docs/work-mode-design.md) · [四层模型治理](docs/model-governance-design.md) · [权限与边界](src/aaa/boundary/DESIGN.md)。
- [构建与发布](docs/release.md)：发版门、安装脚本与发布渠道说明。
- [开发验证](tests/README.md)：离线回归、PTY 交互测试与真实渠道验收指南。

## 声明与致谢

- 本项目为独立社区项目，基于 [Agno](https://github.com/agno-agi/agno) SDK 构建，与 Agno 官方无隶属、赞助或背书关系。
- 内置模型能力目录数据源自 [models.dev](https://models.dev) 公开目录；智能指数与输出速度来自 [Artificial Analysis](https://artificialanalysis.ai)。

## 许可证

本项目基于 [MITNC-1.0](LICENSE)（MIT + NO CLAUDE）许可证提供，属于 source-available（非 OSI 开源）。
