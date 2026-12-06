# aaa

[![ci](https://github.com/LMQH/aaa/actions/workflows/ci.yml/badge.svg)](https://github.com/LMQH/aaa/actions/workflows/ci.yml)

aaa 是一个基于 [Agno](https://github.com/agno-agi/agno) 的中文优先终端 Agent。它的重点是：**把一次对话里跑通的做法，保存成下一次还能执行的流程。**

## 为什么用 aaa

- **把做法留下来，不只留下聊天记录。** 在对话里让主 Agent 创建并在后台异步执行 Agent、Team 或 Workflow。定义默认只在当前会话有效；经你确认保存后，新会话可以直接复用。对于有固定顺序或分支的任务，可以用 Workflow 把它们写进定义，模型只负责其中交给它的步骤。
- **安全边界与工作姿态正交可控。** 命令与子进程在受限模式下经 OS 级沙箱执行文件写隔离（macOS Seatbelt / Linux `bubblewrap`）；权限模式（`/mode`）、交互审批偏好（`/approval`）与协作模式（`/plan` 或 `Shift+Tab` 切换）彼此正交，互不耦合。
- **常用操作不用背命令。** 输入 `/` 查看补全（按使用频次排序），输入 `$` 显式调用技能，输入 `@` 附加文件或图片。不带参数的 `/provide`、`/model`、`/config` 均可从交互菜单操作；状态栏把目录、Git、模型、用量和上下文放在输入框上方，不接管整个终端。
- **四层模型治理与可插拔扩展。** `/provide` 管理渠道与模型种类（`chat` / `embedding`），`/model` 统一管理档位清单、角色绑定、思考强度与能力字典；记忆与知识库默认关闭，按协议按需切换内置或外置引擎。

## 安装与开始

### 从源码直跑（开发 / 自测）

需要 Python 3.11–3.13 和 [uv](https://docs.astral.sh/uv/)。在仓库根目录执行：

```bash
uv sync --frozen
scripts/aaa-dev.sh
```

`scripts/aaa-dev.sh` 是源码直跑入口：不打包、不装 wheel，当前目录就是工作区；改完代码退出重开即可。可以把它包一层放到 `PATH` 并命名为 `aaa-dev`，日常直接用 `aaa-dev`。

### 发布版安装（`v0.1.0` 发布后可用）

```bash
# 方式一：PyPI（需要 uv）
uv tool install amaterasu-agno-agent

# 方式二：GitHub Release 一键脚本（macOS / Linux / WSL，自动自举 uv 与 Python 3.13）
curl -fsSL https://github.com/LMQH/aaa/releases/latest/download/install.sh | sh
```

首次启动按向导填写模型渠道（内置 13 家主流平台预置）。之后直接在对话里给任务；随时用 `/provide` 管理渠道，或看[渠道配置说明](docs/extending/models-and-channels.md)。

### 试一次流程复用

1. 输入：「创建一个名为 `repo-brief` 的只读 Workflow：先读 README 和目录，再总结项目用途、运行入口和待确认的问题。现在运行一次，不改文件。」
2. 结果符合预期后，请主 Agent 保存这个 Workflow，并在终端确认。
3. 用 `/new` 开新会话，再输入：「用已保存的 `repo-brief` 检查当前仓库。」

保存的是**可再次执行的定义**，不是上一次的输出。委派统一在当前会话内后台并发执行，主会话可按需等待或在空闲后自动接收结果，进程退出即清理，不支持跨重启常驻。详见[委派机制](docs/delegation-design.md)。

### 常用入口

| 命令 | 用途 |
|---|---|
| `/provide` | 管理模型渠道、密钥、`chat`/`embedding` 种类与维度 |
| `/model` | 切换主对话档位表或具体模型及思考强度；`/model list` 管清单表，`/model roles` 管角色绑定，`/model info` / `refresh` 查刷能力字典 |
| `/mode` | 切换权限模式（`read-only` / `workspace-write` / `danger-full-access`） |
| `/approval` | 切换交互审批偏好（`hitl` / `on-request` / `never`） |
| `/plan` | 切换规划协作模式（`Shift+Tab` 循环协作模式，不改变权限与工具面） |
| `/session` | 查找和续聊已有会话；`/session results` 查看后台委派结果 |
| `/fork` | 回到某一轮之前，分叉成新会话再问；原会话保留 |
| `/insight` | 查看上下文十层构成与 token 估算（只读） |
| `/usage` | 查看按渠道与模型归类的用量和冻结花费 |
| `/memory` | 查看或切换记忆引擎（默认关闭，重启生效） |
| `/trust` | 查看或撤销项目代码扩展的仓库信任 |
| `/help` | 查看完整命令清单 |

初始权限为只读（`read-only`）；需要修改工作区时用 `/mode` 切换到 `workspace-write`。非交互模式可用 `aaa -p "任务"`（源码直跑用 `scripts/aaa-dev.sh -p "任务"`）执行单轮，或用 `--mode json` 消费逐行事件。全部参数、键位与退出码见[命令手册](docs/commands.md)。

## 当前可用范围

- **支持平台**：POSIX（macOS / Linux / WSL）为核心支持平台；Windows 仅通过 CI 基础自动化冒烟，真实终端交互走查与 OS 沙箱列为后置专项（当前显式降级为逐条审批或非交互硬拒）。
- **隔离边界**：macOS（Seatbelt）与 Linux（`bubblewrap`）提供受限模式下的 OS 级子进程文件写隔离，读与网络不在沙箱层拦截；内置文件工具在进程内消费同一策略强校验。
- **记忆与知识库**：默认关闭，按需开启；随包外置记忆引擎 [MiniViking](src/miniviking/README.md) 在首版中作为默认关闭的实验特性，不纳入首版主推范围。
- **后台委派边界**：支持单进程内的原生后台并发委派与结果回流，进程退出即清理，暂不支持跨重启恢复、工作树写隔离或运行中途干预。

## 文档

- [命令手册](docs/commands.md)：启动参数、键位、协作模式与全部斜杠命令用法。
- [扩展与自定义](docs/extending/README.md)：技能、自定义命令、协作模式、MCP、外置记忆/知识库引擎、启动动画、项目级扩展及配置方式。
- [项目级扩展](docs/extending/project-extensions.md)：仓库自带命令/技能与 `AGENTS.md` 的规则；本仓库的 `.aaa/` 即示例。
- [架构](docs/architecture.md)：如何复用 Agno 原生执行路径，以及 aaa 各层做什么。
- [构建与发布](docs/release.md)：发版门、安装脚本与发布渠道说明。
- [开发验证](tests/README.md)：源码直跑用 `scripts/aaa-dev.sh`；离线回归与真实渠道验收的运行方式。
