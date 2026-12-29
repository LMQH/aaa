---
name: release
description: 发版流程：人建 tag、手动审批构建、三平台冒烟、草稿 Release 与 PyPI OIDC 发布
---
# 发版

1. 先取得 owner 对 `vX.Y.Z` 的明确确认；确认工作树干净、在 `main`、与 `origin/main` 同步。
2. `python scripts/release.py tag vX.Y.Z`
   脚本先 preflight（版本、工作树、分支、同步、tag 未占用、`uv sync --frozen --extra embedding`、`./tests/run.sh`），再创建 annotated tag；有 `origin` 时推送 `main` 与 tag。CI 不创建 tag。
3. 在 GitHub 手动 dispatch `release.yml`，输入 `tag`、`confirm=RELEASE` 与 `publish_target`（默认 `draft-only`，防止误发正式 PyPI）：
   - `draft-only`：preflight 校验 annotated tag 与 `main` 祖先链，`environment: release` 审批后单次构建唯一权威产物，三平台（Ubuntu / macOS / Windows）校验 `SHA256SUMS` 并冒烟安装，生成草稿 Release。
   - `testpypi`：仅完成构建、三平台冒烟与 `environment: testpypi` OIDC 彩排（不创建草稿 Release）。
   - `testpypi-and-pypi`（推荐正式发版路径）：同一 run 内完成构建、三平台冒烟、草稿 Release 与 TestPyPI OIDC 彩排；随后 `publish-pypi` 停在 `environment: pypi` 等待 owner 审批。
   - `pypi`：完成构建、三平台冒烟与草稿 Release 后，经 `environment: pypi` 审批直接通过 OIDC 发布正式 PyPI。
4. 审批 `environment: pypi` 前（若执行了 TestPyPI 彩排），用 `uv tool install --force --index https://pypi.org/simple --default-index https://test.pypi.org/simple/ --index-strategy unsafe-first-match amaterasu-agno-agent==X.Y.Z` 验证 TestPyPI 产物（`--index` 优先官方 PyPI 解析全部传递依赖，防 TestPyPI 依赖混淆，仅未发布目标版本回落 TestPyPI）；通过后批准 `pypi` 环境部署。
5. 正式发布后核对：
   - `python scripts/release.py verify vX.Y.Z`（校验本地产物与 `SHA256SUMS`；有 `gh` 时校验 Release 资产齐全）。
   - `uv tool install --force amaterasu-agno-agent==X.Y.Z && aaa --version` 验证正式 PyPI 安装。
6. owner 手动发布 GitHub 草稿 Release。tag 不可变且 PyPI 不可覆写同版本号；若已发正式 PyPI 出现缺陷，先在 PyPI 执行 yank 再递增 patch 版本修复（不重跑 release 脚本）。

一次性 GitHub Environment 锁死配置、PyPI / TestPyPI Trusted Publishing 绑定（必须先锁死 Environment 再绑定 Trusted Publisher）、回滚预案与细节见 `docs/release.md`。
