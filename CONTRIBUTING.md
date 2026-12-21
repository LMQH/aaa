# 贡献指南

aaa 采用 MITNC-1.0 许可证（source-available，非 OSI 开源）。提交 Issue 或 PR 前先读本页；本页是开发者的唯一入口。测试细节见 [tests/README.md](tests/README.md)，系统结构与设计边界见 [docs/architecture.md](docs/architecture.md)。

## 开发环境

需要 Python 3.11–3.13 与 [uv](https://docs.astral.sh/uv/)。

```bash
git clone https://github.com/LMQH/aaa.git
cd aaa
uv sync --frozen --extra embedding
```

- `--extra embedding` 是语义检索测试所需的增强组，CI 与本地完整离线回归用这一口径；只启动核心 CLI 可用 `uv sync --frozen`。
- 直接依赖由 `pyproject.toml` 声明，完整解析以 `uv.lock` 为准；不要用 `pip install` 补包。改依赖须重跑 `uv lock` 并经确认后再提交 `uv.lock`（预提交钩子会拦截，确需提交时设 `AAA_ALLOW_LOCKFILE_CHANGE=1`）。
- 源码入口与已安装的 `aaa` 共用 `~/.aaa/` 下的配置、会话与凭据；需要隔离测试时把 `HOME`（Windows 同时设 `USERPROFILE`）指向临时目录。
- 真实渠道 e2e 需要自己的 `~/.aaa/secret.yaml`，并会消耗 token；不要提交任何密钥、令牌或个人路径。

## 源码启动与自测

开发入口直接以源码运行、不构建 wheel，当前目录就是工作区；修改代码后退出重开即可验证。

| 平台 | 启动 | 离线回归 |
|---|---|---|
| macOS / Linux / WSL / Git Bash | `scripts/aaa-dev.sh` | `./tests/run.sh` |
| Windows 原生（PowerShell / CMD） | `scripts\aaa-dev.cmd` | `scripts\aaa-test.cmd` |

- 脚本按自身位置定位仓库与 `.venv`，可在任意目录调用绝对路径；也可在 `PATH` 放一个 wrapper 让 `aaa-dev` 随处可用：POSIX 为 `exec /仓库路径/scripts/aaa-dev.sh "$@"`，Windows 为 `call "C:\仓库路径\scripts\aaa-dev.cmd" %*`。不要用软链接指向脚本，脚本靠自身路径推算仓库根。
- 缺少 `.venv` 时脚本以退出码 2 提示先执行 `uv sync --frozen --extra embedding`。
- 真实终端交互、视觉与探索性验证由人工完成；自动化回归与用例列表见 [tests/README.md](tests/README.md)。

## 本地检查

提交前在仓库根依次执行：

| 检查 | 命令 | 说明 |
|---|---|---|
| 离线回归 | `./tests/run.sh`（Windows：`scripts\aaa-test.cmd`） | 全量离线单测，固定时区/语言、清代理、`-W error::ResourceWarning` |
| Lint | `uvx ruff==0.17.6 check` | 与 CI `lint` 同版本 |
| 密钥扫描 | `./scripts/check_secrets.sh` | 扫工作树；`--staged` 扫暂存区，`--all-history` 扫全部历史（CI 同口径） |
| 预提交钩子 | `git config core.hooksPath .githooks` | 一次配置；提交时自动检查禁止入库路径、密钥、Python lint 与 `uv.lock` 变更门 |

定位单个单测（POSIX）：

```bash
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src:tests .venv/bin/python -B -m unittest test_xxx
```

Windows 原生把解释器换成 `.venv\Scripts\python.exe`，并设 `PYTHONPATH=src;tests`。Windows 原生无法直接运行 `.sh` 脚本（`tests/run.sh`、`scripts/check_secrets.sh`），改用 `scripts\aaa-test.cmd`，或用 WSL / Git Bash。

## 贡献约定

- 先读 [系统架构](docs/architecture.md) 与相关模块的 `DESIGN.md`（`src/<module>/DESIGN.md`）；涉及系统边界、跨模块协作或 Agno 扩展的改动，先在设计文档里明确边界与不变量。
- 行为变化补测试；使用方式变化更新文档；内部实现细节不写进用户文档。
- 提交信息用 `type(scope): 摘要`（`feat`/`fix`/`docs`/`test`/`chore`）；只 `git add` 明确路径，不提交密钥、`.env`、`secret.yaml`、`*.db`、`dist/`、`.venv/`。
- 不用 `git commit --no-verify` 绕过预提交钩子；CI 的 `test`、`secret-scan`、`lint` 与 `windows` 是最终门（`windows` 覆盖启动、工具、假模型对话、打包与安装脚本冒烟）。
- 发版 tag 只由维护者按 [构建与发布](docs/release.md) 流程确认并创建；贡献者不要创建或推送 `v*` tag。
- 扩展与自定义的编写方式见 [扩展与自定义](docs/extending/README.md)。

## PR 与 Issue

- 先开 Issue 讨论大改动；小修可以直接 PR。
- PR 标题用 `type(scope): 摘要`，type 取 `feat`/`fix`/`docs`/`test`/`chore`；合并时 squash。
- 必须通过 CI；外部贡献者需要维护者 1 次 approval，维护者自己的 PR 在 CI 通过后合并。
- 改动要能解释清楚。AI 可以辅助，但提交者必须理解并能为改动负责；未理解的生成代码可能被关闭。
- 行为变化补测试；使用方式变化更新文档。

## 让 agent 协助开发（Agent DevOps）

仓库自带项目级开发技能 `.aaa/skills/dev/SKILL.md`：在仓库目录启动 `aaa` 并信任项目扩展后，直接说「按开发技能准备环境并跑离线回归」或输入 `$dev`，agent 会按该技能执行依赖同步、源码启动、测试、lint、密钥扫描与提交前检查。约束不变：commit、push、发版 tag 须你明确要求；真实渠道 e2e 需要你同意并提供自己的密钥。

## 安全

见 [SECURITY.md](.github/SECURITY.md)。
