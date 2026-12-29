# 构建与发布

状态：**发版门已就绪，尚未发版**（`v0.1.0` 首发标准见 [`product-design.md`](product-design.md)）。tag 由 `scripts/release.py` 创建，CI 不创建 tag；release workflow 只允许手动 dispatch + `confirm=RELEASE` + `environment: release` 审批；`SHA256SUMS` 已接入安装校验；GitHub 已配置 `main`/`v*` ruleset 与 environment required reviewers。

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
| GitHub Release | wheel + sdist + `install.sh` + `uninstall.sh` + `install.ps1` + `uninstall.ps1` + `install.cmd` + `uninstall.cmd` + `SHA256SUMS` | **首版主渠道**：CI 三平台冒烟并生成草稿 Release，产出唯一构建物 |
| testPyPI | 同草稿 Release 的 wheel + sdist，包名 `amaterasu-agno-agent` | **首版发前彩排**：本机 `uv publish` 验证元数据与上传流程，不向普通用户主推 |
| PyPI | 同草稿 Release 的 wheel + sdist，包名 `amaterasu-agno-agent`，命令名 `aaa` | **首版正式渠道**：包名已拍板不改；`testPyPI` 彩排通过后，由本机用同一份产物直接正式发布 |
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
  release.yml        # 手动 dispatch：preflight → 审批 → 构建/冒烟 → 草稿 Release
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
3. 在 GitHub 手动 dispatch `release.yml`，输入 tag 与 `RELEASE`；preflight 校验 annotated tag 与 `main` 祖先链，`environment: release` 审批后构建、三平台冒烟（Ubuntu / macOS / Windows）、生成草稿 Release。
4. `python scripts/release.py verify vX.Y.Z`
   校验：本地产物与 `SHA256SUMS`；有 `gh` 时校验 Release 资产齐全。
5. 下载草稿 Release 中的 `*.whl` 与 `*.tar.gz`，在本地用 `uv publish` 先上传 `testPyPI` 彩排验流程，通过后再将同一份产物直接上传正式 `PyPI`（并用 `uv tool install amaterasu-agno-agent==X.Y.Z` 验证安装），最后由 owner 手动发布 GitHub 草稿 Release；`install.sh` / `install.ps1` 下载后校验 `SHA256SUMS`，校验失败不安装。

语义化约定（pre-1.0）：`minor` 允许破坏性变更，`patch` 只含修复与新增；`major` 暂不使用。

## CHANGELOG 维护

- 平时在 PR 中提出用户可感知的变更，由 owner 审阅并维护根目录 [CHANGELOG.md](../CHANGELOG.md) 的 `[Unreleased]`。整理已有历史时，可运行 `python scripts/changelog.py draft v0.2.1 v0.2.2`。命令读取两个本地版本 tag 之间的非合并提交，按提交类型分类，无法分类的归入「变更」，待审草稿仅输出到标准输出。发版前整理尚未打 tag 的改动时，可参考 `git log v0.2.2..HEAD`。
- 发版前将审定条目归入 `## [vX.Y.Z] - YYYY-MM-DD` 版本节并合入 `main`。日期使用计划发布的北京时间，既有历史以 GitHub 实际发布时刻换算。每个版本节使用一个或多个分类（新增、变更、弃用、移除、修复、安全、已知限制），分类标题使用三级 Markdown 标题，每个分类至少有一条列表项。
- `python scripts/changelog.py check vX.Y.Z` 校验版本节，`python scripts/changelog.py extract vX.Y.Z` 输出该节的 Markdown 正文。文件不可读或版本节缺失、重复、格式错误、无条目时，命令向标准错误报告并以状态 1 退出。
- 本地 `release.py preflight` 校验版本节后才继续准备 tag。CI 的 `draft-release` 从 tag 对应检出提取正文作为 Release Notes。提取失败时该 job 结束，不创建草稿。早期 tag 未包含此工具和 CHANGELOG，历史说明可从现有 GitHub Releases 和根目录 CHANGELOG 查阅。

## 六、CI 设计（两级）

状态：`ci.yml` / `release.yml` 已落地（2026-11-23）；第三方 action 固定到 commit SHA；发版 tag 由 `scripts/release.py` 创建，CI 不创建 tag；release 只构建并生成草稿，发布由 owner 决定；testPyPI / PyPI 上传由本机 `uv publish` 完成（`v0.2.1` 已验证），CI OIDC 自动发布留待后续批次。

**`ci.yml`（push / PR）**

- `ubuntu-latest`；`uv sync --frozen`；`./tests/run.sh`；构建在 release workflow。
- 不跑真实渠道 e2e：需要密钥、会花钱、依赖外网。
- `concurrency` 按 ref 取消旧跑。

**`release.yml`（仅 `workflow_dispatch(tag, confirm)`）**

| job | 依赖 | 内容 |
|---|---|---|
| `preflight` | — | 校验 annotated tag、`main` 祖先链；`uv sync --frozen --extra embedding` 与 `./tests/run.sh` |
| `build` | preflight | `environment: release` 审批；`uv build`；版本等于 tag；生成 `SHA256SUMS`；ubuntu 安装冒烟 |
| `smoke` | build | matrix：`ubuntu-latest` / `macos-latest` / `windows-latest`；POSIX 用 `install.sh --wheel`、Windows 用 `install.cmd -Wheel`（调用 `install.ps1`）校验并安装，断言 `aaa --version` 输出等于 tag 派生版本 |
| `draft-release` | smoke | 建草稿 Release 上传资产；不自动发布 |
`testPyPI` 彩排与正式 `PyPI` 上传均由本机对草稿 Release 产物执行 `uv publish`（`v0.2.1` 已执行并验证安装），暂不固化进 `release.yml`；CI 自动 OIDC 发布（Trusted Publishing）与自动 e2e job 留待后续批次。

通用约束：`permissions: {}` 起步按需授予；第三方 action pin 到 commit SHA；并发按 tag 去重且不取消；所有 checkout `persist-credentials: false`。

## 七、凭据

| 用途 | 方案 | 是否入库 |
|---|---|---|
| GitHub Release | 内置 `GITHUB_TOKEN`，仅 `release` job 有 `contents: write` | 否 |
| testPyPI 发布 | owner 现有账号与 token，存 Actions secret（仅发布 job 可读） | 否 |
| PyPI 发布 | Trusted Publishing（OIDC），不存 token；批次启用 | 否 |
| Homebrew tap（后续） | fine-grained PAT，存 Actions secret | 否 |
| 真实渠道 e2e | repository secret，仅手动 job 可读，fork PR 不可见 | 否 |
| 用户 API Key | 用户侧 `~/.aaa/secret.yaml`（0600），安装过程不接触 | 否 |

公开仓库已开启 secret scanning 与 push protection；CI 不使用 `pull_request_target` 检出并执行 PR 代码。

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
| 5 | `ci.yml` + `release.yml` | `ci.yml` 已通过 push 验证（test / secret-scan / lint）；`release.yml` 已随 `v0.2.1` 通过 preflight、三平台冒烟、草稿 Release 与汇总；dependabot 仅保留 `github-actions` 常规更新，Python 依赖仅由 GitHub 原生 Dependabot security updates 响应安全漏洞 |
| 6 | testPyPI 彩排 + PyPI 发布 | `v0.2.1` 已下载草稿 Release 产物，经 `uv publish` 上传 testPyPI 与正式 PyPI，并用 `uv tool install amaterasu-agno-agent==0.2.1` 验证安装；CI OIDC 自动发布留待后续批次 |

## 十、风险与取舍

- **需要网络自举**：安装依赖 `astral.sh` 与 GitHub/PyPI 可达；离线环境不支持（首版不解决）。
- **Windows 卸载脚本已随 `v0.2.1` 发布**：`scripts/uninstall.ps1` / `uninstall.cmd` 已进入 Release 资产；Windows CI 的 `test_cli_uninstall` 运行 PowerShell 脚本分支并通过，原生 CMD 入口与延迟批处理分支未单独实机验证。
- **无版本文件**：非 git 环境（下载 sdist 手工安装）版本由构建时注入，不回落 `0.0.0`。
- **包名已拍板**：发行名已敲定为 `amaterasu-agno-agent`（命令名 `aaa`），随 `v0.1.0` 上线正式 PyPI 锁定；PyPI 账号与 2FA/Token 已就绪，后续发布按本机 `uv publish` 流程执行。
- **tag 不可变**：版本一旦发布不复用；错误只能由下一版本修正。

## 十一、发布说明：已知限制（随 Release notes 发布）

- **OS 沙箱边界**：OS 级子进程写隔离仅覆盖 macOS（Seatbelt）与 Linux（`bubblewrap`），专注文件写隔离，不拦截读与网络；Windows OS 沙箱为后置专项（当前显式降级为逐条审批或非交互硬拒）。
- **平台范围**：核心支持 POSIX（macOS / Linux / WSL）；Windows 提供 PowerShell / CMD 安装与卸载脚本（已随 `v0.2.1` 发布，Windows CI 安装冒烟与 `test_cli_uninstall` 通过），真实终端按键、呈现走查与 OS 沙箱未覆盖。
- **外置记忆引擎（`miniviking`）**：记忆功能默认关闭；`miniviking` 保留随包构建不拆包（默认安装不引入可选 `embedding` 重依赖），已随 `v0.2.1` 提供共享服务与 aaa 客户端；独立插件分发与拆包仍待后续评估。
- **委派与后台任务边界**：委派支持单会话内原生后台并发执行，但后台状态仅驻留进程内存、退出即清理，暂不支持跨重启恢复、工作树写隔离或中途干预；子代理固定不转发交互审批，需确认动作一律拒绝并回传原因。
