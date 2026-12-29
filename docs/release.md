# 构建与发布

状态：**已发版至 `v0.2.2`，发版门与 PyPI Trusted Publishing（OIDC）流水线已接入**（首次启用 OIDC 发布前需由 owner 按顺序完成一次 GitHub Environment 锁死配置与 PyPI / TestPyPI 网页端绑定，见第七节）。tag 由 `scripts/release.py` 创建，CI 不创建 tag；`release.yml` 只允许手动 dispatch + `confirm=RELEASE` + `publish_target` 目标开关，经 `release` / `testpypi` / `pypi` 三层 Environment 分级门控；`build` 产出唯一权威构建物并由下游共享与校验 `SHA256SUMS`。

## 一、定位与边界

构建发布是**仓库工具**，不是运行时模块：

- 代码放 `scripts/`，**不进 wheel**，不 import `src/aaa`，不出现在用户机器上。
- 脚本与用户机交互只通过子进程（`uv`、`git`、`gh`）与 HTTP（PyPI API），不加载被测代码。
- 安装脚本不依赖仓库检出：只依赖 GitHub Release 的固定资产名与 PyPI 包。
- CI 的 YAML 只做编排，判断与生成都在脚本里。

版本唯一事实源是 **git tag**（`vX.Y.Z`，从 `v0.1.0` 起）；文件里不手写版本。`pyproject.toml` 用 `dynamic = ["version"]` 由 tag 派生，本地无 tag 时回落 `0.0.0`。

## 二、产物与渠道

| 渠道 | 内容 | 定位 |
|---|---|---|
| GitHub Release | wheel + sdist + `install.sh` + `uninstall.sh` + `install.ps1` + `uninstall.ps1` + `install.cmd` + `uninstall.cmd` + `SHA256SUMS` | **主渠道**：CI 单次构建唯一权威产物，三平台冒烟后生成草稿 Release，由 owner 手动发布 |
| TestPyPI | 与草稿 Release 字节一致的 wheel + sdist，包名 `amaterasu-agno-agent` | **发前彩排**：经 `release.yml` 的 `publish-testpypi` 作业（`environment: testpypi`，OIDC）上传，不向普通用户主推 |
| PyPI | 与草稿 Release 字节一致的 wheel + sdist，包名 `amaterasu-agno-agent`，命令名 `aaa` | **正式渠道**：包名已拍板不改；经 `release.yml` 的 `publish-pypi` 作业（`environment: pypi` 审批，OIDC + PEP 740 attestations）发布 |
| Homebrew tap | 指向 PyPI 的 formula | 后续可选，首版不做 |

明确不做：原生单文件二进制（每平台 ~150MB + 签名公证）、Docker 镜像、zipapp、预览包通道。

理由：依赖里有 9 个原生扩展，单文件跨平台不成立；「用户不用配环境」由安装脚本自举 uv 满足，不需要嵌入解释器。

## 三、目录与职责

```text
scripts/
  release.py         # 唯一入口：preflight / tag / verify
  install.sh         # POSIX 安装：macOS / Ubuntu / Arch / WSL
  uninstall.sh       # POSIX 卸载：移除 uv 工具安装并清理 ~/.aaa
  install.ps1        # Windows PowerShell 安装：PowerShell 5.1+ / 7
  uninstall.ps1      # Windows PowerShell 卸载：移除 uv 工具安装并清理 ~/.aaa
  install.cmd        # Windows CMD 入口：调用或下载 install.ps1
  uninstall.cmd      # Windows CMD 入口：调用或下载 uninstall.ps1
.aaa/
  skills/release/    # Agent 操作规程（SKILL.md）
.github/workflows/
  ci.yml             # push / PR：离线回归 + 密钥扫描 + lint
  release.yml        # 手动 dispatch：preflight -> release 审批构建 -> 三平台冒烟 -> 草稿 Release / OIDC 发布
docs/release.md      # 本文
```

技能发现：含 `SKILL.md` 的目录即技能，aaa 任意深度发现、见 `SKILL.md` 即止；扫描根依次为随包内置、用户目录（`skills.user_dirs`，默认 `self` 即当前 Agent 的 `skills/`，可显式配置多个目录如 `~/.agents/skills`，同名前者优先）、仓库 `.aaa/skills`（项目，需仓库 `skills` 信任），同名技能先到先得（项目最优先）。`.aaa/skills/release/` 在项目根下平铺，随仓库发现，需仓库信任。

## 四、用户侧体验（不变量）

```bash
# macOS / Linux / WSL
curl -fsSL https://github.com/LMQH/aaa/releases/latest/download/install.sh | sh

# 卸载（移除程序并清理 ~/.aaa；交互确认，非交互环境加 --yes）
aaa uninstall

# 命令不可用或安装损坏时也可运行卸载脚本
curl -fsSL https://github.com/LMQH/aaa/releases/latest/download/uninstall.sh | sh
```

```powershell
# Windows（PowerShell / CMD；可选 -Version vX.Y.Z / -Wheel 路径 / -Mirror cn）
powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://github.com/LMQH/aaa/releases/latest/download/install.ps1 | iex"

# 卸载（移除程序并清理 ~/.aaa；交互确认，非交互环境加 -Yes）
aaa uninstall

# 命令不可用或安装损坏时也可运行卸载脚本
powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://github.com/LMQH/aaa/releases/latest/download/uninstall.ps1 | iex"
```

| 不变量 | 拦截的故障 |
|---|---|
| 安装脚本自举 `uv` 与固定 Python 版本，用户不需要预装任何东西 | 「先装 Python/uv」把非技术用户挡在门外 |
| 首版从 Release 附件 wheel 安装（`uv tool install <wheel 地址>`）；PyPI 批次上线后切换为按包名安装 | 无 PyPI 账号也能形成可安装产物 |
| 迁移确认只从交互终端读取，不能用管道输入代替同意；命令装到 `uv tool` 的 bin 目录，PATH 只提示不擅自改系统配置 | 管道误确认、无终端卡死 |
| 指定版本用 `--version vX.Y.Z`（Windows 安装脚本为 `-Version vX.Y.Z`），默认最新稳定版 | 复现旧版本、回滚 |
| 数据与代码分离（`~/.aaa/`）；旧布局迁移必须单独明确同意，仅保留凭据和配置 | 未经确认删除用户数据 |
| 安装脚本在数据检查通过后打印 `aaa --version` 验证结果 | 数据未迁移就报告完成 |
| `aaa update` 按包名走 `uv tool install PACKAGE@latest`（处理精确版本锁定）、Release wheel（安装记录为 `url` 或本地 `path`）重跑 `install.sh` / `install.ps1`。安装后由新版 `aaa --post-install` 检查并确认迁移，成功才报完成；真实 uv 环境升级验收由 `tests/test_cli_update.py` 的 `RealUvUpgradeTest` 覆盖 | 安装成功但程序未升级、走错升级来源或数据布局仍不可用 |
| 重装指定版本的 wheel 只回退程序，不恢复已删除的旧数据 | 误以为重装能恢复数据 |
| `--mirror cn`（阿里主、清华回退）/ `--mirror tuna` / `--index-url URL` 换依赖源（Windows 为 `-Mirror` / `-IndexUrl`）；失败时提示换源并可用 `UV_HTTP_TIMEOUT` 延长 | 依赖源访问慢或不可达 |

## 五、发布流程（人建 tag）

1. `python scripts/release.py preflight vX.Y.Z`（可选，只检查）
   校验：工作区干净、在 `main`、与 `origin/main` 同步、tag 未被占用（本地与远端）、版本号合法、`uv sync --frozen --extra embedding` 与 `./tests/run.sh` 通过。
2. `python scripts/release.py tag vX.Y.Z`
   非交互：先跑同一 preflight，再创建 annotated tag；有 `origin` 时推送 `main` 与 tag。**调用前必须取得 owner 对该版本号的明确确认**（见 `AGENTS.md` 授权与决定权）；CI 不创建 tag；推送后不再重跑本步骤，失败只修 forward。
3. 在 GitHub 手动 dispatch `release.yml`，输入 `tag`、`confirm=RELEASE` 与 `publish_target`（默认 `draft-only`，防止误发正式 PyPI）：
   - `draft-only`：preflight 校验 annotated tag 与 `main` 祖先链 -> `environment: release` 审批后单次 `uv build` 产出唯一权威构建物 -> 三平台冒烟 -> 生成草稿 Release。
   - `testpypi`：preflight -> 构建唯一权威产物 -> 三平台冒烟 -> `environment: testpypi` OIDC 上传 TestPyPI（不建草稿 Release，避免占位影响后续正式跑）。
   - `testpypi-and-pypi`（推荐完整发版路径）：同一 run 内单次构建 -> 三平台冒烟 -> 生成草稿 Release 与 TestPyPI OIDC 彩排 -> `publish-pypi` 暂停在 `environment: pypi` 等待 owner 审批；owner 验完草稿 Release 与 TestPyPI 安装后点击审批，同一份字节一致产物经 OIDC 直发正式 PyPI。
   - `pypi`：跳过 TestPyPI，草稿 Release 完成后在 `environment: pypi` 审批后直接经 OIDC 发布正式 PyPI。
4. 验证发布结果：
   - TestPyPI 彩排验证：`uv tool install --force --index https://pypi.org/simple --default-index https://test.pypi.org/simple/ --index-strategy unsafe-first-match amaterasu-agno-agent==X.Y.Z` 与 `aaa --version`（`--index` 优先级高于 `--default-index`，配合 `unsafe-first-match` 保证所有传递依赖严格优先由官方 PyPI 解析、避免 TestPyPI 依赖混淆，仅在官方 PyPI 尚无该未发布版本时回落 TestPyPI 拉取目标包）。
   - 草稿 Release 资产核对：`python scripts/release.py verify vX.Y.Z`（校验本地产物与 `SHA256SUMS`，有 `gh` 时校验 Release 资产齐全）。
   - 正式 PyPI 验证：`uv tool install --force amaterasu-agno-agent==X.Y.Z` 与 `aaa --version`。
5. 确认草稿 Release 与 PyPI 安装无误后，由 owner 手动点击发布 GitHub 草稿 Release；`install.sh` / `install.ps1` 下载后校验 `SHA256SUMS`，校验失败不安装。

语义化约定（pre-1.0）：`minor` 允许破坏性变更，`patch` 只含修复与新增；`major` 暂不使用。

## CHANGELOG 维护

- 平时在 PR 中提出用户可感知的变更，由 owner 审阅并维护根目录 [CHANGELOG.md](../CHANGELOG.md) 的 `[Unreleased]`。整理已有历史时，可运行 `python scripts/changelog.py draft v0.2.1 v0.2.2`。命令读取两个本地版本 tag 之间的非合并提交，按提交类型分类，无法分类的归入「变更」，待审草稿仅输出到标准输出。发版前整理尚未打 tag 的改动时，可参考 `git log v0.2.2..HEAD`。
- 发版前将审定条目归入 `## [vX.Y.Z] - YYYY-MM-DD` 版本节并合入 `main`。日期使用计划发布的北京时间，既有历史以 GitHub 实际发布时刻换算。每个版本节使用一个或多个分类（新增、变更、弃用、移除、修复、安全、已知限制），分类标题使用三级 Markdown 标题，每个分类至少有一条列表项。
- `python scripts/changelog.py check vX.Y.Z` 校验版本节，`python scripts/changelog.py extract vX.Y.Z` 输出该节的 Markdown 正文。文件不可读或版本节缺失、重复、格式错误、无条目时，命令向标准错误报告并以状态 1 退出。
- 本地 `release.py preflight` 校验版本节后才继续准备 tag。CI 的 `draft-release` 从 tag 对应检出提取正文作为 Release Notes。提取失败时该 job 结束，不创建草稿。早期 tag 未包含此工具和 CHANGELOG，历史说明可从现有 GitHub Releases 和根目录 CHANGELOG 查阅。

## 六、CI 设计（两级）

状态：`ci.yml` / `release.yml` 已落地；所有外部 Action 均 pin 到完整 40 位 commit SHA；发版 tag 由 `scripts/release.py` 创建，CI 不创建 tag；`release.yml` 已消除重复构建并接入 PyPI / TestPyPI Trusted Publishing（OIDC），待 owner 按顺序完成 GitHub Environment 锁死配置与网页端一次性绑定后即可全程免长效 Token 发布。

**`ci.yml`（push / PR）**

- `ubuntu-latest`；`uv sync --frozen`；`./tests/run.sh`；构建在 release workflow。
- 不跑真实渠道 e2e：需要密钥、会花钱、依赖外网。
- `concurrency` 按 ref 取消旧跑。

**`release.yml`（仅 `workflow_dispatch(tag, confirm, publish_target)`）**

| job | 依赖 | Environment / 权限 | 内容 |
|---|---|---|---|
| `preflight` | — | `contents: read` | 校验 `confirm=RELEASE`、`vX.Y.Z` 版本格式、`refs/tags/` 命名空间、annotated tag 与 `main` 祖先链；`uv sync --frozen --extra embedding` 与 `./tests/run.sh` |
| `build` | `preflight` | `environment: release`（owner 审批）；`contents: read` | 唯一 `uv build`；校验 wheel 版本等于 tag；生成 `dist/SHA256SUMS`；ubuntu 冒烟；上传 `release-dist` 权威构建物（`*.whl`、`*.tar.gz`、`SHA256SUMS`） |
| `smoke` | `build` | `contents: read` | matrix：`ubuntu-latest` / `macos-latest` / `windows-latest`；下载 `release-dist` 并逐项校验 `SHA256SUMS`；POSIX 用 `install.sh --wheel`、Windows 用 `install.cmd -Wheel` 安装并断言 `aaa --version` |
| `draft-release` | `smoke`（`publish_target != testpypi`） | `contents: write` | 下载 `release-dist` 并校验 `SHA256SUMS`；建草稿 Release 上传资产；不自动发布 |
| `publish-testpypi` | `smoke`（`publish_target` 为 `testpypi` 或 `testpypi-and-pypi`） | `environment: testpypi`；仅 `id-token: write`（不 checkout 仓库） | 下载 `release-dist`、校验 `SHA256SUMS`、仅暂存 `*.whl`/`*.tar.gz` 至 `publish-dist/`；经 `pypa/gh-action-pypi-publish` OIDC 上传 `https://test.pypi.org/legacy/`（`attestations: true`，`skip-existing: true` 以支持同版本彩排重跑） |
| `publish-pypi` | `smoke` + `draft-release` +（若 `testpypi-and-pypi` 则含 `publish-testpypi`） | `environment: pypi`（强制 owner 审批）；仅 `id-token: write`（不 checkout 仓库） | 下载 `release-dist`、校验 `SHA256SUMS`、仅暂存 `*.whl`/`*.tar.gz` 至 `publish-dist/`；经 `pypa/gh-action-pypi-publish` OIDC 上传正式 PyPI（`verify-metadata: true`、`print-hash: true`、`attestations: true`、`skip-existing: false` 严禁静默跳过已存在版本） |

Environment 分层取舍：
- 保留已有 `release` 环境作为构建门控，避免未授权触发构建与三平台冒烟。
- 新增专用 `testpypi` 与 `pypi` 环境而非让 `publish-pypi` 复用 `release`：一方面缩小 OIDC 凭据签发范围（非发布作业绝不进入 PyPI 信任环境），另一方面在 `testpypi-and-pypi` 单次构建流水线中，于三平台冒烟、草稿 Release 与 TestPyPI 彩排之后提供第二道独立人工审批门，确保 GitHub Release、TestPyPI、PyPI 三端字节完全一致且正式 PyPI 不可误发。

通用约束：workflow 顶层 `permissions: {}`，各 job 按最小权限声明；所有 Action pin 到完整 40 位 commit SHA；并发按 tag 去重且不取消；所有 checkout 显式设置 `persist-credentials: false`；OIDC 发布作业不执行 `actions/checkout` 且不运行仓库代码。

## 七、凭据与 Trusted Publishing 一次性绑定

| 用途 | 方案 | 是否入库 |
|---|---|---|
| GitHub Release | 内置 `GITHUB_TOKEN`，仅 `draft-release` job 有 `contents: write` | 否 |
| TestPyPI 发布 | Trusted Publishing（OIDC），`environment: testpypi`，仅 `id-token: write`，无长效 Token | 否 |
| PyPI 发布 | Trusted Publishing（OIDC），`environment: pypi` 审批，仅 `id-token: write`，无长效 Token | 否 |
| Homebrew tap（后续） | fine-grained PAT，存 Actions secret | 否 |
| 真实渠道 e2e | repository secret，仅手动 job 可读，fork PR 不可见 | 否 |
| 用户 API Key | 用户侧 `~/.aaa/secret.yaml`（0600），安装过程不接触 | 否 |

公开仓库已开启 secret scanning 与 push protection；CI 不使用 `pull_request_target` 检出并执行 PR 代码。

### Owner 一次性网页端绑定清单

以下配置均由 owner 在网页端一次性完成（不得由脚本或 Agent 代登）。**操作顺序要求：必须先完成步骤 1 锁死 GitHub Environment，再执行步骤 2 到 PyPI / TestPyPI 网页端添加 Trusted Publisher**，防止在保护规则未预先锁死前触发工作流导致 GitHub 自动创建无审批门控的裸 Environment：

1. **GitHub Repository Settings -> Environments（必须最先执行并锁死）**
   - 入口：`https://github.com/LMQH/aaa/settings/environments`
   - `release`（已存在，保持现状核对）：Required reviewers 为 `LMQH`，关闭管理员绕过（`can_admins_bypass: false`），Deployment branches and tags 仅允许分支 `main` 与标签 `v*`。
   - `pypi`（新建，强保护）：
     - Environment name：`pypi`
     - Required reviewers：添加 `LMQH`
     - 取消勾选 Allow administrators to bypass configured protection rules（`can_admins_bypass: false`）
     - Deployment branches and tags：Selected branches and tags -> 仅添加分支 `main` 与标签 `v*`（严禁允许任意特性分支触发正式 PyPI OIDC）
   - `testpypi`（新建）：
     - Environment name：`testpypi`
     - Deployment branches and tags：Selected branches and tags -> 仅添加分支 `main` 与标签 `v*`
     - Required reviewers：可选添加 `LMQH`（若不填，因上游 `build` 已过 `release` 审批，仍受 owner 门控；建议按需权衡彩排便捷度）
2. **PyPI / TestPyPI Trusted Publisher 绑定（须在步骤 1 锁死 Environment 之后执行）**
   - **PyPI 正式站**：
     - 入口：`https://pypi.org/manage/project/amaterasu-agno-agent/settings/publishing/` -> Add a new publisher（GitHub）
     - PyPI Project Name：`amaterasu-agno-agent`
     - Owner：`LMQH`
     - Repository name：`aaa`
     - Workflow name：`release.yml`
     - Environment name：`pypi`
   - **TestPyPI 测试站**：
     - 入口：`https://test.pypi.org/manage/project/amaterasu-agno-agent/settings/publishing/` -> Add a new publisher（GitHub）
     - PyPI Project Name：`amaterasu-agno-agent`
     - Owner：`LMQH`
     - Repository name：`aaa`
     - Workflow name：`release.yml`
     - Environment name：`testpypi`
3. **清理遗留长效密钥**
   - 检查 Repository Secrets 与各 Environment Secrets，确认不存在 `PYPI_API_TOKEN` / `TEST_PYPI_API_TOKEN` 等长效发布凭据；同时在 PyPI / TestPyPI 账号设置中撤销不再需要的本机上传 API Token（建议完成首次 OIDC 正式发布验收后再撤销，保留应急回退窗口）。

### 回滚与止损预案

1. **草稿 Release 尚未发布前（且 PyPI 未推送）**：
   - 在 GitHub Releases 页面直接删除对应草稿 Release；若问题出在代码且 tag 已推送，遵循 tag 不可变原则，不移动/删除既有 tag，直接在 `main` 修复后递增 patch 版本（如 `vX.Y.(Z+1)`）重新发版。
2. **已推送 TestPyPI 但发现异常**：
   - TestPyPI 仅供彩排，拒绝 `publish-pypi` 的 `environment: pypi` 审批即可阻断正式发布；TestPyPI 同版本号不可覆写，修复后直接发下一版本号。
3. **已推送正式 PyPI 后发现严重缺陷**：
   - PyPI 禁止同版本号覆写或删后重传，严禁尝试覆盖旧版本。
   - 第一步（止损）：在 PyPI 项目版本管理页面对该缺陷版本执行 **Yank**（并填写原因），使 `uv tool install amaterasu-agno-agent` / `pip install` 默认不再解析该版本，同时不破坏已锁死该版本的历史环境；若 GitHub Release 已公开，在 Release 页面补充缺陷说明或撤回最新标记（标记为 pre-release / 更新说明提示升级）。
   - 第二步（修复）：在 `main` 提交修复并完成回归，经 owner 确认后递增 patch 版本号（如 `vX.Y.(Z+1)`）走标准 OIDC 流程发布修复版。
   - 第三步（若怀疑凭据或流水线异常）：在 PyPI / TestPyPI 网页端立即移除对应 Trusted Publisher 绑定，并在 GitHub Environments 中暂停审批、审计 Actions 运行日志与 PEP 740 attestation 签名来源。

## 八、合规

- 许可证：**MITNC-1.0**（MIT + NO CLAUDE，SPDX `LicenseRef-MITNC-1.0`，source-available，非 OSI 开源；排除 Anthropic, PBC 及其关联方）。依赖保留各自许可：agno Apache-2.0，tiktoken / questionary / PyYAML MIT，prompt_toolkit BSD-3。
- 发布包声明 `requires-python = ">=3.11,<3.14"`；安装脚本安装固定 3.13 版本，避免落到未验证解释器。
- 安装脚本不自行修改用户数据；交给新版确认，取消或失败不报升级完成。已安装的程序不自动回退。

## 九、落地步骤

| 步 | 内容 | 验收 |
|---|---|---|
| 1 | `pyproject` 元数据、动态版本（hatch-vcs）、`[project.scripts]`、LICENSE | 干净环境安装后 `aaa --version/--help` 可用 |
| 2 | `uv build` + 隔离 HOME 安装冒烟 | wheel 含 `aaa`/`miniviking` 双包与入口点；`aaa --version` 等于 tag |
| 3 | `scripts/install.sh`（POSIX） | 临时 `HOME` 下从 Release wheel 装出可运行命令；重复执行幂等 |
| 4 | GitHub Release 草稿 + `SHA256SUMS` | 资产齐全且校验一致 |
| 5 | `ci.yml` + `release.yml` | `ci.yml` 已通过 push 验证（test / secret-scan / lint）；`release.yml` 已随 `v0.2.1`–`v0.2.2` 验证并通过重构实现单一权威构建物共享；dependabot 仅保留 `github-actions` 常规更新，Python 依赖仅由 GitHub 原生 Dependabot security updates 响应安全漏洞 |
| 6 | TestPyPI 彩排 + PyPI OIDC 发布 | `v0.2.1`–`v0.2.2` 已验证包名与分发通道；`release.yml` 已接入 `publish-testpypi`（`environment: testpypi`）与 `publish-pypi`（`environment: pypi`）OIDC Trusted Publishing，待 owner 完成网页端一次性绑定后随下一版本首跑验收 |

## 十、风险与取舍

- **需要网络自举**：安装依赖 `astral.sh` 与 GitHub/PyPI 可达；离线环境不支持（首版不解决）。
- **Windows 卸载脚本已随 `v0.2.1` 发布**：`scripts/uninstall.ps1` / `uninstall.cmd` 已进入 Release 资产；Windows CI 的 `test_cli_uninstall` 运行 PowerShell 脚本分支并通过，原生 CMD 入口与延迟批处理分支未单独实机验证。
- **无版本文件**：非 git 环境（下载 sdist 手工安装）版本由构建时注入，不回落 `0.0.0`。
- **包名已拍板**：发行名已敲定为 `amaterasu-agno-agent`（命令名 `aaa`），随 `v0.1.0` 上线正式 PyPI 锁定；正式与测试发布切换至 GitHub Actions OIDC Trusted Publishing（不保存长效 PyPI Token）。
- **tag 不可变**：版本一旦发布不复用；错误只能由下一版本修正。

## 十一、发布说明：已知限制（随 Release notes 发布）

- **OS 沙箱边界**：OS 级子进程写隔离仅覆盖 macOS（Seatbelt）与 Linux（`bubblewrap`），专注文件写隔离，不拦截读与网络；Windows OS 沙箱为后置专项（当前显式降级为逐条审批或非交互硬拒）。
- **平台范围**：核心支持 POSIX（macOS / Linux / WSL）；Windows 提供 PowerShell / CMD 安装与卸载脚本（已随 `v0.2.1` 发布，Windows CI 安装冒烟与 `test_cli_uninstall` 通过），真实终端按键、呈现走查与 OS 沙箱未覆盖。
- **外置记忆引擎（`miniviking`）**：记忆功能默认关闭；`miniviking` 保留随包构建不拆包（默认安装不引入可选 `embedding` 重依赖），已随 `v0.2.1` 提供共享服务与 aaa 客户端；独立插件分发与拆包仍待后续评估。
- **委派与后台任务边界**：委派支持单会话内原生后台并发执行，但后台状态仅驻留进程内存、退出即清理，暂不支持跨重启恢复、工作树写隔离或中途干预；子代理固定不转发交互审批，需确认动作一律拒绝并回传原因。
