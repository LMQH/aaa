# Harness 控制面与沙箱执行边界源码调研

**结论**：是的，业界成熟的 Agent Harness 几乎全部收敛到了**「控制面留在可信宿主机/后端，命令与动态代码落入隔离执行面」**的架构——本地 CLI 型将命令子进程装进 OS 内核沙箱（Seatbelt / `bubblewrap` + `seccomp` / Windows Restricted Token），云端型把整个工作区装进容器或 MicroVM 而把编排器与密钥留在容器外。就连早期唯一把整进程重入沙箱的主流本地 Harness（Google Gemini CLI），也因凭证穿透与网络隔离两难而反向补建了按命令子进程沙箱。回到核心命题：**禁止模型临场代码进入主进程，同时允许其在与主会话同权的沙箱子进程里写脚本、测通并固化为 Workflow 确定性步骤**，正是这一架构哲学的自然推论——按「执行边界」而非「代码来源」划线，守住最小可信计算基（TCB），同时保住工程复用能力。

**置信度**：
- **高置信度（直接源码/官方文档取证，2026-12-09）**：OpenAI Codex CLI（`openai/codex`）、Anthropic Claude Code 与 `anthropics/sandbox-runtime`、Google Gemini CLI（`google-gemini/gemini-cli`）、OpenHands（`All-Hands-AI/OpenHands`）、SWE-agent / SWE-ReX（`SWE-agent/SWE-agent`、`SWE-agent/SWE-ReX`），以及本仓库 `aaa` 源码与既有取证记录（DeepSeek Harness、Pi、Hermes）。
- **版本说明**：Codex CLI 与 Gemini CLI 处于活跃重构期，文中已标注历史路径与演进后的新模块路径（如 Codex `core/src/sandboxing/` -> `codex-rs/sandboxing/`；Gemini CLI `start_sandbox` -> `packages/core/src/sandbox/`）。

---

## 1. 核心命题拆解：按「执行位置」而非「是否模型编写」划线

要讨论的原文命题是：

> 不把模型临场生成的任意代码放进 `aaa` 主进程内执行（避免绕过 OS 沙箱、读密钥或篡改进程状态）；但只要落在与主会话一致的 OS 沙箱 + 危险命令守卫子进程里，允许模型写脚本、测通、注册为确定性步骤并组装进 Workflow 复用——保住安全底线，不做过度严苛的自我捆绑。

这句话把 Agent 自造能力沿着**进程与内核边界**切为两类，而不是沿着「人写的 vs 模型写的」切一刀：

| 维度 | 放进宿主主进程（红线禁止） | 落在受限子进程（放开沉淀复用） |
| --- | --- | --- |
| 典型形态 | 模型生成 Python 代码经 `exec`/`eval`/`importlib` 载入主进程成为「原生工具」或钩子 | 模型写脚本落盘、在沙箱中测通、注册为 Workflow 的确定性步骤（非 LLM 节点） |
| OS 沙箱覆盖 | 无（主进程本身不在沙箱内，需读写配置/会话 DB/TTY） | 有（与主会话共享同一写边界与策略） |
| 危险命令守卫 | 绕过 | 生效（同一审批偏好与提权门控） |
| 宿主状态与密钥 | 可读主进程内存与凭证对象、可篡改权限模式与策略态 | 进程内存隔离，无法触碰主进程内部状态（前提：子进程环境变量最小化） |
| 工程结果 | 裁判与运动员同进程，整套权限模型失效 | 守住安全底线，同时将探索结果固化为零 token 的确定性复用能力 |

---

## 2. 业界成熟 Harness 源码级取证

按控制面与执行面的隔离形态，主流 Harness 可归为四类。前三类共同印证了同一不变量，第四类揭示了轻量进程内方案对安全边界的明确自知。

### 2.1 形态 A：主进程宿主机 + 命令子进程进 OS 沙箱（本地 CLI 主流收敛态）

#### (1) OpenAI Codex CLI（`github.com/openai/codex`）

- **总体分工**：Rust 主二进制运行在宿主机，持有 API 凭证、驱动会话循环、评估审批策略，并在启用网络代理时托管宿主机侧白名单代理；**命令执行与结构化补丁编辑**均封装为子进程落入 OS 沙箱。
- **执行链路与源码路径**：
  - `codex-rs/core/src/tools/orchestrator.rs`（`ToolOrchestrator`）：按 `AskForApproval` / `ExecApprovalRequirement` 编排首次沙箱执行与拒后提权重试。
  - `codex-rs/core/src/tools/sandboxing.rs`（`SandboxAttempt`）：封装单次执行的 `SandboxType`、`PermissionProfile`、`cwd`、可写根、环境变量与网络策略。
  - `codex-rs/core/src/tools/runtimes/shell.rs`（`ShellRuntime`）与 `codex-rs/core/src/tools/runtimes/apply_patch.rs`（`ApplyPatchRuntime`）：**连结构化改文件工具 `apply_patch` 也走 `SandboxAttempt` 进 OS 沙箱**，通过 `~/.codex/tmp/arg0/...` 的多入口符号链接分派回主二进制。
  - `codex-rs/sandboxing/src/manager.rs`（`SandboxManager::transform`，原位于 `codex-rs/core/src/sandboxing/`）与 `policy_transforms.rs`：将抽象 `SandboxPolicy`（`ReadOnly` / `WorkspaceWrite` / `DangerFullAccess`）翻译为各平台包装命令。
  - `codex-rs/core/src/exec.rs`：拉起受限子进程，并调用 `codex_sandboxing::is_likely_sandbox_denied` 识别沙箱拒绝，触发带用户确认的无沙箱重试（`SandboxType::None`）。
- **三平台 OS 隔离实现**：
  - **macOS**：`codex-rs/sandboxing/src/seatbelt.rs`（`create_seatbelt_command_args`、`spawn_command_under_seatbelt`）+ `seatbelt_base_policy.sbpl` + `seatbelt_network_policy.sbpl`。从 `(deny default)` 起步，限制可写根并保护 `read_only_subpaths`（`.git`、`.codex`，含符号链接解析与祖先路径防改名绕过）；默认阻断出网（注入 `CODEX_SANDBOX_NETWORK_DISABLED=1`），开启 `codex-rs/network-proxy` 时仅允许经回环 `HTTPS_PROXY`/`ALL_PROXY` 出网并按域名白名单放行。
  - **Linux**：`codex-rs/linux-sandbox/src/`（`linux_run_main.rs`、`bwrap.rs`、`seccomp.rs`、`landlock.rs`）。早期以 Landlock + seccomp 为主，现已演进为以 **`bubblewrap` (`bwrap`) + `seccomp`（含 `PR_SET_NO_NEW_PRIVS`）** 为主、Landlock 保留为遗留回退（`use_legacy_landlock`），以统一跨发行版的挂载/用户/网络命名空间隔离。
  - **Windows**：`codex-rs/windows-sandbox-rs/src/`（`token.rs`、`cap.rs`、`acl.rs`、`policy.rs`、`wfp/`、`elevated/`）。**显式放弃传统 `AppContainer`**（对任意开发者 shell、`git`、Python 与构建工具链兼容性差），改用 **Restricted Tokens（`CreateRestrictedToken`）+ 动态 NTFS ACLs + WFP 网络过滤**，区分 `elevated` 与 `unelevated` 两档运行态。
- **环境变量与密钥清洗（关键细节）**：
  - `codex-rs/core/src/exec_env.rs`（`create_env`、`ShellEnvironmentPolicy`、`ShellEnvironmentPolicyInherit`）：支持 `all` / `core` / `none` 三档继承策略；除非用户显式设 `ignore_default_excludes = true`，否则**默认按大小写不敏感模式剥离继承环境中的 `*KEY*`、`*SECRET*`、`*TOKEN*`**（如 `OPENAI_API_KEY`、`AWS_SECRET_ACCESS_KEY` 等），从源头防止宿主密钥泄露给沙箱子进程。

#### (2) Anthropic Claude Code 与 `anthropics/sandbox-runtime`（`srt`）

- **总体分工**：Claude Code 主进程运行在宿主机，管理会话、凭证、应用层权限规则，以及宿主机侧 HTTP/SOCKS5 过滤代理；`Bash`、`PowerShell`、`Monitor` 及其派生的**整个子进程树**经 `SandboxManager.wrapWithSandbox` 装入 OS 沙箱。
- **边界取舍（官方文档明确声明）**：
  - 官方 `code.claude.com/docs/en/sandboxing` 明确指出：内置文件工具（`Read` / `Edit` / `Write`）、MCP 服务器与 Hooks **运行在 OS 沙箱之外的宿主机侧**，由应用层 `settings.json` 的 `permissions.allow`/`permissions.deny` 规则治理；OS 沙箱负责兜住命令子进程及其孙进程。
- **`sandbox-runtime` 源码架构（`github.com/anthropics/sandbox-runtime`）**：
  - `src/sandbox/sandbox-manager.ts`（`SandboxManager`）：校验配置、启动宿主机侧代理、分发 `wrapWithSandbox`。
  - `src/sandbox/macos-sandbox-utils.ts`（`wrapCommandWithSandboxMacOS`）：动态编译 SBPL 策略并经 `sandbox-exec -p` 执行；默认拒出网，仅允许回环访问宿主机代理端口。
  - `src/sandbox/linux-sandbox-utils.ts`（`wrapCommandWithSandboxLinux`）：以 `bwrap` 做挂载隔离并加 `--unshare-net` 彻底剥离外部网卡；用 **Unix Domain Socket + `socat` 中继**把沙箱内代理端口（如 HTTP `3128`、SOCKS `1080`）桥接到宿主机代理；同时加载静态预编译 **`apply-seccomp` BPF 过滤器默认阻断 `AF_UNIX` 套接字创建**，防止子进程连接 `/var/run/docker.sock` 等宿主机守护进程逃逸。
  - `src/sandbox/http-proxy.ts`（`startHttpProxyServer`）与 `src/sandbox/socks-proxy.ts`：宿主机侧按 `allowedDomains` 拦截出网（含 HTTP `CONNECT`）；子进程被注入 `HTTP_PROXY`/`HTTPS_PROXY`/`ALL_PROXY`，不遵从代理的程序因无直连路由而直接失败。
  - `src/sandbox/sandbox-utils.ts`：内置 `DANGEROUS_FILES` 防写保护（`.bashrc`、`.zshrc`、`.profile`、`.gitconfig`、`.git/hooks/` 等），阻断持久化后门植入。
  - `src/sandbox/windows-sandbox-utils.ts`：Windows WFP / `srt-win` 适配。
- **环境变量与凭据策略**：
  - 默认继承父 shell 环境变量，主要依赖「默认空域名白名单（无直连出网）」阻断外泄，并额外提供 opt-in 的 `sandbox.credentials`（`"mode": "deny"`）同时拒读凭据文件并清除指定环境变量。
- **提权逃生舱与实证数据**：
  - `autoAllowBashIfSandboxed: true` 让沙箱内命令静默放行；撞沙箱失败后模型可通过 `dangerouslyDisableSandbox: true` 申请回退至宿主机审批流；严格模式（`allowUnsandboxedCommands: false`）可彻底关闭该逃生舱。
  - Anthropic 工程博客（*Beyond permission prompts: making Claude Code more secure and autonomous*, 2025-10）给出两项关键论据：纯审批模式下开发者对常规提示的橡皮图章通过率高达约 **93–97%**；引入「文件系统 + 网络」双重 OS 沙箱后，内部使用中的权限确认弹窗减少了 **84%**。

---

### 2.2 形态 B：从「整进程入沙箱」倒逼回「按命令子进程沙箱」的对照样本

#### Google Gemini CLI（`github.com/google-gemini/gemini-cli`）

Gemini CLI 是业界极具说服力的演进样本——它**先后实现了两种方案**，用真实工程代价验证了为什么控制面不该塞进执行沙箱。

1. **第一代：整进程自重入沙箱（`packages/cli/src/utils/sandbox.ts`）**
   - `packages/cli/src/gemini.tsx` 在 `main()` 中检查环境变量 `SANDBOX` 作为递归守卫；当启用 `--sandbox` / `GEMINI_SANDBOX` 且尚未在沙箱内时，调用 `start_sandbox()`（`packages/cli/src/utils/sandbox.ts`）用 Seatbelt（`sandbox-exec` + `packages/cli/src/utils/sandbox-macos-*.sb`）或 Docker/Podman **把整个 Gemini CLI 进程重新拉起在沙箱里面**，外层进程只做拉起与回收。
   - 这种设计表面简洁（连内置文件工具一起关进沙箱），但立刻撞上两大结构性矛盾：
     - **凭证必须穿透进沙箱**：因为 LLM 客户端活在沙箱内部，`sandbox.ts` 不得不把 `GEMINI_API_KEY`、`GOOGLE_APPLICATION_CREDENTIALS` 透传进去，并挂载/放行 `~/.gemini`（含 OAuth 状态）。一旦沙箱内命令被 Prompt 注入劫持，它与 LLM 凭证处于同一信任域。
     - **网络隔离陷入两难**：CLI 自己必须连外网调模型 API。因此 Seatbelt 策略不得不拆出 `-open`（允许任意出网，导致命令可外泄数据）、`-closed`（彻底断网，连模型 API 都调不通）、`-proxied`（在宿主机额外起 `GEMINI_SANDBOX_PROXY_COMMAND` 监听 `localhost:8877` 中转）三套变体。而且 `sandbox.ts` 用 `shell: true` 启动代理命令还直接引发了安全漏洞（CVE-2026-12537）。
2. **第二代演进：按命令子进程沙箱（`packages/core/src/sandbox/`）**
   - 后续新增 `MacOsSandboxManager.ts`（Seatbelt）、`LinuxSandboxManager.ts`（`bwrap` + `seccomp` BPF）、`windows/WindowsSandboxManager.ts`（Windows 受限令牌/低完整性包装），由调用方在拉起工具/命令子进程前调用 **`SandboxManager.prepareCommand({ command, args, cwd, env })`**。
   - 在子进程边界统一包裹 OS 沙箱并**清洗敏感环境变量（API Key/Token）**——明确向 Codex CLI / Claude Code 的「宿主机控制面 + 沙箱子进程执行面」架构收敛。

---

### 2.3 形态 C：云端 / 容器型 Harness——边界放大，不变量不变

表面上看，云端编程 Agent 把「整个环境」放进了容器或 MicroVM；但拆开源码后可以看到，**控制面依然牢牢留在容器之外**：

#### (1) OpenHands（`github.com/All-Hands-AI/OpenHands`）

- **V0 经典切分架构**：
  - **控制面（宿主机/后端，沙箱外）**：`openhands/controller/agent_controller.py`（`AgentController` 拥有主循环 `.step()`、状态机、卡死检测、步数上限与审批策略）、`openhands/events/stream.py`（`EventStream` 事件总线）、`openhands/llm/llm.py`（`LLM` 持有全部模型 API Key 并在宿主机发起推理请求）、`openhands/runtime/impl/action_execution/action_execution_client.py`（`ActionExecutionClient`）与 `docker_runtime.py`（`DockerRuntime`）。
  - **执行面（Docker / 远程容器内）**：`openhands/runtime/action_execution_server.py`（`ActionExecutionServer` / `ActionExecutor`），一个轻量 FastAPI 服务，仅通过 `X-Session-API-Key`（`SESSION_API_KEY`）鉴权，接收 `POST /execute_action` 后在容器内经 `AsyncBashSession` / IPython 内核执行命令与文件操作并返回结构化 `Observation`。
  - **信任边界**：容器内**零 LLM 密钥、零控制器状态**，只持有一个单会话 RPC 令牌。
- **V1 模块化演进的反向印证**：当 OpenHands V1 将 `openhands-agent-server` 下沉到容器工作区运行时，因为执行环与凭证距离拉近，系统不得不额外引入 `OH_SECRET_KEY` 静态加密与 `SecretRegistry` 按会话隔离——再一次证明“把控制面放进执行沙箱会显著抬升凭据治理复杂度”。

#### (2) SWE-agent + SWE-ReX（`github.com/SWE-agent/SWE-agent`、`github.com/SWE-agent/SWE-ReX`）

- **控制面（宿主机，沙箱外）**：`sweagent/agent/agents.py`（`DefaultAgent` 拥有主循环、轨迹记录、成本/步数上限）、`sweagent/agent/models.py`（`LiteLLMModel` 持有 API Key 与计费）、`sweagent/environment/swe_env.py`（`SWEEnv`），经 `swerex/deployment/docker.py`（`DockerDeployment` / `ModalDeployment`）与 `swerex/runtime/remote.py`（`RemoteRuntime`）下发动作。
- **执行面（容器/云沙箱内）**：`swerex/server.py`（入口 `swerex-remote`），校验 `X-API-Key`（单用途临时 `AUTH_TOKEN`）后交由容器内 `LocalRuntime` 在持久化 bash 会话中执行 `BashAction`。
- **信任边界**：宿主机完全独立于执行环境，容器内仅存在极薄的命令执行服务端。

---

### 2.4 形态 D：轻量扩展 / JS VM 编排对安全边界的显式声明

结合本仓库既有源码调研（[Agent-Harness与Workflow架构综述.md](Agent-Harness与Workflow架构综述.md) 与 [harness-common-features.md](harness-common-features.md)）：

- **DeepSeek Harness（`packages/workflow/workflow-worker-thread`）**：允许模型现写自包含 JS Workflow 脚本（`agent()/parallel()/pipeline()/phase()/log()`），在 worker 线程 `node:vm` 中运行；但其 README 的 `"Trust and isolation boundary"` 节**明确声明 `node:vm` 不是安全边界**，并留下设计注记：*"A future process or sandbox engine can replace the implementation without changing the tool."*
- **Pi（`badlogic/pi-mono`）**：有意不做内置权限系统；`extensions` 是进程内 TypeScript（`jiti`），面向完全信任本地操作者的个人自定制场景；其 `packages/codemode` 用 QuickJS 沙箱让模型写 JS 批量调工具，目标明确是**上下文经济学**（嵌套调用结果不进 LLM 上下文），而非宿主 OS 安全隔离。
- **Hermes（`NousResearch/hermes-agent`）**：通过 `tools/approval.py` 的正则/模式黑名单与 `agent/tool_guardrails.py`（自述 *"intentionally side-effect free"*）做应用层拦截；定时任务 `cron/` 支持 `no_agent` 纯脚本模式；技能市场 `tools/skills_hub.py` 采用「搜索 -> 隔离 -> 安全扫描 -> 安装」流水线，但命令执行本身未建立 OS 内核级强沙箱。
- **Claude Code `Workflow`（`sdk-tools.d.ts:2871-2902`）**：编排脚本本身仍要经过宿主权限审批，且节点内命令执行受制于主会话的沙箱与权限规则。

---

## 3. 全景对比矩阵

| Harness | 控制面位置 | 执行面隔离机制 | 非 Shell 工具位置 | 网络隔离 | 子进程环境变量清洗 | 提权 / 逃生舱 |
| --- | --- | --- | --- | --- | --- | --- |
| **Codex CLI** | 宿主机（Rust 主进程） | Seatbelt / `bwrap`+`seccomp` / Windows Restricted Token+ACL+WFP | `apply_patch` 也进 OS 沙箱 | 默认禁网；可选宿主机白名单代理 | **默认剥离** `*KEY*`/`*SECRET*`/`*TOKEN*`（`exec_env.rs`） | `is_likely_sandbox_denied` -> 确认后 `SandboxType::None` |
| **Claude Code + `srt`** | 宿主机（主进程 + 代理） | Seatbelt / `bwrap`+`socat`+`seccomp`(禁 `AF_UNIX`) / WFP | 内置文件工具、MCP、Hooks 在宿主机走应用权限规则 | 默认禁直连；全流量经宿主机 HTTP/SOCKS5 代理过滤 | 默认继承；靠无直连网 + opt-in `sandbox.credentials` | `dangerouslyDisableSandbox` 走审批；`allowUnsandboxedCommands: false` 可关闭 |
| **Gemini CLI（一代）** | **沙箱内**（`start_sandbox` 整进程重入） | Seatbelt 或 Docker/Podman 包裹整个 CLI | 同在沙箱内 | `-open` / `-closed` / `-proxied`（两难） | 反向透传 `GEMINI_API_KEY` 与 `~/.gemini` 进沙箱 | 退出沙箱或改配置 |
| **Gemini CLI（二代）** | 宿主机/外层 CLI | `SandboxManager.prepareCommand`（Seatbelt / `bwrap`+`seccomp` / Windows） | 逐步收口到外层控制面 | 随策略配置 | **清洗敏感环境变量** | 按策略与审批流 |
| **OpenHands V0** | 宿主机/后端（`AgentController`+`LLM`） | Docker / 远程容器（`ActionExecutionServer`） | 经 HTTP RPC 在容器内执行 | 容器级网络策略 | **容器内零 LLM 密钥**，仅持 `SESSION_API_KEY` | 无宿主机逃逸 |
| **SWE-agent + SWE-ReX** | 宿主机（`DefaultAgent`+`LiteLLMModel`） | Docker / Modal 容器（`swerex-remote`） | 经 HTTP RPC 在容器内执行 | 容器级网络策略 | **容器内零 LLM 密钥**，仅持 `AUTH_TOKEN` | 无宿主机逃逸 |
| **DeepSeek Harness / Pi** | 宿主机 | DSH `node:vm`（明确非安全边界）；Pi QuickJS（上下文优化） | 进程内执行 | 无内核阻断 | — | DSH 无审批服务默认 fail-closed；Pi 无权限系统 |
| **`aaa`（当前实现）** | 宿主机（Python/Agno 主进程） | macOS Seatbelt / Linux `bwrap`（仅写隔离）；Windows fail-closed 占位 | 内置文件工具在进程内共享 `SandboxPolicy`；MCP/Python 扩展在沙箱外按 `read_only` 审批；禁 Agno `get_skill_script` | **不拦截**（设计取舍，保零摩擦） | **当前未清洗**（`env=None` 全量继承 `os.environ`） | `escalate=true` + 单次覆盖令牌 `approved_overrides` |

---

## 4. 背后的四条工程哲学（第一性原理）

成熟 Harness 在不同语言（Rust / TypeScript / Python）与不同产品形态（本地 CLI / 云端容器）下独立收敛到同一架构，根源在于四条经典安全与系统原则：

1. **控制面与执行面分离（裁判不能和运动员共用进程内存）**
   - 主进程是**控制面**：持有模型凭证、维护会话真相、执行审批与策略裁决；命令子进程是**执行面**：执行不可预测的构建链、外部仓库脚本与模型临场代码。
   - 这与操作系统的「内核态 vs 用户态」、浏览器的「主进程 vs 渲染沙箱进程（Site Isolation）」完全同源。只要两类代码共用同一地址空间，执行面就能篡改策略对象、读取内存密钥，控制面即名存实亡。

2. **最小可信计算基（Small TCB）——默认将模型输出视作不可信负载**
   - 成熟 Harness 的威胁模型不是「模型平时很乖」，而是**「模型随时可能因 Prompt 注入（来自恶意 README、PR 评论、依赖输出、网页正文）或幻觉而生成破坏性代码」**。
   - 因此，只有经过人类审计、代码体量可控的 Harness 宿主核心留在 TCB 内；一切由概率模型动态产生的代码与命令，无论多有用，都必须被永久挡在 TCB 之外。

3. **按结构边界授权，而非按意图猜测授权（Capability-Based Security）**
   - 试图靠正则或另一轮 LLM 审查去判断一段临场脚本「是不是好意」，既不可靠又极易被 `base64 -d | sh`、符号链接、嵌套解释器绕过。
   - 真正的安全来自内核强制的结构性边界：不关心脚本是谁写的、写得多复杂，只要它运行在 OS 沙箱子进程中，内核就从物理上封死了越界写入与宿主内存访问。**恰恰因为底线足够硬，系统才敢把「写脚本 -> 测通 -> 注册为 Workflow 确定性步骤」的工程自由还给模型**——安全底线与自治能力并非零和博弈，而是因果关系。

4. **低摩擦纵深防御（避免把用户逼去关掉安全）**
   - 安全防线若摩擦过高（每条命令都弹窗、或本地开发强制拉起沉重 Docker 镜像丢失本机工具链），用户最终会一键切入全放行模式（`--yolo` / `danger-full-access`），或者形成 93–97% 的橡皮图章式点击，实际安全性反而归零。
   - 本地采用轻量内核沙箱（Seatbelt / `bwrap`，毫秒级启动、直接复用宿主机编译器与缓存）静默兜住大面，再用危险命令守卫拦截语义级破坏（如工作区内 `rm -rf`）、保留显式提权逃生舱，目的正是**让「默认安全」成为零感、可持续的日常状态**。

---

## 5. 对照 `aaa` 源码现状：已守住的防线与可补齐的缺口

核验本仓库源码后，`aaa` 的整体架构骨架已经精准落在上述主流收敛线上，同时有几处与「不读密钥」「确定性步骤复用」直接相关的实现细节值得清晰记录：

### 5.1 已对齐主线的设计与源码锚点

- **严格 fail-closed 的 OS 子进程写沙箱**：
  - macOS Seatbelt：[src/aaa/sandbox/macos.py](../../src/aaa/sandbox/macos.py#L32-L120)（`build_seatbelt_profile` 放行读与网络，全局禁写后仅放行无副作用设备与 `writable_roots`，并在末尾以 `(deny file-write* (literal ...) (subpath ...))` 拦截对 `.git`/`.agents`/`.aws`/`.aaa` 的修改及新建）。
  - Linux `bwrap`：[src/aaa/sandbox/linux.py](../../src/aaa/sandbox/linux.py#L36-L133)（`--die-with-parent --ro-bind / /`，仅 `--bind` 可写根并 `--ro-bind` 已存在受保护目录；启动前实测探测 unprivileged user namespace）。
  - Windows 占位：[src/aaa/sandbox/windows.py](../../src/aaa/sandbox/windows.py#L13-L50)（显式返回 `available=False`，受限模式 fail-closed，由外层降级为逐条审批或非交互硬拒）。
- **禁止模型向主进程注入原生工具**：
  - 架构明文禁令：[docs/architecture.md](../architecture.md#L131-L139) 与 [AGENTS.md](../../AGENTS.md)。
  - 代码硬约束：[src/aaa/plugins.py](../../src/aaa/plugins.py#L865-L982) 中 `create_plugin` 仅允许写 `command`/`mode` 或带 `[mcp]` 表的 `extension.toml`，**无法创建进程内 Python `extension.py`**；且 `create_plugin`/`create_skill` 属 `ALWAYS_ASK_TOOLS`（[src/aaa/boundary/policy.py](../../src/aaa/boundary/policy.py#L62)），强制人工确认。
- **堵住绕过沙箱的技能脚本通道**：
  - [src/aaa/runtime/agent.py](../../src/aaa/runtime/agent.py#L89-L98) 与 [src/aaa/plugins.py](../../src/aaa/plugins.py#L289-L318)（`GatedSkills` / `PackSkills.without_scripts`）在全模式下禁用 Agno 原生 `get_skill_script`，迫使技能脚本统一经沙箱化 `run_shell_command` 执行。
- **进程内文件工具与子代理同源收口**：
  - [src/aaa/tools/builtin/files.py](../../src/aaa/tools/builtin/files.py#L144-L160) 经 `.resolve()` 消费同一份 `SandboxPolicy.can_write()`，且单次越权审批使用上下文变量级单次消耗令牌 `approved_overrides`（[src/aaa/boundary/policy.py](../../src/aaa/boundary/policy.py#L68-L92)）。
  - [src/aaa/runtime/delegation.py](../../src/aaa/runtime/delegation.py#L101-L117) 强制子代理 `narrow_sandbox_policy` 单调收窄且 `approval=APPROVAL_NEVER`。
- **危险命令守卫与 Codex 同源**：
  - [src/aaa/boundary/dangerous_command.py](../../src/aaa/boundary/dangerous_command.py#L1-L233) 借鉴 Codex `command_safety`，用 `tree_sitter_bash` 穿透最多 8 层 `sudo`/`env`/`trap`/`sh -c` 包装器识别强制删除，Windows 侧用 PowerShell AST 解析。

### 5.2 值得关注的真实边界与待补齐缺口（供后续 Workflow 落地时核对）

1. **子进程环境变量未清洗（若落地“模型写脚本注册步骤”，这是最优先项）**
   - 现状：[src/aaa/tools/builtin/_sandbox_exec.py](../../src/aaa/tools/builtin/_sandbox_exec.py#L57) 未传 `env`；[src/aaa/sandbox/_posix.py](../../src/aaa/sandbox/_posix.py#L31)、[src/aaa/tools/builtin/processes.py](../../src/aaa/tools/builtin/processes.py#L274-L330)、[src/aaa/tools/builtin/powershell.py](../../src/aaa/tools/builtin/powershell.py#L102-L122) 均默认传 `env=None`，导致子进程完整继承父进程 `os.environ`。
   - 影响：尽管 `aaa` 自身的渠道密钥存放在 `~/.aaa/secret.yaml`（`0600`，[src/aaa/config/loader.py](../../src/aaa/config/loader.py#L108-L116)）并直传给 Agno 构造器而不写入 `os.environ`，但开发者终端里常见的 `OPENAI_API_KEY`、`ANTHROPIC_API_KEY`、`DEEPSEEK_API_KEY`（[src/aaa/tools/builtin/web_search.py](../../src/aaa/tools/builtin/web_search.py#L27) 即直读环境）、`AWS_SECRET_ACCESS_KEY`、`GITHUB_TOKEN` 会原样透传进沙箱子进程。后续可借鉴 Codex `exec_env.rs` 的默认 `*KEY*`/`*SECRET*`/`*TOKEN*` 清洗机制（保留按需白名单）。
2. **仅做「写隔离」时的机密性边界要诚实认知**
   - `aaa` 首版明确将威胁模型定位于**文件写硬隔离**（防篡改与误删），刻意不拦截读与出网以换取零摩擦研发体验（[docs/sandbox-design.md](../sandbox-design.md#L19-L33)）。
   - 对照 Anthropic 的「双重隔离」论断：只要不拦读与网络，沙箱内脚本仍可读 `~/.aaa/secret.yaml` / `~/.ssh` / `.env` 并联网发送。当前模型守住的是**完整性（Integrity）与主进程状态安全**，尚未覆盖**机密防外泄（Confidentiality / Exfiltration）**；后续若引入面向不可信输入的无人值守 Workflow，需把「网络隔离/代理 + 凭据文件拒读」纳入专项评估。
3. **Linux `bwrap` 对尚不存在的受保护子目录的缺口**
   - [src/aaa/sandbox/linux.py](../../src/aaa/sandbox/linux.py#L58-L62) 仅对已存在路径挂 `--ro-bind`，若工作区尚未存在 `.git`/`.aaa` 等目录，Linux 沙箱内脚本可以新建它们（macOS Seatbelt 已拦住；[src/aaa/sandbox/DESIGN.md](../../src/aaa/sandbox/DESIGN.md#L106-L108) 已如实记录）。
4. **Windows OS 沙箱路线验证**
   - [src/aaa/sandbox/windows.py](../../src/aaa/sandbox/windows.py#L13-L50) 当前占位后置；Codex CLI 源码已验证 Windows 侧应避开 `AppContainer`，采用 Restricted Token + NTFS ACL（+ 按需 WFP）路线，与 `aaa` 的后置专项规划一致。
5. **注册为 Workflow 确定性步骤的两条落地不变量**
   - **注册不等于免检**：脚本测通并注册为确定性步骤后，每次复用仍必须经由同一 `Sandbox` + `dangerous_command` 通道拉起，且权限上限单调受限于触发会话（含无沙箱降级策略）。
   - **进程内扩展仍属人类/仓库信任域**：Python 扩展在主进程内加载（[src/aaa/extensions/loader.py](../../src/aaa/extensions/loader.py#L184-L188)），MCP 子进程未套 OS 沙箱（[src/aaa/plugins.py](../../src/aaa/plugins.py#L706-L709)），二者必须继续受仓库 SHA-256 指纹信任（[src/aaa/trust.py](../../src/aaa/trust.py#L27-L95)）与显式 `read_only` 审批门约束，不可向模型开放自建入口。
6. **顺带核出的文档小漂移**
   - [docs/extending/skills.md](../extending/skills.md#L48-L51) 仍描述 `get_skill_script(..., execute=true)` 可用，而实际代码已在全模式禁用该工具。

---

## 6. 附录：一手源码与官方文档引用清单

### 外部开源仓库与官方文档

1. **OpenAI Codex CLI**
   - 仓库：`https://github.com/openai/codex`
   - 关键源码：`codex-rs/core/src/tools/orchestrator.rs`、`codex-rs/core/src/tools/sandboxing.rs`、`codex-rs/core/src/tools/runtimes/{shell.rs,apply_patch.rs}`、`codex-rs/core/src/exec.rs`、`codex-rs/core/src/exec_env.rs`、`codex-rs/sandboxing/src/{manager.rs,policy_transforms.rs,seatbelt.rs,seatbelt_base_policy.sbpl,seatbelt_network_policy.sbpl,windows.rs}`、`codex-rs/linux-sandbox/src/{linux_run_main.rs,bwrap.rs,seccomp.rs,landlock.rs}`、`codex-rs/windows-sandbox-rs/src/{token.rs,cap.rs,acl.rs,policy.rs,wfp/}`、`codex-rs/network-proxy/`
   - 官方文档：`https://github.com/openai/codex/blob/main/docs/sandbox.md`、`https://github.com/openai/codex/blob/main/docs/config.md`

2. **Anthropic Claude Code & `sandbox-runtime` (`srt`)**
   - 仓库：`https://github.com/anthropics/sandbox-runtime`
   - 关键源码：`src/sandbox/{sandbox-manager.ts,macos-sandbox-utils.ts,linux-sandbox-utils.ts,windows-sandbox-utils.ts,http-proxy.ts,socks-proxy.ts,sandbox-utils.ts,sandbox-schemas.ts,sandbox-violation-store.ts}`
   - 官方文档与工程博客：`https://code.claude.com/docs/en/sandboxing`、`https://www.anthropic.com/engineering/claude-code-sandboxing`

3. **Google Gemini CLI**
   - 仓库：`https://github.com/google-gemini/gemini-cli`
   - 关键源码（一代整进程重入）：`packages/cli/src/gemini.tsx`、`packages/cli/src/config/sandboxConfig.ts`、`packages/cli/src/utils/sandbox.ts`、`packages/cli/src/utils/sandbox-macos-*.sb`、`packages/core/src/tools/shell.ts`、`packages/core/src/services/shellExecutionService.ts`
   - 关键源码（二代按命令子进程沙箱）：`packages/core/src/sandbox/{MacOsSandboxManager.ts,LinuxSandboxManager.ts,windows/WindowsSandboxManager.ts}`
   - 官方文档：`https://github.com/google-gemini/gemini-cli/blob/main/docs/cli/sandbox.md`

4. **OpenHands**
   - 仓库：`https://github.com/All-Hands-AI/OpenHands`
   - 关键源码：`openhands/controller/agent_controller.py`、`openhands/events/stream.py`、`openhands/llm/llm.py`、`openhands/runtime/base.py`、`openhands/runtime/impl/action_execution/action_execution_client.py`、`openhands/runtime/impl/docker/docker_runtime.py`、`openhands/runtime/action_execution_server.py`

5. **SWE-agent & SWE-ReX**
   - 仓库：`https://github.com/SWE-agent/SWE-agent`、`https://github.com/SWE-agent/SWE-ReX`
   - 关键源码：`sweagent/agent/{agents.py,models.py}`、`sweagent/environment/swe_env.py`、`src/swerex/deployment/{abstract.py,docker.py}`、`src/swerex/runtime/{abstract.py,remote.py}`、`src/swerex/server.py`

### 本仓库源码与既有调研取证

- `aaa` 沙箱与边界源码：[src/aaa/sandbox/DESIGN.md](../../src/aaa/sandbox/DESIGN.md)、[src/aaa/boundary/policy.py](../../src/aaa/boundary/policy.py)、[src/aaa/boundary/dangerous_command.py](../../src/aaa/boundary/dangerous_command.py)、[src/aaa/tools/builtin/_sandbox_exec.py](../../src/aaa/tools/builtin/_sandbox_exec.py)、[src/aaa/tools/builtin/processes.py](../../src/aaa/tools/builtin/processes.py)、[src/aaa/tools/builtin/files.py](../../src/aaa/tools/builtin/files.py)、[src/aaa/plugins.py](../../src/aaa/plugins.py)、[src/aaa/extensions/loader.py](../../src/aaa/extensions/loader.py)、[src/aaa/runtime/agent.py](../../src/aaa/runtime/agent.py)、[src/aaa/runtime/delegation.py](../../src/aaa/runtime/delegation.py)、[src/aaa/trust.py](../../src/aaa/trust.py)
- `aaa` 架构与设计文档：[AGENTS.md](../../AGENTS.md)、[docs/architecture.md](../architecture.md)、[docs/sandbox-design.md](../sandbox-design.md)
- 既有调研文档：[Agent-Harness与Workflow架构综述.md](Agent-Harness与Workflow架构综述.md)、[harness-common-features.md](harness-common-features.md)
