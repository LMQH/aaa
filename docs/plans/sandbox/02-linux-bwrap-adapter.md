# 02: Linux `bubblewrap` 沙箱适配器

**What to build:** 在 Linux 平台上通过 `bubblewrap`（`bwrap`）提供与 macOS Seatbelt 同等语义的 OS 级子进程写隔离能力：全局只读根叠加可写目录绑定与工作区顶层只读挖洞、不阻断读与联网、探针真实验证可用性（防范缺依赖或容器禁用 user namespace 的假阳性），并完整兼容超时与后台进程组整树回收。

**Blocked by:** 01 (策略值对象与沙箱核心底座)

**Status:** ready-for-agent

- [ ] Linux 适配器实现同一 `Sandbox` Protocol（`probe`、`wrap_argv`、`run`），通过只读根挂载、可写根绑定与顶层受保护目录只读挖洞落实 `SandboxPolicy`，且不启用网络命名空间隔离以保持联网零摩擦。
- [ ] `probe()` 在检出 `bwrap` 可执行文件后执行最小实测探针，确认当前内核与 user namespace 允许启动受限子进程；未安装 `bwrap` 或环境禁止 user namespace 时返回 `available=False` 并附带清晰原因与修复指引，不做放弃顶层只读保护的降级替代。
- [ ] 在可用 `bwrap` 的 Linux 环境下穿过 `Sandbox` Protocol 通过真实内核写边界回归：`read-only` 全局禁写但允许读与 `/dev/null`；`workspace-write` 允许写工作区与临时目录、拒绝写区外与符号链接穿越、拒绝改写或新建工作区顶层 `.git` / `.agents` / `.aws` / `.aaa`；在无 `bwrap` 环境通过离线单测验证参数构造与 fail-closed `unavailable` 返回。
- [ ] 稳定区分内核写拒绝（`denied`）与普通命令非零退出（`ok` 带非零退出码），且前台超时与后台终止能回收整棵进程树、不残留孤儿进程或临时挂载锚点。
