# HANDOFF

- 更新日期：2026-12-30
- 版本控制：git（`origin` → `https://github.com/LMQH/aaa.git`）；`main` 已推送；依赖由 `pyproject.toml` + `uv.lock` 复现。
- 当前状态：主会话由 Agno 原生 `Agent.run()` 驱动。委派（Agent/Team）与独立 Workflow（定义、只读随包脚本、`workflow-runs.db`、工具族与 `/workflow`）分属独立资产；`wait_agent` 共用后台信箱领取结果，未领取的结果在回合边界交还。独立 Workflow 支持 `inputs` JSON Schema 子集、command/脚本、parallel/condition/loop/router 与步骤级前台 HITL；后台/委派含 `human_review` 启动前拒绝。记忆默认关闭；通过 `/memory engine` 选择内置或外置，重启生效。内置技能 17 个（含 5 个 `create-*` 创建向导与 `deep-research` 深度研究）；技能脚本清单可见、`get_skill_script` 只读，执行统一经 `run_shell_command` 的沙箱与审批；`disable-model-invocation: true` 仅用于用户/项目自定义技能。开发自测入口为 `scripts/aaa-dev.sh` / `scripts/aaa-dev.cmd`，测试入口为 `./tests/run.sh` / `scripts/aaa-test.cmd`；已发 v0.1.0–v0.2.2，GitHub Release、PyPI 与 testPyPI 渠道可用（`amaterasu-agno-agent`）。
- 当前布局：Agent 家目录 `~/.aaa/agent/agents/<标识>/`（默认 Main Agent `amaterasu`），共享角色库 `~/.aaa/agent/roles/`，注册表 `~/.aaa/agent/agents.json`；用户技能默认只读当前 Agent 的 `skills/`（`skills.user_dirs = "self"`），项目级开发技能 `.aaa/skills/dev/SKILL.md` 需仓库 `skills` 信任。
- 文档分工：`AGENTS.md` 维护项目要求与流程，`docs/product-design.md` 维护产品总战略与边界，`docs/architecture.md` 维护系统结构与跨模块约定，模块 `DESIGN.md` 维护本模块机制与不变量，`README.md` 只讲用法。

## v0.2.1 已发布内容（2026-12-17）

### 卸载命令与卸载脚本

- **交付**：`aaa uninstall [-y|--yes]`、`scripts/uninstall.sh`、`scripts/uninstall.ps1` 与 `scripts/uninstall.cmd`。`aaa uninstall` 不进入会话、不触发数据迁移：先列出删除范围并确认（非交互环境必须 `--yes`），删除 `BASE_HOME_DIR`（默认 `~/.aaa`，尊重 `AAA_BASE_HOME`）整棵目录、配置中位于其外的自定义记忆/知识数据根目录与临时渲染缓存 `aaa-render`，再经 `uv tool uninstall amaterasu-agno-agent` 移除程序与命令；取消退出 1，无终端/用法问题退出 2。POSIX 与 Windows 脚本确认后优先委托新版 `aaa uninstall --yes`，旧版无该子命令时兜底执行 uv 移除与目录删除；Windows 脚本为 UTF-8 BOM，CMD 入口为 CRLF 并按需下载 `uninstall.ps1`。`release.yml`、`scripts/release.py`、`README.md`、`docs/commands.md`、`docs/release.md`、`src/aaa/cli/DESIGN.md` 已同步。
- **验证（2026-12-16，macOS arm64，Python 3.13）**：命令 `PYTHONPATH=src:tests .venv/bin/python -m unittest test_cli_uninstall test_cli_update -v` 与 `uvx ruff==0.17.6 check src/aaa/cli/uninstall.py src/aaa/cli/args.py src/aaa/cli/app.py scripts/release.py tests/test_cli_uninstall.py`；预期依据：解析与分派、取消/无终端保留数据、符号链接清理、外部不安全目录保护、自定义数据根清理、uv 卸载失败非零退出、真实 uv 隔离环境移除工具与数据、POSIX 与 PowerShell 脚本确认/兜底/委托分支均应覆盖；结果：卸载测试 21 项（含 PowerShell 脚本在 macOS pwsh 下）与更新测试 24 项全部通过，ruff 无错误；证据位置：`tests/test_cli_uninstall.py` 与本次终端验证记录。
- **未覆盖风险**：Windows CI 已运行 `test_cli_uninstall` 的 PowerShell 分支并通过；原生 CMD 入口与 Windows 上从 uv 工具环境运行时的延迟移除批处理分支未单独实机验证。

### 更新器修复与真实 uv 升级验收

- **修复**：按包名来源改为 `uv tool install PACKAGE@latest`；Release wheel 来源识别同时接受 `url` 与安装脚本使用的本地 `path`；`src/aaa/cli/update.py`、`src/aaa/cli/DESIGN.md`、`docs/release.md` 已同步。
- **验收测试**：`tests/test_cli_update.py` 的 `RealUvUpgradeTest` 在隔离 `UV_TOOL_DIR`/`UV_TOOL_BIN_DIR` 中验证：本地最小 wheel 的 `0.1.3` 精确锁定安装经真实 `upgrade_via_uv()` 升级到 `0.2.0`；安装脚本式本地 wheel 安装的 receipt 被识别为 Release wheel 来源；不走网络，随 `./tests/run.sh` 离线回归执行。
- **验证（2026-12-16，macOS arm64，Python 3.13）**：命令 `PYTHONPATH=src .venv/bin/python -m unittest tests.test_cli_update -v`；结果 24 项全部通过；另在隔离 uv 临时环境实测 `uv tool install amaterasu-agno-agent@latest` 将 `0.1.3` 升级到 `0.2.0` 并解除精确锁定；证据位置：`tests/test_cli_update.py` 与本次终端验证记录。
- **未覆盖风险**：已安装 `0.1.3` 或 `0.2.0` 旧更新器的用户无法靠旧代码取得本次修复，仍需手动执行一次 `uv tool install amaterasu-agno-agent@latest`；修复已随 `v0.2.1` 发布生效。

### Windows 安装脚本（2026-12-15）

- `scripts/install.ps1`（PowerShell 5.1+ / 7）与 `scripts/install.cmd`（CMD 入口）自举 `uv`，从 GitHub Release 下载 wheel 与 `SHA256SUMS` 并校验，支持 `-Version` / `-Wheel` / `-Mirror` / `-IndexUrl`，安装后由新版确认数据迁移；Windows 原生无 OS 沙箱，受限模式命令逐条确认。
- `src/aaa/cli/update.py`：`aaa update` 在 Release wheel 来源下按平台重跑 `install.sh` / `install.ps1`；`tests/test_cli_update.py` 覆盖 Windows 下载与运行 PowerShell 安装脚本。
- `.github/workflows/release.yml`：`smoke` 矩阵加入 `windows-latest`，通过 `install.cmd -Wheel` 走 `install.ps1` 安装并断言 `aaa --version`；`draft-release` 上传 `install.ps1` / `install.cmd`。`scripts/release.py verify` 按 tag 是否包含这两个脚本要求对应 Release 资产。
- `README.md`、`docs/release.md` 已同步 Windows 安装与卸载说明。安装与卸载脚本均已随 `v0.2.1` 发布。

## 当前待定与后续

- **共享记忆引擎服务（已实施）**：owner 2026-12-16 确认设计并授权开工；第一批已实现共享 miniviking 服务与本地 IPC/锁、新存储布局与 URI 契约、用户认知 `policy.toml`/权限/删除边界、旧数据迁移与卸载清理；第二批已实现 `/memory cognition / access / block`、用户认知冲突确认/显式提升/来源脱敏/导出导入、敏感信息前置拦截、禁记指令/词表与事件类召回时间衰减；第三批按 [`docs/memory-service-protocol-design.md`](docs/memory-service-protocol-design.md) 实现第三方服务记录、通用 HTTP/IPC 客户端、`aaa.memory_services` 插件与 `/memory service` 命令。设计总览见 [`docs/memory-engine-design.md`](docs/memory-engine-design.md)。
- **ChatGPT Plan 技术验证（2026-12-16，暂停）**：C1 完成——本地 mock 确认 Agno `OpenAIResponses` 默认发送 `stream:true`、`store:false`、`developer` 消息、顶层函数工具及 `reasoning`/`include` 字段。真实 SIWC 登录停在 C2：token exchange 返回 `400 invalid_grant`，未保存 token、未调用 `/v1/models` 或 `/v1/responses`；当前账号没有合格 ChatGPT 订阅，等 owner 准备好后继续 C2-C7。
- **订阅限额与 API 余额查看（2026-12-15，后续独立计划）**：单独设计查看 ChatGPT 订阅限额与各渠道 API 余额的命令；不纳入 `chatgpt-plan`，不改现有 `/usage`，当前不实施。
- **Windows OS 沙箱（后置专项）**：macOS Seatbelt 与 Linux `bwrap` 已落地；Windows OS 沙箱（Restricted Token + 目录 ACL + MIC）列为独立后置专项，当前显式上报不可用并由外层降级为逐条审批（非交互/子代理硬拒）。
- **隔离强度**：命令与子进程在受限模式下为 OS 内核级文件写隔离（macOS Seatbelt 同时拦截新建尚不存在的 `.git`/`.agents`/`.aws`/`.aaa`；Linux `bwrap` 以 `--ro-bind` 保护已存在的顶层受保护子目录）；内置文件工具在全平台为进程内 `SandboxPolicy` 强校验；读与网络不在 OS 沙箱层拦截。
- **Team 任务依赖（上游）**：Agno 3.1.12 的 `execute_task` 完成后不自动刷新已阻塞的依赖；领队在确认前置任务成功后用 Agno 原生 `update_task_status` 刷新依赖。
- **真实渠道覆盖**：P0 闭环与真实工具已通过 2026-11-24 真实渠道验收；压缩与归档检索 2026-11-25 重跑（P1.7、P1.8 PASS）；内置记忆写入→新会话注入以 2026-11-23 为准未重跑；miniviking BGE 语义检索真实端到端已通过；外部引擎经真实渠道的召回注入与 `cached_tokens` 上报仍未整体实测。
- **物理终端**：iTerm2 扩展键已实测；Terminal.app 不支持扩展键；本机 tmux 3.6a 需 `set -s extended-keys on` 与 `set -as terminal-features "xterm*:extkeys"`；其余终端（WezTerm、ghostty、VS Code、Warp、Windows Terminal）未真机验证。
- **发布**：`scripts/release.py` 人建 tag、手动 dispatch、`environment: release` 审批、草稿 Release；已发 v0.1.0–v0.2.2；PyPI Trusted Publishing（OIDC）与 CHANGELOG 校验/草稿提取 workflow 已合入 `main`，待下一次实际发版 tag 端到端验证。
- **平台**：Windows 脚本与 CI 冒烟已补；此前 Windows 实测启动、中文输出、文件/命令工具、后台任务、假模型对话与打包正常。剩余真实终端按键、Windows Terminal/conhost 呈现、按程序指定输出编码。
- **近期主线与规划（2026-12-30 定调）**：总战略定调为「一核多面」（`v0.2.2` 统一本地 Agent 核心已成型，向上按场景装配默认低门槛个人通用面 / 专业编码面 / 后续外部程序集成面；坚持克制精品、使用流畅、低上手门槛、不要求用户管理或理解 Git），总纲见 [`docs/product-design.md`](docs/product-design.md)；旧常驻/IM 网关与前置 Router 等过期设计已归档至 [`docs/archive/`](docs/archive/README.md)。现阶段以终端为第一主阵地打磨默认体验（细节需求交由产品侧拆解排期）；`aaa acp`（采用官方 `agent-client-protocol` SDK，[`docs/acp-design.md`](docs/acp-design.md)）、`miniviking` 轻量 MCP 出口、委派中途干预及透明写隔离记入 [`docs/memo.md`](docs/memo.md) 后续排期。其余按需/事件触发：终端键位 iTerm2+tmux 真机合测、外部记忆引擎真实召回与 `cached_tokens` 核实、剩余算力渠道协议补齐与 ChatGPT Plan 订阅验证。

## 当前验证证据

### 增量安全加固：git init 硬拒绝优先级与 env 合并短参（2026-12-30）

- 日期与环境：2026-12-30，北京时间，macOS arm64，独立 worktree `/Users/lmqhx/orca/workspaces/aaa/terminal-surface-impl`（分支 `LMQH/terminal-surface-impl`，基线 `e68f947`），`.venv`（Python 3.13），隔离临时 `AAA_BASE_HOME`、`AGNO_TELEMETRY=false`、`UV_OFFLINE=1`。
- 命令或人工步骤：`uvx --offline ruff==0.17.6 check && TMP_HOME="$(mktemp -d)" && trap 'rm -rf "$TMP_HOME"' EXIT && AAA_BASE_HOME="$TMP_HOME" AGNO_TELEMETRY=false UV_OFFLINE=1 ./tests/run.sh`。
- 预期依据：在 `src/aaa/boundary/policy.py` 将受限模式（`effective.mode != MODE_FULL`）下的 `git init` 硬拒绝判定提前至 `danger`（`confirm`）判定之前，确保混合命令（如 `sh -c 'git init && rm -rf .'`）在 `sandbox_available`/`escalate` 组合下均返回 `JUDGE_DENY`（`GIT_INIT_DENY_REASON`）；在 `src/aaa/boundary/dangerous_command.py` 的 `_after_env_prefix` 兼容 GNU `env` 合并短参（如 `-iS`、`-0vS`、内联 `-iS<cmd>`、`-iu`/`-iC` 并按 `-u` 消费参数语义正确处理 `-uS`），并在 `tests/test_critical_path.py` 与 `tests/test_sandbox.py` 补回归与负向用例。
- 结果：`uvx --offline ruff==0.17.6 check` 为 `All checks passed!`；全量 `./tests/run.sh` 为 **Ran 1363 tests in 60.141s — OK (skipped=2)**（0 失败，退出码 0）。
- 证据位置：`src/aaa/boundary/{policy,dangerous_command}.py`、`tests/test_{sandbox,critical_path}.py`。
- 未覆盖风险：仅在 macOS arm64 离线环境下实测，未在 Windows 实机复跑 `git_init_powershell_script`；全量日志仍含既有 SQLite/锁文件 `ResourceWarning`（退出码为 0）。

### 安全门禁 BLOCK 缺陷修复与回归复验（2026-12-30）

- 日期与环境：2026-12-30，北京时间，macOS arm64，独立 worktree `/Users/lmqhx/orca/workspaces/aaa/terminal-surface-impl`（分支 `LMQH/terminal-surface-impl`，基线 `faca398`），`.venv`（Python 3.13），隔离临时 `AAA_BASE_HOME`、`AGNO_TELEMETRY=false`、`UV_OFFLINE=1`。
- 命令或人工步骤：
  1. 只读 Python 逐条复验全部 P0 攻击向量（`sudo`/`env` 选项穿透、`env -S`、无冒号 `${DIR-}`/`${DIR=}`、`command`/`exec`、`cmd /k` 与引号/括号变体）及 P1 脱敏/bidi/fail-closed 断言。
  2. `uvx --offline ruff==0.17.6 check && TMP_HOME="$(mktemp -d)" && trap 'rm -rf "$TMP_HOME"' EXIT && AAA_BASE_HOME="$TMP_HOME" AGNO_TELEMETRY=false UV_OFFLINE=1 ./tests/run.sh`。
- 预期依据：独立安全盲审报告 `BLOCK` 清单（2 项 P0 绕过 + 4 项 P1 加固）：P0-1 新增 `_after_sudo_prefix`、扩展 `_after_env_prefix`（含 `-u`/`--unset`/`-C`/`--chdir`/`-0`/`--null`/`-v`/`--debug`/`-S`/`--split-string`）并在 `_match` 与 `_match_git_init` 复用；P0-2 `critical_path.py` 覆盖无冒号 `${DIR-}`/`${DIR=}`、`_match` 与 `_match_git_init` 穿透 `exec`/`command`（跳过 `-p`/`-a` 等且排除 `command -v`/`-V`）、Windows `cmd` 兼容 `/k` 并抽离 `_cmd_segments`/`_normalize_cmd_segment` 去除外层成对引号/括号与重拆单一加引号串；P1-1 `service_client.py:_sanitize_reason` 与 `miniviking/llm.py:_clean_reason` 补齐 `AIza...`/`ghp_...`/`api_key=...`/`?key=...`/`xoxb-...`/`https://user:pass@...`/ANSI/OSC/bidi 脱敏；P1-2 `cli/run.py` 审批卡片改用 `safe_text`；P1-3 `cli/errors.py:safe_text` 补齐 `?key=...`/`&key=...`/`xox[baprs]-...`；P1-4 `_sandbox_exec.py` 在 `policy.mode != MODE_FULL` 且 `sandbox is None` 时 fail-closed 拒绝执行。
- 结果：全部 P0/P1 复现向量与负向检查通过；`uvx --offline ruff==0.17.6 check` 为 `All checks passed!`；全量 `./tests/run.sh` 为 **Ran 1363 tests in 65.560s — OK (skipped=2)**（0 失败，退出码 0）。
- 证据位置：`src/aaa/boundary/{dangerous_command,critical_path}.py`、`src/aaa/memory/service_client.py`、`src/miniviking/llm.py`、`src/aaa/cli/{errors,run}.py`、`src/aaa/tools/builtin/_sandbox_exec.py`、`tests/test_{critical_path,sandbox,memory_service,miniviking,cli_errors,approval_unsandboxed}.py`。
- 未覆盖风险：本机仅在 macOS arm64 离线环境下实测，未在 Windows 实机复跑 `cmd.exe` 解析与 `bwrap` 写隔离；全量日志仍含既有 SQLite/锁文件 `ResourceWarning`（退出码为 0）；审查报告中未列入本轮的 `override_key` 绑定 `background`/`escalate` 与 `plan_ui.sync` `on_ready` 保持原状。

### 终端默认面收口（P0 全 16 项 + P1 全 4 项，2026-12-30）

- 日期与环境：2026-12-30，北京时间，macOS arm64，独立 worktree `/Users/lmqhx/orca/workspaces/aaa/terminal-surface-impl`（分支 `LMQH/terminal-surface-impl`，基线 `42f5cba`），`.venv`（Python 3.13），隔离临时 `AAA_BASE_HOME`、`AGNO_TELEMETRY=false`、`UV_OFFLINE=1`。
- 命令或人工步骤：
  1. 定向单测与 ruff：H1（`tests.test_cli_memory tests.test_mcp_command tests.test_knowledge tests.test_interactive_coordinator`）、H2（`tests.test_miniviking tests.test_memory_service tests.test_cli_memory`）、H3（`tests.test_cli_key_input tests.test_cli_keys` 及真实 PTY `pty_cases.newline_hint_case`）。
  2. 全量离线回归：`TMP_HOME="$(mktemp -d)" && trap 'rm -rf "$TMP_HOME"' EXIT && AAA_BASE_HOME="$TMP_HOME" AGNO_TELEMETRY=false UV_OFFLINE=1 ./tests/run.sh`。
  3. 静态与门禁：`uvx --offline ruff==0.17.6 check`、`git diff 42f5cba..HEAD --stat -- AGENTS.md pyproject.toml uv.lock`、7 份变更文档的 41 条站内相对链接校验与 `git diff --check`。
- 预期依据：[`docs/plans/terminal-surface-prd.md`](docs/plans/terminal-surface-prd.md)（16 项 P0 + 4 项 P1）与技术 Spec——批次 1/2 落地 P0 全部 16 项（`d34ae2b`–`c4dc803`）；批次 3（切片 H）落地 P1-1（`52dbcab`：仅需重启且成功的变更提示 `/restart`）、P1-2（`e061a78`：`miniviking` `status` RPC 暴露实际蒸馏状态与脱敏原因、启动与 `/memory` 展示「已启用 / 机械摘要 / 未知」、旧服务缺字段未知、独立模型有效不按主渠道误报、嵌入安装按实际管理器与 `pyproject.toml` 发行名 `amaterasu-agno-agent` 复用 `embedding` extra 并区分依赖与权重失败及超时归位可重试）、P1-4（`1b25a70`：SSH/tmux/能力未知终端提示 `Ctrl+J 换行` 且保留 `Shift+Enter`）与 P1-3（对齐 `docs/commands.md`、`README.md`、`docs/quickstart.md` 及 `src/aaa/{cli,memory}/DESIGN.md`、`src/miniviking/DESIGN.md`）。
- 结果：
  - H1 定向：96 项 OK，ruff 0 错误。
  - H2 定向：84 项 OK（复核 `DistillStatusTest` 3 项 OK），ruff 0 错误。
  - H3 定向：34 项 OK，真实 PTY `PTY-newline-hint` PASS（`SSH 环境显示 Ctrl+J 换行提示并成功提交多行输入`），ruff 0 错误。
  - 全量 `./tests/run.sh`：**Ran 1361 tests in 64.284s — OK (skipped=2)**（0 失败，退出码 0）。
  - `uvx --offline ruff==0.17.6 check`：`All checks passed!`。
  - `git diff 42f5cba..HEAD --stat -- AGENTS.md pyproject.toml uv.lock`：空（未改动任何受保护文件）。
  - 站内相对链接校验：`checked=41 broken=0`。
- 证据位置：`src/aaa/cli/commands/{memory,extensions,knowledge}.py`、`src/miniviking/{llm,engine,service,embed_install}.py`、`src/aaa/memory/service_client.py`、`src/aaa/cli/{key_input,app}.py`、`tests/test_{cli_memory,mcp_command,knowledge,interactive_coordinator,miniviking,memory_service,cli_key_input,cli_keys}.py`、`tests/pty_cases.py`、`README.md`、`docs/{quickstart,commands}.md`、`src/aaa/{cli,memory}/DESIGN.md`、`src/miniviking/DESIGN.md` 与本次终端验证记录。
- 未覆盖风险：本机仅在 macOS arm64 离线环境下实测，未覆盖 Linux `bwrap` 实机写隔离、Windows 原生与 named pipe、pipx 实机安装环境、真实网络模型调用（含 Anthropic/Gemini 线上探查与真实 Hugging Face 模型权重下载）及全量测试日志中偶发的既有 `ResourceWarning`（测试退出码仍为 0）。

### CHANGELOG 与草稿 Release

- 日期与环境：2026-12-29，北京时间，macOS arm64，项目独立 worktree 的 `.venv`（Conda Python 3.13.12，`uv sync --frozen --extra embedding` 退出 0）。
- 命令或人工步骤：`./tests/run.sh`、`AGNO_TELEMETRY=false ./tests/run.sh`、`PYTHONPATH=src:tests .venv/bin/python -W error::ResourceWarning -m unittest discover -s tests -p test_changelog.py -v`、`uvx --offline ruff==0.17.6 check`、`git diff --check`，对七个 tag 运行 `.venv/bin/python scripts/changelog.py check <tag>`，用 PyYAML 解析 `release.yml` 并对 `draft-release` 的 shell 步骤运行 `bash -n`，执行实际提取步骤和 `.venv/bin/python scripts/changelog.py draft v0.2.1 v0.2.2`。
- 预期依据：Maxwell 定稿原文、GitHub 已发布 Release 与本地 tag，版本节须可提取正文，缺节或旧 tag 缺工具时终止草稿 job。
- 结果：两次全量均退出 0，各运行 1299 项（1297 通过、2 跳过），新增定向 8 项通过。默认运行有 Agno 测试遥测，关闭遥测复跑后日志未出现该请求，仍有 SQLite 连接未关闭警告。七节校验及提取成功，末节未带入版本链接。缺节和旧 tag 缺工具分支均退出 1。YAML、shell 语法与 ruff 通过，workflow 其他 jobs 与基线一致。
- 证据位置：`CHANGELOG.md`、`tests/test_changelog.py`、`.github/workflows/release.yml` 与本专项 PR 验证记录。
- 未覆盖：本机测试未调用 GitHub 的真实草稿发布接口，GitHub Actions 与首个合入后 tag 的端到端发布待实际发布流程验证。

### 架构深化重构（C1–C6 全量落地，2026-12-28）

- 日期与环境：2026-12-28，macOS arm64，项目 `.venv`（Python 3.13），隔离临时目录与真实 PTY。
- 命令或人工步骤：`uvx --offline ruff==0.17.6 check src/ tests/`；`./tests/run.sh`；真实 PTY 用例 `P2.14`、`P2.15`、`P5.1`。
- 预期依据：架构深化评审 6 项候选全部落地且不破坏既有外部契约与 `AGENTS.md` 红线——C1 抽离零 `prompt_toolkit` 依赖的无头 `InteractiveCoordinator`（`cli/app.py` 净减 833 行）并新增 17 项无 TTY 单元测试；C2 `plan_agent_assembly`/`AgentBlueprint` 统一 `runtime/agent.py` 与 `insight/collect.py` 修复 `plan`/角色漂移；C3 `sandbox._process.run_managed_subprocess` + `kill_process_tree` + `run_foreground_command` 统一前台 shell/PowerShell/Workflow 命令执行并补齐 Windows 树杀与 Workflow 协作取消；C4 深化 `config/settings.Key` 消除 7 张平行影子表并修复 `log.level` 外泄校验；C5 `cli/run.py` 抽离 `_RunContextScopes` 与 `_EventStreamReducer` 并消除三 adapter Emitter 的 `isinstance` 嗅探；C6 统一 `resolve_model_spec`、修复 `capabilities.py` 漏网 `ultra`、共享单份 `ActorFactory` 与 `runtime/_subactor_support.py`，并统一 `AppState._commit_runtime_change` 配置事务。
- 结果：全仓库 `ruff check src/ tests/` 全通过；全量 `./tests/run.sh` 共运行 **1291 项，全部 OK（skipped=2）**；真实 PTY 用例 `P2.14`、`P2.15`、`P5.1` 全部 PASS。同步修复了 3 个 CI 阻塞项：`RealUvUpgradeTest` 改用 `UV_OFFLINE=1` + 隔离 `UV_CACHE_DIR` / `UV_NO_CONFIG=1` 彻底离线隔离；`test_assembly_blueprint.py` 关闭临时 `SqliteDb` 避免 Windows `[WinError 32]`；`model/transport.py` 在 Windows 下以 50ms 切片 `select` 唤醒阻塞读实现跨平台亚秒级模型取消。
- 证据位置：`src/aaa/cli/{session_coordinator,app,state,run,settings_view,commands/settings}.py`、`src/aaa/config/settings.py`、`src/aaa/model/{catalog,capabilities}.py`、`src/aaa/runtime/{agent,_subactor_support,roles,actors,delegation,delegation_background,workflow_runtime,workflow_tools}.py`、`src/aaa/insight/collect.py`、`src/aaa/sandbox/{_process,_posix}.py`、`src/aaa/tools/builtin/{_sandbox_exec,processes,powershell}.py`、`src/aaa/workflow/assembly.py`、`tests/{test_interactive_coordinator,test_assembly_blueprint,test_foreground_runner,test_cli_settings,test_cli_run_lifecycle,test_model_governance}.py`。
- 未覆盖风险：Windows 实机下的 `taskkill /T /F` 与 `PowerShellTools` 进程树清理仅经 mock 单元测试验证。经 owner 确认已删除极浅转发文件 `src/aaa/model/glm.py`（合入 `provider.py`）与 `src/aaa/cli/commands/agents.py`（`dispatch.py` 直接调用 `agents_view.run`）。

### 第 5 项：Deep Research 技能、`web_fetch` 抓取与只读子代理联网放行（2026-12-28）

- 日期与环境：2026-12-28，macOS arm64，项目 `.venv`（Python 3.13），`httpx.MockTransport` 与隔离临时目录。
- 命令或人工步骤：`PYTHONPATH=src:tests .venv/bin/python -m unittest tests/test_deep_research_tools.py tests/test_web_search.py tests/test_cli_settings.py tests/test_delegation.py tests/test_small_model_and_timeout.py tests/test_insight.py tests/test_skill_packs.py -v`；`uvx --offline ruff==0.17.6 check src/aaa/tools/builtin/web_fetch.py src/aaa/tools/builtin/web_search.py src/aaa/config/settings.py src/aaa/cli/settings_view.py src/aaa/runtime/agent.py src/aaa/insight/collect.py tests/test_deep_research_tools.py`；`./tests/run.sh`。
- 预期依据：新增内置 `deep-research` 技能对接 `delegate_task`/`wait_agent`/`web_search`/`web_fetch`；新增内置只读 `web_fetch` 具备公网 IP/重定向 SSRF 防护、HTML 清洗、字符与字节截断、二进制拒绝与协作取消；`web_search` 与 `web_fetch` 均标注 `read_only=True` 使只读委派子代理可异步端到端执行；`tools.web_search` 与 `tools.web_fetch*` 均为 `APPLY_RUNTIME` 且完整映射至 `/config` 6 页签；小模型 `core_only=True` 不挂载。
- 结果：定向回归 **94 项全部 OK**（含新增 `test_deep_research_tools.py` 7 项，真实 Agno `ActorFactory` + `child.arun()` 子代理端到端连续调用 `web_search` + `web_fetch` 通过，`/config` 6 页签全覆盖门禁通过）；ruff 全过；全量 `./tests/run.sh` 运行 **1247 项，1244 通过、2 跳过**，唯一失败为未触及的既有本机环境用例 `test_cli_update.RealUvUpgradeTest.test_upgrades_exact_version_pinned_install`。
- 证据位置：`src/aaa/builtin_skills/deep-research/SKILL.md`、`src/aaa/tools/builtin/{web_fetch,web_search}.py`、`src/aaa/config/settings.py`、`src/aaa/cli/settings_view.py`、`src/aaa/runtime/agent.py`、`src/aaa/insight/collect.py`、`src/aaa/tools/DESIGN.md`、`tests/test_deep_research_tools.py`。
- 未覆盖风险：真实公网站点（含 TLS/CDN/多跳重定向）与真实多子代理联网并发调研未在本轮离线测试中实测。

### 第 22 项：压缩防锁死、残缺工具 JSON 出站兜底与 HTML 报错清洗（2026-12-25）

- 日期与环境：2026-12-25，macOS arm64，项目 `.venv`（Python 3.13），本地回环严格校验 mock HTTP 服务与隔离临时目录。
- 命令或人工步骤：`PYTHONPATH=src:tests .venv/bin/python -m unittest tests/test_tool_call_sanitize.py tests/test_cli_errors.py tests/test_stop_cancellation.py tests/test_small_model_and_timeout.py tests/test_cli_run_lifecycle.py tests/test_cli_controller.py -v`；`uvx --offline ruff==0.17.6 check src/aaa/runtime/agent.py src/aaa/model/transport.py src/aaa/cli/errors.py tests/test_tool_call_sanitize.py tests/test_cli_errors.py`。
- 预期依据：`build_agent` 关闭 `Compaction.enforce_min_fold_ratio` 避免满窗跳过压缩；`transport.sanitize_chat_completion_request` 对合法 `/chat/completions` 请求零字节改动，对截断产生的非法 `tool_calls[].function.arguments` 包装为 `{"_malformed_arguments": 原文}`、对纯空白参数归一为 `"{}"` 并更新 `Content-Length`；`cli/errors.display_message` 识别上游 HTML 错误页并按 `<pre>` → `<h1>` → 非泛泛 `<title>` → 正文首行提取可读摘要（完整原文照旧入日志），超长/多行非 HTML 错误压缩并截断至 400 字符以内，短错与静默鉴权行为不变。
- 结果：定向回归 **91 项全部 OK**（含新增 `test_tool_call_sanitize.py` 5 项含严格服务端 500 对照端到端测试、新增 `test_cli_errors.py` 8 项含 Express/LM Studio 500 HTML 复现）；ruff 全过。
- 证据位置：`src/aaa/runtime/agent.py`、`src/aaa/model/transport.py`、`src/aaa/cli/errors.py`、`src/aaa/{runtime,model}/DESIGN.md`、`tests/test_tool_call_sanitize.py`、`tests/test_cli_errors.py`。
- 未覆盖风险：异步 `arun` 后台子代理未使用同步 `httpx.Client`，不经过 `sanitize_chat_completion_request`；真实 LM Studio 满窗恢复链路未在本轮离线验证中实机复跑。

### 第 21 项：`/usage` 页签层级、快捷键右对齐与底栏打磨（2026-12-25）

- 日期与环境：2026-12-25，macOS arm64，项目 `.venv`（Python 3.13），隔离临时目录。
- 命令或人工步骤：`PYTHONPATH=src:tests .venv/bin/python -m unittest tests/test_aux_usage.py tests/test_cli_theme_tokens.py tests/test_usage_ledger.py tests/test_units.py -v`；`uvx --offline ruff==0.17.6 check src/aaa/cli/ui.py src/aaa/cli/report.py src/aaa/cli/commands/usage.py tests/test_aux_usage.py`。
- 预期依据：一级模型类型页签选中亮青加粗 `◆` + 未选中浅灰 `usage.tab`，右侧以更淡斜体 `usage.keyhint` 右对齐显示 `Shift+Tab / Tab`（中窄屏降级 `S-Tab / Tab` / `Tab`）；二级时间周期页签选中亮白加粗 `▸`（`usage.period.selected`）+ 未选中暗灰，右侧同色同深浅右对齐 `← →`；底部未定价/图例脚注留空行并走 `usage.footnote` 淡化；多页全屏报告面板统一显示底栏操作提示（`Shift+Tab / Tab 切类型 · ← → 切周期 · ↑↓ 滚动 · Esc 关闭`）。
- 结果：定向回归 **132 项全部 OK**（含主题 token 全量门禁、`/usage` 样式可解析性与新页签层次/对齐/样式隔离断言）；ruff 全过。
- 证据位置：`src/aaa/cli/{ui,report,commands/usage}.py`、`tests/test_aux_usage.py`。
- 未覆盖风险：实机各终端主题（`default`/`light`/`contrast`/`neon`/`ansi`）下的 `/usage` 全屏观感待用户用 `scripts/aaa-dev.sh` 目视确认。

### 第 19 项：状态条工作模式、沙箱图标与思考强度水位图标/动效（2026-12-25）

- 日期与环境：2026-12-25，macOS arm64，项目 `.venv`（Python 3.13），隔离临时目录与真实 PTY。
- 命令或人工步骤：`PYTHONPATH=src:tests .venv/bin/python -m unittest tests/test_cli_todo_git.py tests/test_model_governance.py tests/test_cli_permissions.py tests/test_cli_theme_tokens.py tests/test_cli_settings.py tests/test_collaboration_modes.py -v`；`PYTHONPATH=src:tests .venv/bin/python tests/e2e.py --pty --only P2.14`；`PYTHONPATH=src:tests .venv/bin/python tests/e2e.py --pty --only P2.15`；`PYTHONPATH=src:tests .venv/bin/python tests/e2e.py --pty --only P5.1`；`uvx --offline ruff==0.17.6 check ...`。
- 预期依据：状态条按 `标识 → 工作模式 → 沙箱图标 → 模型[ 思考水位图标] → 目录 → Git → 用量 → 上下文` 排列；工作模式显示文本名（`default` muted，其余强调色），上方角标行仅 `default` 不占行（`plan` 与 `goal` 保留）；仅沙箱写边界与降级态图标化（`▢`/`▣`/`▲`，无沙箱降级追加 `!`），审批偏好不做图标、非默认（`hitl`/`never`）以文本附带；思考强度新增 `ultra` 档（共 10 档）并以圆形扇面水位与实心五角星图标展示（`default` 隐藏、`off` `○`、`on` `◉`、`minimal`/`low` `◔`、`medium` `◑`、`high` `◕`、`xhigh` `●`、`ultra`/`max` `★`），`/model` 思考强度菜单同步图例；空闲时 `off` 走暗色、其余开启档统一走常规前景色 `fg`（不抢告警色），运行中真彩且 `ui.motion=full` 时复用 `_motion_tick` 点亮呼吸灯与高档流光变色（空闲零常驻定时器）。
- 结果：定向回归 **137 项全部 OK**（含 `tests/test_cli_todo_git.py`、`tests/test_model_governance.py`、`tests/test_cli_permissions.py`、`tests/test_cli_theme_tokens.py`、`tests/test_cli_settings.py`、`tests/test_collaboration_modes.py`）；P2.14、P2.15、P5.1 三条 PTY 均 PASS；ruff 全过。
- 证据位置：`src/aaa/model/{governance,provider}.py`、`src/aaa/cli/{ui,state,app,settings_view,commands/permissions,commands/model}.py`、`src/aaa/{cli,model}/DESIGN.md`、`tests/test_cli_todo_git.py`、`tests/test_model_governance.py`、`tests/pty_cases.py`。
- 未覆盖风险：Windows Terminal/conhost 下 `▢`/`▣`/`▲`/`○`/`◉`/`◔`/`◑`/`◕`/`●`/`★` 的字形与 24-bit 呼吸灯呈现未在 Windows 实机目视确认；`ultra` 档位对真实 OpenAI 端点的线上响应未实测。

### 第 18 项：超时治理、小窗口自适应与小模型适配模式（2026-12-25）

- 日期与环境：2026-12-25，macOS arm64，项目 `.venv`（Python 3.13），本地回环 mock HTTP 服务与隔离临时目录。
- 命令或人工步骤：`PYTHONPATH=src:tests .venv/bin/python -m unittest tests/test_small_model_and_timeout.py tests/test_extensions.py tests/test_cli_settings.py tests/test_insight.py tests/test_prompt_assembly.py tests/test_goal_mode.py tests/test_units.py -v`；`uvx --offline ruff==0.17.6 check`（全部改动文件）；`./tests/run.sh`。
- 预期依据：`docs/stop-and-small-model-design.md` Part B：`model.timeout=600` 分项 `httpx.Timeout`、`goal.judge_timeout=60`、小窗口 5 件套自适应（8k/16k 压缩阈值不退化、128k+ 保持原值）、LM Studio/Ollama 本地窗口探测与向导提醒、`model.small_model_mode`（`auto`/`on`/`off`，默认 `auto`）精简核心工具与紧凑提示词且保留显式记忆/知识库与安全边界、`/insight` 与启动状态块同源展示、本地同端点/小模型跳过 `prediction`（独立非本地 `tiny` 不跳过）。
- 结果：定向回归全部通过（含 `tests/test_small_model_and_timeout.py` 7 项与 `/config` 6 页签全覆盖门禁）；ruff 全部通过；完整 `./tests/run.sh` 共运行 1225 项，1222 通过、2 跳过、1 项失败为既有本机环境用例 `test_cli_update.RealUvUpgradeTest.test_upgrades_exact_version_pinned_install`（未修改 update 模块）。
- 证据位置：`src/aaa/config/{settings,loader}.py`、`src/aaa/model/transport.py`、`src/aaa/context/params.py`、`src/aaa/tools/{assemble,builtin/processes}.py`、`src/aaa/runtime/{agent,prompt,prompts/SYSTEM-compact.md}`、`src/aaa/insight/collect.py`、`src/aaa/cli/{settings_view,prediction,state,app,commands/channel,commands/insight}.py`、`tests/test_small_model_and_timeout.py`、`docs/stop-and-small-model-design.md`。
- 未覆盖风险：真实本地 Ollama / LM Studio 服务与本地 GGUF 推理模型的多轮工具调用实测未在本轮离线验收中运行；Windows PowerShell 下的小模型适配工具数按代码分支保留，未在 Windows 实机验证。

### 第 16 项深化：可中止模型传输层与停止态细化（2026-12-25）

- 日期与环境：2026-12-25，macOS arm64，项目 `.venv`（Python 3.13，httpcore 1.0.9），本地回环 HTTP 假服务与隔离临时目录。
- 命令或人工步骤：`PYTHONPATH=src:tests .venv/bin/python -m unittest tests/test_stop_cancellation.py tests/test_cli_controller.py tests/test_delegation.py tests/test_workflow.py tests/test_units.py -v`；`PYTHONPATH=src:tests .venv/bin/python tests/e2e.py --pty --only P2.14`；`uvx --offline ruff==0.17.6 check src/aaa/model/transport.py src/aaa/model/provider.py src/aaa/model/catalog.py src/aaa/model/binding.py src/aaa/runtime/actors.py src/aaa/cli/controller.py src/aaa/cli/run.py src/aaa/cli/app.py tests/test_stop_cancellation.py`。
- 预期依据：`docs/stop-and-small-model-design.md` Part A：OpenAI/Anthropic 透传 `max_retries=0` 消除双重重试；同步路径按 `CancelScope` 仅 `shutdown(SHUT_RDWR)` 活跃 socket 唤醒阻塞读并直达 Agno 原生取消收尾（0 重试、连接池可立刻复用、并发双请求互不干扰）；异步子代理不注入同步 `httpx.Client`；停止态活动行文案按阶段细化。
- 结果：定向回归 **171 项全部 OK**（含 `tests/test_stop_cancellation.py` 11 项：8s prefill 卡死与 8s SSE 中途卡死按取消均 `<1.5s` 退出、`requests==1`、`summary["cancelled"]=True` 且取消后同连接池下轮正常完成，并发隔离与 `stopping_label` 全通过）；P2.14 PTY PASS；ruff 全过。
- 证据位置：`src/aaa/model/transport.py`、`src/aaa/model/{provider,catalog,binding}.py`、`src/aaa/runtime/actors.py`、`src/aaa/cli/{controller,run,app}.py`、`tests/test_stop_cancellation.py`、`docs/stop-and-small-model-design.md`。
- 未覆盖风险：Gemini（`google-genai`）无标准 `http_client` 装配口，保持协作式取消；真实 HTTPS 代理隧道下的取消仅验证了保留环境变量 mounts 包装逻辑，未连接外部代理实测；Windows 下 `socket.shutdown(SHUT_RDWR)` 行为未实机验证。

### 独立 Workflow 资产（2026-12-24）

- 日期与环境：2026-12-24，macOS arm64，项目 `.venv`（Python 3.13），离线假模型与临时目录隔离；真实 Seatbelt 写隔离用例在同一环境执行。
- 命令或人工步骤：`PYTHONPATH=src:tests .venv/bin/python -W error::ResourceWarning -m unittest tests.test_workflow tests.test_delegation tests.test_delegation_usage tests.test_prompt_assembly tests.test_cli_settings tests.test_collaboration_modes tests.test_insight tests.test_usage_ledger -v`；`uvx --offline ruff check src/aaa/workflow src/aaa/runtime/... src/aaa/cli/commands/workflow.py tests/test_workflow.py`（本次改动源码与测试）；`./tests/run.sh`。
- 预期依据：`src/aaa/workflow/DESIGN.md`、`docs/delegation-design.md`、`docs/architecture.md`、`src/aaa/runtime/DESIGN.md`、`docs/commands.md` 与 `builtin_skills/create-workflow` 的独立 Workflow 契约（独立定义/注册表/脚本/运行库、输入 schema、loop/router/condition、前台 HITL + `continue_run`、后台拒绝 `human_review`、步骤事件、运行记录、用量归因、旧 workflow 委派包拒绝）。
- 结果：定向回归 157 项全部 OK（含 `tests/test_workflow.py` 17 项：私有 actor/嵌套 workflow、并行与无效拒绝、HITL 保存精确快照与覆盖拒绝、前台确认/拒绝与原生续跑、嵌套 human_review 后台拒绝、inputs schema 与后台结构化运行、command 失败单次执行与 condition、loop 结束条件与 router 分支、脚本 staging/只读保存/SHA-256 篡改拒绝、危险命令与无沙箱硬拒、Seatbelt 写隔离、运行记录/CLI `/workflow`、`public:` 旧包拒绝、步骤事件与账本 `workflow_db` 归因）；ruff 全部通过；`./tests/run.sh` 共 1195 项，1192 通过、2 跳过、1 个错误为既有环境相关用例 `RealUvUpgradeTest.test_upgrades_exact_version_pinned_install`（本机 uv 0.13.7 对 `PACKAGE@latest` 解析到缓存的 0.2.1，非本轮改动的更新路径，单测独立可复现）。
- 证据位置：`src/aaa/workflow/{definition,registry,assembly}.py`、`src/aaa/runtime/{actors,workflow_runtime,workflow_tools,delegation,delegation_registry,delegation_background}.py`、`src/aaa/cli/commands/workflow.py`、`tests/test_workflow.py`、本次终端验证记录。
- 未覆盖风险：交互式终端下 `/workflow run` 的 prompt_toolkit 前台审批真实 PTY 操作未实机走查；真实渠道下的 Workflow 步骤事件/用量未联调；Windows 仅通过透传沙箱单测，无原生沙箱；`test_cli_update` 的真实 uv 升级在 uv 0.13.7 本机缓存环境存在上述既有解析偏差。

### 共享 miniviking 引擎第一批（2026-12-16）

- 日期与环境：2026-12-16，macOS arm64，项目 `.venv`（Python 3.13），隔离临时 engine root；Windows named pipe 未实机运行。
- 命令或人工步骤：`PYTHONPATH=src:tests .venv/bin/python -m unittest test_memory_service test_memory_migration test_cli_uninstall test_miniviking test_cli_memory test_memory_engine`；`./tests/run.sh`；`uvx ruff==0.17.6 check` 涉及源码与新增测试；从非仓库工作目录运行 `test_memory_service` 验证子进程导入路径。
- 预期依据：`docs/memory-engine-design.md` 第一批实施门禁、存储/URI 契约、用户认知策略、迁移与卸载边界。
- 结果：定向回归 115 项 OK；完整离线回归 1126 项 OK（skipped=1）；ruff 全部通过；服务端覆盖共享实例锁、UDS JSON-RPC 自动拉起/关闭与断线重连、注册表 `miniviking` 路由、旧 URI 兼容、账号隔离、`policy.toml` 读写/损坏拒绝与贡献拦截、删除实例保留用户认知、权限目录/文件；迁移覆盖旧目录/模型/配置/任务迁移、停止引擎、索引重建、保留同根其他引擎、冲突与共享旧根拒绝；卸载覆盖自定义 engine root 停止与清理。独立代码审查发现的 POSIX 断线重连、Windows named pipe 空闲超时、迁移索引/停机、删除与后台任务竞态阻断项已修复并回归。
- 证据位置：`tests/test_memory_service.py`、`tests/test_memory_migration.py`、`tests/test_cli_uninstall.py`、`tests/test_miniviking.py`、`src/miniviking/service.py`、`src/miniviking/store.py`、`src/aaa/memory/local_ipc.py`、`src/aaa/memory/migration.py`。
- 未覆盖风险：Windows named pipe 仅实现适配分支未实机验证；第三方服务化协议仍按设计门禁未实施；旧 `inherit=true`/host embedding 配置迁移仍需后续补充明确解析策略。`/memory` 用户认知治理已在第二批补齐。

### 共享 miniviking 第二批用户认知治理（2026-12-16）

- 日期与环境：2026-12-16，macOS arm64，项目 `.venv`（Python 3.13），隔离临时 engine root。
- 命令或人工步骤：`PYTHONPATH=src:tests .venv/bin/python -m unittest test_memory_governance test_memory_service test_memory_migration test_cli_memory test_miniviking test_cli_uninstall test_memory_engine`；`uvx ruff==0.17.6 check` 涉及源码与新增测试；`./tests/run.sh`。
- 预期依据：`docs/memory-engine-design.md` 第二批用户认知治理、安全拦截、时间衰减与验收标准。
- 结果：定向回归 **125 项 OK**；ruff 全部通过；新增覆盖凭据脱敏、用户“不要记住”与禁记词表前置拦截、明确陈述优先于推断、冲突保留与确认 supersede、显式提升、用户认知编辑/删除/确认/导出/导入、来源引用与变更日志脱敏、事件类召回时间衰减且不自动物理删除、`/memory cognition / access / block` CLI 接线与共享服务 RPC。完整 `./tests/run.sh` 运行 1156 项通过（skipped=1）；设置页签映射已覆盖 `aux/recap/prediction`，`test_cli_settings` 通过。
- 证据位置：`tests/test_memory_governance.py`、`tests/test_memory_service.py`、`src/miniviking/{safety,engine,store,config,tools}.py`、`src/aaa/cli/commands/memory.py`、`src/aaa/memory/service_client.py`。
- 未覆盖风险：Windows named pipe、真实渠道下的记忆治理交互未实测；时间衰减默认关闭，需通过引擎配置或 `/memory config` 显式开启。第三方服务化协议已在第三批实施。

### 共享 miniviking 第三批第三方服务化引擎（2026-12-17）

- 日期与环境：2026-12-17，macOS arm64，项目 `.venv`（Python 3.13）；使用本机回环 mock HTTP/JSON-RPC 服务与临时目录/Unix socket，不发外部网络请求。
- 命令或人工步骤：`PYTHONPATH=src:tests .venv/bin/python -m unittest test_memory_services_external test_memory_service test_memory_migration test_memory_governance test_cli_memory test_memory_engine test_cli_uninstall`；`uvx ruff==0.17.6 check` 覆盖相关源码与新增测试。
- 预期依据：`docs/memory-service-protocol-design.md` v1 字段级契约、`docs/memory-engine-design.md` 第三方服务化引擎验收项与 `src/aaa/memory/DESIGN.md`。
- 结果：定向回归 **105 项 OK**；ruff 全部通过；完整 `./tests/run.sh` 运行 **1167 项 OK（skipped=1）**。覆盖服务记录 `engine-client.toml` 读写/0600/保留 `[engine]`/token 脱敏与校验；HTTP 通用客户端握手、Bearer 认证 401、应用错误 403、身份 account 覆盖、`recall`/`observe` 幂等/`read`/`tools`/`call_tool`/`prompt_block`/`config_specs`/`apply_config`/`health`/`status`；Unix socket 本地 IPC 协议；非回环 `http://` 拒绝与 `insecure_http` 测试模式；`aaa.memory_services` 发现不执行代码、sidecar 校验、服务记录与插件组合、与 in-process 同名冲突拒绝；`/memory service add/list/edit/remove/test` token 脱敏、编辑保留 token、测试不写记录与校验拒绝。
- 证据位置：`tests/test_memory_services_external.py`、`src/aaa/memory/{service_config,service_external,service_plugins,registry,local_ipc}.py`、`src/aaa/cli/commands/memory.py`、`src/aaa/cli/completer.py`。
- 未覆盖风险：Windows named pipe 实机、真实第三方 HTTPS 服务与自定义 CA、entry point 插件安装态未在本机实测；真实渠道下的用户认知治理与第三方服务交互未整体联调。

### 共享 miniviking 旧模型配置迁移收尾（2026-12-17）

- 日期与环境：2026-12-17，macOS arm64，项目 `.venv`（Python 3.13），临时 Agent 目录与隔离 engine root，不联网。
- 命令或人工步骤：`PYTHONPATH=src:tests .venv/bin/python -m unittest test_memory_migration test_miniviking test_cli_memory test_memory_services_external`；`uvx ruff==0.17.6 check src/aaa/memory/migration.py src/aaa/config/settings.py tests/test_memory_migration.py`。
- 预期依据：`docs/memory-engine-design.md` 旧数据迁移与模型配置条款。
- 结果：定向 81 项 OK，ruff 通过，完整 `./tests/run.sh` 运行 **1178 项 OK（skipped=1）**。新增覆盖默认 `inherit=true` 物化 `memory` 角色、Agent 直绑 `memory` 角色优先、`embedding.provider="host"` 物化 `memory_embed` 角色、host 嵌入缺失/非 OpenAI 兼容协议时停止迁移并保留旧目录、显式 `inherit=false` 配置原样保留、多 Agent 配置差异在复制前停止，以及交互式逐项选择统一值、取消保持旧数据、敏感值脱敏和统一配置落盘。
- 证据位置：`tests/test_memory_migration.py`、`src/aaa/memory/migration.py`、`src/aaa/config/settings.py`。
- 未覆盖风险：真实非 OpenAI 兼容渠道的迁移提示仅通过假 secret 验证；交互式统一选择通过 mock picker 验证，真实终端交互未实测。

### Windows named pipe 测试与 CI（2026-12-17）

- 日期与环境：2026-12-17，macOS arm64，项目 `.venv`（Python 3.13）；Windows 专用测试在本机跳过，由 `.github/workflows/ci.yml` 的 `windows-latest` 任务执行。
- 命令或人工步骤：`PYTHONPATH=src:tests .venv/bin/python -W error::ResourceWarning -m unittest test_memory_service test_memory_services_external`；`uvx ruff==0.17.6 check src/aaa/memory/local_ipc.py tests/test_memory_service.py tests/test_memory_services_external.py`；`python -c 'yaml.safe_load(open(".github/workflows/ci.yml"))'`。
- 预期依据：`docs/memory-engine-design.md` 与 `docs/memory-service-protocol-design.md` 的本机 IPC / Windows named pipe 契约。
- 结果：本机定向 28 项 OK（skipped=1，Windows 专用管道测试按条件跳过）；ruff 通过；CI YAML 解析通过。新增 Windows 命名管道回归步骤（`test_memory_service`、`test_memory_services_external`、`test_cli_uninstall`）并纳入 Windows 汇总退出码检查；修复 `ServiceCase.tearDown` 在 Windows 下因 `endpoint_path` 不存在而不停止服务的问题；新增跨平台空闲退出与锁释放测试、Windows 命名管道第三方服务握手/召回测试。
- 证据位置：`.github/workflows/ci.yml`、`tests/test_memory_service.py`、`tests/test_memory_services_external.py`、`src/aaa/memory/local_ipc.py`。
- 未覆盖风险：Windows 命名管道测试尚未在本机 macOS 执行，实际结果待 `windows-latest` CI 或 Windows 实机跑出；Windows 上 `msvcrt` 锁与 named pipe 的服务停止/重连行为仍以 CI 结果为准。

### 真实渠道记忆治理端到端（2026-12-17）

- 日期与环境：2026-12-17，macOS arm64，项目 `.venv`（Python 3.13）；`P3.1` 在隔离临时 HOME 中复制本机 Main Agent 配置与密钥，使用真实模型渠道，不写真实会话库；第三方服务为本地回环 mock HTTP/JSON-RPC 服务。
- 命令或人工步骤：`PYTHONPATH=src:tests .venv/bin/python tests/e2e.py --pty --only P3.1 --keep-temp`；真实对话要求模型调用 `viking_remember` 写入记忆，随后执行 `/memory cognition promote`、`list`、`export`、`/memory access contribute off/on` 与 `/memory block add/list/remove`。
- 预期依据：`docs/memory-engine-design.md` 与 `docs/memory-service-protocol-design.md` 的用户认知治理、第三方服务配置与真实渠道联调要求。
- 结果：PASS（1/1）。`/memory service add/list/test` 握手成功且列表不显示 token；`/memory engine external:miniviking` 重启后生效；真实渠道调用 `viking_remember` 落盘并成功提升为用户认知；认知列表、贡献权限开关、禁记词表与导出全通。测试额外修复 e2e 临时根目录过长导致 macOS Unix socket 超限的问题（e2e 临时目录改用短路径 `/tmp`）。
- 证据位置：`tests/e2e.py`、`tests/pty_cases.py`、`tests/README.md`；运行临时目录因 `--keep-temp` 保留在 `/tmp/aaa-e2e-run-8tc0lk2m`。
- 未覆盖风险：真实渠道只验证了单 Agent、单次写入与用户认知治理；第三方服务仍是本地 mock，未连接真实第三方供应商；真实渠道下的第三方服务回忆召回未单独断言。

### 第三方服务端到端本地验收（2026-12-17）

- 日期与环境：2026-12-17，macOS arm64，项目 `.venv`（Python 3.13），本机回环 mock HTTP/HTTPS 服务、临时证书与临时 entry point 发行元数据，无外网请求。
- 命令或人工步骤：`PYTHONPATH=src:tests .venv/bin/python -W error::ResourceWarning -m unittest test_memory_services_external test_cli_uninstall`；`uvx ruff==0.17.6 check tests/test_memory_services_external.py tests/test_cli_uninstall.py`。
- 预期依据：`docs/memory-service-protocol-design.md` v1 的 HTTP(S)/认证/TLS、工具确认、entry point 插件与卸载边界验收项。
- 结果：38 项 OK（skipped=1，Windows 专用命名管道测试在本机跳过）；ruff 通过。新增覆盖本地 HTTPS 证书校验成功、自签证书校验失败降级、远程工具 `requires_confirmation` 进入 `MemoryHost` 确认集合、临时 dist-info entry point 发现不执行代码与选中加载、卸载删除 `engine-client.toml` 服务记录和 `~/.aaa/memory_services` 插件但不触碰外部服务数据目录。
- 证据位置：`tests/test_memory_services_external.py`、`tests/test_cli_uninstall.py`。
- 未覆盖风险：未连接真实第三方 HTTP(S) 服务或真实渠道；HTTPS 测试依赖本机可用的 `cryptography` 生成临时证书，缺失时该用例跳过。

### Agent 实例与角色体系（2026-12-16）

- 日期与环境：2026-12-16，macOS arm64，项目 `.venv`（Python 3.13）；离线假模型与临时目录隔离 HOME/实例根。
- 命令或人工步骤：`uvx --offline ruff check` 涉及源码与 `tests/test_instances_roles.py`；`./tests/run.sh`；`PYTHONPATH=src:tests .venv/bin/python -B -m unittest test_instances_roles test_goal_mode test_model_governance test_delegation test_cli_menu test_collaboration_modes`；临时 `AAA_BASE_HOME` 验证 `--agent <临时实例> --version` 与不存在实例返回 2。
- 预期依据：`docs/plans/agent-instance-spec.md` 与 `docs/plans/work-mode-spec.md` 对齐后的边界。
- 结果：ruff 全过；全量离线回归 **982 项 OK（skipped=1）**；定向覆盖实例隔离/编号/进程锁、共享角色库、模型类型更名与旧配置迁移、角色绑定解析与工具收窄、面板列表与新建流程、目标恢复角色兼容性；临时实例 `--version` 返回 0，不存在实例返回 2；角色子代理委派离线试跑通过（返回 `qa ok`）。复核修复：旧 Agent 导入改一次性路径账本；旧资产 `sandbox_mode` 作为主身份权限上限；真实 PTY 走查 `/agents`、`/roles`、快捷键与删除确认通过。
- 证据位置：`tests/test_instances_roles.py`、`src/aaa/config/instances.py`、`src/aaa/roles.py`、`src/aaa/runtime/roles.py`、`src/aaa/boundary/policy.py`、`src/aaa/cli/commands/{agents,roles}.py`、`src/aaa/cli/picker.py`。
- 未覆盖风险：真实渠道下的角色委派与技能自动加载未跑；旧版 `[model_roles]` 仅用单元测试验证迁移；`/team`、`/workflow` 按既定计划后续单开。

### Agent 路径架构改造（2026-12-16）

- 日期与环境：2026-12-16，macOS arm64，项目 `.venv`（Python 3.13）；迁移测试使用临时家目录与真实 PTY，未改动本机旧数据。
- 命令或人工步骤：`PYTHONPATH=src:tests .venv/bin/python -B -m unittest test_instances_roles`；`./tests/run.sh`；`uvx --offline ruff check src/aaa tests/test_instances_roles.py tests/test_cli_run_lifecycle.py tests/test_model_governance.py tests/test_project_extensions.py`；临时 `AAA_BASE_HOME` 验证 `--version` 不创建目录、`--agent main --version` 退出 2、旧布局非交互退出 2、真实 PTY 迁移后旧根只剩 `agent/`。
- 预期依据：`docs/plans/agent-instance-spec.md` 当前布局、Main Agent 指针与旧数据迁移约定。
- 结果：全量离线回归 **987 项 OK（skipped=1）**；核心 `test_instances_roles` 18 项 OK；ruff 全过；新布局、Main Agent 切换、旧标识拒绝、旧布局确认迁移/失败回滚与配置路径改写均通过。`aaa update` 与 `install.sh` 安装后 `--post-install` 检查，确认后迁移成功，取消/中断/无终端返回非零且旧数据不动；隔离目录真实 PTY 验证通过。
- 证据位置：`src/aaa/config/paths.py`、`src/aaa/config/instances.py`、`src/aaa/config/migration.py`、`src/aaa/cli/commands/agents.py`、`tests/test_instances_roles.py`、`tests/test_cli_update.py`。
- 未覆盖风险：真实旧用户数据迁移未在本机执行（按确认流程保留给用户首次启动）；真实渠道角色技能加载、`/team`、`/workflow` 按既定计划后续处理。

### DeepSeek 渠道真实调用（2026-12-16）

- 日期与环境：2026-12-16，macOS arm64，项目 `.venv`（Python 3.13）；隔离临时 HOME，只复制本机 `~/.aaa/secret.yaml` 的 `deepseek` 渠道配置，不读取或打印 Key。
- 命令或人工步骤：真实对话 `python -m aaa --mode json "只回复两个字：正常"`；真实工具闭环 `python -m aaa --mode json --permission read-only --approval never "请读取当前目录下的 ping.txt 文件，并只输出文件里的内容，不要添加解释。"`（临时目录 `ping.txt` 内容 `DEEPSEEK_TOOL_OK`）。
- 预期依据：DeepSeek 预置 `api=deepseek`、`base_url=https://api.deepseek.com` 可完成主对话与工具调用闭环。
- 结果：两次退出码 0；对话返回 `正常`（tokens 6759，0.543s）；工具调用触发 `read_file` 并返回 `DEEPSEEK_TOOL_OK`（tokens 13625，0.817s）；输出已脱敏，无 Key 泄漏。
- 证据位置：本轮隔离环境真实调用输出（临时目录已清理，未落盘）。
- 未覆盖风险：未走 `/provide` 交互向导创建渠道，未测试 `deepseek-v4-pro` 模型与本渠道的模型探查/刷新路径。

### 空闲回顾、输入预测与按模型类型分账（2026-12-17）

- 日期与环境：2026-12-17，macOS arm64，项目 `.venv`（Python 3.13），默认离线假模型；PTY 冒烟使用隔离临时 HOME 与假 `bare_response`。
- 命令或人工步骤：`./tests/run.sh`；`uvx --offline ruff check <本次改动源码与测试>`；PTY 冒烟驱动真实 REPL：首轮后等待预测 ghost text，Tab 接受并 Enter 发送、右方向键接受并发送、空闲 2 秒后出现 `※ recap:` 弱化行且无 `?[` 转义残片；`/usage` 面板 Tab/Shift+Tab 切模型类型、`←→` 切周期。独立 `qa` 与 `code-review` 审查后修复其报出的阻断/高优问题并复核。
- 预期依据：本轮设计决定：宿主层裸调用（标题、回顾、预测、goal/blocker judge）以 `sessions.db` 的 `aaa_aux_usage` 为源同步到 `usage.db` 的 `aux_usage_events`，计入会话累计与分叉基线；`/usage` 按全部/对话/记忆/基础功能/目标判定/知识向量/记忆向量分页签；`subagent` 不再是模型类型且委派默认解析 `chat`；空闲回顾仅在健康正常用户轮次后的真正空闲出口调度；输入预测单候选 ghost text、模型预测优先历史建议、Tab/行末右方向键填入不发送；配置键 `recap.*`、`prediction.*`、`aux.context_*` 带默认值与上下界。
- 结果：最终全量离线回归 **1156 项 OK（skipped=1）**；ruff 全部通过；PTY 冒烟通过（预测 ghost text、Tab/右方向键接受、空闲回顾行、`/usage` 模型类型页签切换）。首轮独立 QA 报出 compaction/session_summary 渠道归因、预测覆盖历史建议、`turn_done` 早于 plan/队列/后台/goal 判定、`/agents` 残留 `subagent` 文案及其后代码审查报出的 HUD 刷新副作用、recap ANSI 输出、长 assistant 上下文裁剪、旧账本 `session_totals`、补算取价异常等问题均已修复并补回归测试；复核后无阻断缺陷。
- 证据位置：`tests/test_aux_usage.py`、`tests/test_cli_controller.py`、`tests/test_model_governance.py`、`tests/test_instances_roles.py`、`src/aaa/runtime/auxiliary.py`、`src/aaa/sessions/aux_usage.py`、`src/aaa/usage/{ledger,report}.py`、`src/aaa/cli/{prediction,recap,app,controller,report}.py`、`src/aaa/cli/commands/usage.py`。
- 未覆盖风险：真实网络渠道的预测/回顾请求未实测；`knowledge_embed` 与 `memory_embed` 仍未采集用量（页签显示空状态）；历史标题/判定调用无法补账；后台委派运行中仍允许正常用户轮次结束后的预测（回顾会对后台运行态跳过）；计划审查面板被不启动新轮的斜杠命令关闭时，本轮预测/回顾不补发；Windows 原生终端未实机验证。

### v0.2.1 发布验证（2026-12-17）

- 日期与环境：2026-12-17，macOS arm64，项目 `.venv`（Python 3.13），GitHub Actions、PyPI、testPyPI；隔离 `UV_TOOL_DIR`/`UV_TOOL_BIN_DIR`。
- 命令或人工步骤：创建并推送 `v0.2.1` tag；dispatch `release` workflow；`python scripts/release.py verify v0.2.1`；用本机 token 执行 `uv publish` 上传 testPyPI 与正式 PyPI；隔离环境执行 `uv tool install amaterasu-agno-agent==0.2.1` 并运行 `aaa --version`；比对 GitHub latest `SHA256SUMS` 与本地校验文件。
- 预期依据：`docs/release.md` 发布流程；tag 为版本唯一事实源；三平台冒烟、Release 资产、PyPI/testPyPI 版本与 CLI 版本一致。
- 结果：GitHub Actions 运行 `49872640249` 全部成功（preflight、build、ubuntu/macos/windows smoke、draft-release）；草稿 Release 已正式发布为 `v0.2.1`，包含 wheel、sdist、`SHA256SUMS`、`install.{sh,ps1,cmd}`、`uninstall.{sh,ps1,cmd}`；`scripts/release.py verify v0.2.1` 通过（`draft=False`）；PyPI/testPyPI 均可查到 `0.2.1`；隔离安装输出 `aaa 0.2.1`；latest `SHA256SUMS` 与本地哈希一致。
- 证据位置：https://github.com/LMQH/aaa/releases/tag/v0.2.1；GitHub Actions run `49872640249`；PyPI / testPyPI JSON；本地 `dist/SHA256SUMS`。
- 未覆盖风险：CI OIDC 自动发布未启用，后续版本仍由本机 `uv publish` 执行；Windows CMD 卸载入口与延迟批处理分支未单独实机验证。

### 上下文自动 handoff、压缩可见性与提示文案（2026-12-24）

- 日期与环境：2026-12-24，macOS arm64，项目 `.venv`（Python 3.13）；离线单元、PTY 假模型走查与真实 subprocess 测试（不联网业务 API）。
- 命令或人工步骤：`PYTHONPATH=src:tests .venv/bin/python -m unittest tests.test_compaction tests.test_cli_controller tests.test_cli_disclosure tests.test_cli_settings tests.test_cli_run_lifecycle tests.test_aux_usage`；`uvx --offline ruff==0.17.6 check`；`tests/e2e.py --pty --only P2.14`；另用隔离 PTY 假模型走查 `/compact`（含中文状态结果）、达到阈值后提交新一轮出现「正在压缩上下文…」并继续本轮、`/model` 切模型触发 handoff 并输出中文结果。
- 预期依据：`docs/compaction-design.md` 与 `src/aaa/{context,config,cli}/DESIGN.md` 中自动压缩、handoff、文案映射与不变量。
- 结果：定向回归 117 项全部通过；ruff 全部通过；P2.14 PTY PASS（活动行显示「模型预填充…」且 Esc 行为保持）。完整 `./tests/run.sh` 运行 **1206 项**：1 项环境相关既有失败、2 项跳过；全部新增与相关用例通过。手动 PTY 走查：`/compact` 显示「正在压缩上下文…」并输出中文结论；轮前预检在真实 `input_tokens` 达阈值时先压缩再继续本轮；`/model` 切换后出现 handoff 压缩并给出中文结果；`/config context.auto_compact` 键在设置面板归「模型与上下文」且可切换。
- 证据位置：`tests/test_compaction.py`、`src/aaa/cli/compaction.py`、`src/aaa/cli/{app,controller,run}.py`、`src/aaa/cli/commands/dispatch.py`、`src/aaa/config/settings.py`、`src/aaa/cli/settings_view.py`、`src/aaa/usage/ledger.py`、`docs/compaction-design.md`、`src/aaa/{cli,config,context}/DESIGN.md`、`tests/test_cli_disclosure.py`、`tests/pty_cases.py`。
- 未覆盖风险：Agno 3.1.12 溢出恢复（场景 E）不产生压缩事件，按决定不额外探测，期间仅沿用「等待模型响应…」等待状态；摘要模型使用切换后的新模型，小模型/本地模型摘要失败仍按 `summary_failed` 中文提示且不回滚切换；`tests.test_cli_update.RealUvUpgradeTest.test_upgrades_exact_version_pinned_install` 在完整回归中因 `uv tool install @latest` 解析到已发布 0.2.1 而失败，与本轮改动无关（未修改 update 模块）。

### 思考档位 on（2026-12-24）

- 日期与环境：2026-12-24，macOS arm64，项目 `.venv`（Python 3.13），离线单元与 PTY 假模型走查。
- 命令或人工步骤：`PYTHONPATH=src:tests .venv/bin/python -m unittest tests.test_model_governance tests.test_instances_roles tests.test_workflow`；`uvx --offline ruff==0.17.6 check`；`tests/e2e.py --pty --only P5.1`；`./tests/run.sh`。
- 预期依据：`docs/model-governance-design.md` 与 `src/aaa/model/DESIGN.md`；`on` 表示开启思考、不指定强度，兼容端点透传 `on`，`openai`/`anthropic`/`gemini-3/4` 映射 `medium`（anthropic 预算 4096），`gemini-2.5` 动态预算 `-1`，`deepseek`/`moonshot` 传 `use_thinking=True`，`dashscope` 传 `enable_thinking=True`。
- 结果：定向回归 73 项全部通过；ruff 全过；P5.1 PTY PASS（思考档位列表含 `on` 后按索引选择 high 仍正确保存 `deep:chat-b(high)`）；完整 `./tests/run.sh` 运行 1207 项，1 项既有环境相关失败、2 项跳过（失败仍为 `test_cli_update.RealUvUpgradeTest` 的 `uv @latest` 解析问题，未修改 update 模块）。
- 证据位置：`src/aaa/model/{governance,provider}.py`、`src/aaa/cli/commands/model.py`、`src/aaa/model/DESIGN.md`、`docs/model-governance-design.md`、`tests/test_model_governance.py`、`tests/pty_cases.py`。
- 未覆盖风险：未连接 LM Studio 实机验证 `reasoning_effort="on"` 无警告；`anthropic`/`gemini`/`deepseek` 等 `on` 映射仅按客户端请求载荷验证，未逐渠道真实联网验证。

### 彻底停止：前台工具协作取消与后台任务取消（2026-12-24）

- 日期与环境：2026-12-24，macOS arm64，项目 `.venv`（Python 3.13）、系统 `pwsh` 可用；离线单测与 PTY 假模型走查。
- 命令或人工步骤：`PYTHONPATH=src:tests .venv/bin/python -m unittest tests.test_stop_cancellation tests.test_sandbox tests.test_sandbox_integration tests.test_cli_controller tests.test_cli_interrupt tests.test_delegation tests.test_workflow tests.test_units`；`uvx --offline ruff==0.17.6 check`；`tests/e2e.py --pty --only P2.14`；临时 PTY 走查（`run_shell_command` 内 `sleep 4` / `sleep 30` 按 Esc、假模型 prefill 阻塞按 Esc）；`./tests/run.sh`。
- 预期依据：第 16 项方案 A 与 owner 的“停止必须彻底”要求：前台工具/沙箱子进程经 `run_context.run_id` + `agno.run.cancel.is_cancelled` 协作取消并回收进程组；Controller 停止/插话同时取消当前会话后台委派/Workflow 与全部受管后台进程；不修改 Agno 执行路径。
- 结果：定向回归 138 项全部通过（含新增 `tests.test_stop_cancellation` 6 项：POSIX 沙箱取消、shell/powershell 工具取消、真实 Agno 工具取消集成、Controller 取消后台委派与受管任务）；ruff 全过；P2.14 PTY PASS。临时 PTY 走查：4 秒阻塞 `run_shell_command` 按 Esc 取消耗时由约 3.72s 降至约 1.56s（含终端按键分派），直接工具取消约 0.27s；模型 prefill 阻塞仍约 3.73s（Agno 协作检查限制，未改执行路径）。完整 `./tests/run.sh` 运行 **1213 项**，1 项既有环境相关失败、2 项跳过（失败仍为 `test_cli_update.RealUvUpgradeTest` 的 `uv @latest` 解析问题，未修改 update 模块）。
- 证据位置：`src/aaa/sandbox/_process.py`、`src/aaa/sandbox/{_posix,types,macos,linux,windows}.py`、`src/aaa/tools/builtin/{processes,powershell,_sandbox_exec}.py`、`src/aaa/cli/controller.py`、`tests/test_stop_cancellation.py`、`src/aaa/{sandbox,tools,cli,runtime}/DESIGN.md`、`tests/test_{sandbox,sandbox_integration,delegation,workflow,units}.py` 的沙箱替身签名。
- 未覆盖风险：模型流式等待/重试/fallback 与宿主压缩摘要的取消仍受 Agno 协作式检查点与超时限制；后台委派 watcher 取消后，Agno 子任务按原生取消协作退出；Windows 前台取消路径（`taskkill`/`process.kill`）未在本机实机验证；停止期间更细的阶段/工具提示（分析中的方案 B）未纳入本轮，与 owner 提到的方案 D 后续讨论一并再定。
