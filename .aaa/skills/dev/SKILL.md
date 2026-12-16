---
name: dev
description: aaa 仓库开发与贡献流程：准备环境、源码启动自测、跑离线回归与单测、lint、密钥扫描、提交前检查与发布约束。开发者请你准备环境、跑测试、检查改动或协助贡献时使用。
---
# 开发与贡献

与 `CONTRIBUTING.md` 同步；命令在 aaa 仓库根执行。用户只问问题、没有要求改文件或跑命令时，只给建议。

## 环境

- 首次或依赖变化：`uv sync --frozen --extra embedding`（语义检索测试需要 `embedding` 增强组；仅启动核心 CLI 可用 `uv sync --frozen`）。
- 不要用 `pip install` 补包；`uv.lock` 是唯一解析基线，修改锁文件前先征得用户确认。
- 源码入口与已安装的 `aaa` 共用 `~/.aaa/` 下的配置、会话与凭据；需要隔离时把 `HOME`（Windows 同时设 `USERPROFILE`）指向临时目录。
- 真实渠道 e2e 需要用户自己的 `~/.aaa/secret.yaml`，不要提交任何密钥、令牌或个人路径。

## 源码启动自测

- 入口：macOS / Linux / WSL / Git Bash 用 `scripts/aaa-dev.sh`，Windows 原生用 `scripts\aaa-dev.cmd`。直接跑仓库源码、不构建 wheel，工作区是当前目录；缺 `.venv` 时退出码 2 并提示先 sync。
- 任意目录可调用脚本绝对路径。需要随处敲 `aaa-dev` 时，在 `PATH` 放一个 wrapper（每台机器配一次，改代码后无需重配）：
  - POSIX：写入 `~/.local/bin/aaa-dev` 并 `chmod +x`，内容 `exec /仓库路径/scripts/aaa-dev.sh "$@"`；确认 `~/.local/bin` 在 `PATH` 中。
  - Windows：在 `PATH` 目录创建 `aaa-dev.cmd`，内容 `@echo off` 与 `call "C:\仓库路径\scripts\aaa-dev.cmd" %*`。
  - 不要用软链接指向脚本（脚本靠自身路径推算仓库根，软链接会算错 `.venv` 位置）。
- 本地验证循环（每次改代码后）：
  1. 退出并重新启动入口，人工验证改动行为（交互式终端由人操作，不要伪造 TTY 交互结论）；
  2. 跑对应单测定位：`PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src:tests .venv/bin/python -B -m unittest test_<模块>`（Windows 用 `.venv\Scripts\python.exe`，`PYTHONPATH=src;tests`）；
  3. 提交前跑一次离线回归：`./tests/run.sh`（Windows：`scripts\aaa-test.cmd`）。

## 测试

- 离线回归：`./tests/run.sh`（macOS / Linux / WSL / Git Bash）或 `scripts\aaa-test.cmd`（Windows 原生）。固定 TZ/LC、清代理、`-W error::ResourceWarning`。
- 定位单个单测（POSIX）：`PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=src:tests .venv/bin/python -B -m unittest test_<模块>`；Windows 用 `.venv\Scripts\python.exe` 且 `PYTHONPATH=src;tests`。
- 真实渠道 e2e：`./tests/run.sh e2e [参数]`（Windows：`scripts\aaa-test.cmd e2e [参数]`）。需要外网、用户密钥并消耗 token，先取得用户同意且征得费用确认；用例与前置见 `tests/README.md`。
- 按影响面选最小充分验证：只改文档或脚本做静态核对；改行为跑对应单测与离线回归；涉及跨模块、权限、安全或数据迁移时扩大范围。

## 本地检查

- Lint：`uvx ruff==0.17.6 check`
- 密钥扫描：`./scripts/check_secrets.sh`（`--staged` 扫暂存区、`--all-history` 扫历史，CI 同口径）
- 预提交钩子：`git config core.hooksPath .githooks`
- Windows 原生不支持 `.sh` 入口：测试用 `scripts\aaa-test.cmd`，e2e 同样可用；需要 POSIX 脚本（如 `check_secrets.sh`）时用 WSL 或 Git Bash。

## 提交与权限边界

- 除非用户明确要求，不 commit、不 push、不创建或推送 `v*` tag；发版 tag 须 owner 明确确认并由 `python scripts/release.py tag vX.Y.Z` 创建（完整发版流程见项目级 `release` 技能与 `docs/release.md`）。
- 提交前先 `git status`，只 `git add` 明确路径，不用 `git add -A` / `git add .`；不用 `--no-verify`。
- 提交信息用 `type(scope): 摘要`（`feat`/`fix`/`docs`/`test`/`chore`）。
- 不提交密钥、`.env`、`secret.yaml`、`*.db`、`dist/`、`.venv/`；`uv.lock` 变更需用户确认，确需提交时 `AAA_ALLOW_LOCKFILE_CHANGE=1`。
- 涉及系统边界、跨模块协作或 Agno 扩展：先读 `docs/architecture.md` 与相关模块 `src/<module>/DESIGN.md`；领先代码的新能力先在设计文档落一行再实现。
- 行为变化补测试；使用方式变化更新文档；不把内部实现细节写进用户文档。

## 汇报

完成后说清实际执行的命令与结果；未执行的验证说明原因（例如本机不是 Windows，未实跑 `.cmd`）。
