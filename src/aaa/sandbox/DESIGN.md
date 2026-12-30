# sandbox — 模块设计

状态：**已实现（macOS Seatbelt、Linux `bwrap` 与 Windows 显式不支持占位均已落地；Windows OS 沙箱列为独立后置专项）。** 跨模块架构、三模式写矩阵、交互偏好轴与退役范围见 [`docs/sandbox-design.md`](../../../docs/sandbox-design.md)。

## 一、边界与目标

OS 级**子进程写隔离**执行层：

- 提供当前平台的沙箱可用性探针；
- 接收 `boundary` 声明的 `SandboxPolicy`，把子进程的文件写边界落到平台强制机制上；
- 返回结构化执行结果与违规/不可用原因；
- **不承担文件工具 RPC**：内置文件工具在 `tools` 内消费同一 `SandboxPolicy` 做进程内强校验；
- 不装配工具、不读配置、不做审批交互、不认识 agent 与 Plan 模式。

`boundary` 拥有策略（`SandboxPolicy`、`ApprovalPolicy`）与审批判定；`sandbox` 只负责子进程沙箱执行。两者不合并。

## 二、拥有者与不变量

- 唯一职责：把 `SandboxPolicy` 的文件写边界落实到子进程执行；读与网络不在本层拦截，策略之外不做产品判断。
- 依赖单向：只 import `boundary` 的策略值对象与平台依赖；不 import `tools`、`runtime`、`cli`、`config`。
- 无状态调用：工作目录、策略与环境由调用方每次传入；不缓存跨会话授权。
- **本层严格 Fail Closed**：平台不支持、依赖缺失（如 Linux 未装 `bwrap`）或策略无法完整落实（如无法保护顶层只读目录）时，必须显式返回不可用/失败结果，**绝不静默放行或回退为无沙箱裸跑**。是否向用户提示降级为逐条审批由外层 `boundary`/`cli` 决定。
- 平台隔离：macOS / Linux / Windows 适配器彼此独立；能力差异如实上报，不伪装同强度。
- 违规结构化返回：被沙箱拦下的子进程操作返回可辨识的 `denied` 状态与原因，不吞异常、不抛穿宿主进程。
- 进程树生命周期兼容：前台超时/取消回收、后台任务（`background=True`）及退出清理保持整组终止语义，不因沙箱包装留下孤儿进程。
- 前台执行统一收敛在 `sandbox._process.run_managed_subprocess` 与 `kill_process_tree`：POSIX 采用 `start_new_session` + `killpg` 进程组回收，Windows 采用 `CREATE_NEW_PROCESS_GROUP` + `taskkill /T /F` 整树回收（兜底 `process.kill`）；经 `communicate_with_cancel` 支持协作取消、超时与输出截断并返回 `SandboxResult`，同时供 POSIX 沙箱、前台 shell/PowerShell 与 Workflow 命令步骤共用。

## 三、对外接口

```python
# boundary 定义（核心字段）
@dataclass(frozen=True)
class SandboxPolicy:
    mode: Literal["read-only", "workspace-write", "danger-full-access"]
    writable_roots: tuple[Path, ...] = ()          # workspace-write 为工作区 + /tmp + $TMPDIR
    readonly_subpaths: tuple[Path, ...] = ()       # 工作区顶层 .git / .agents / .aws / .aaa

# sandbox 提供（src/aaa/sandbox/types.py 与 __init__.py）
class SandboxUnavailableError(RuntimeError): ...

@dataclass(frozen=True)
class SandboxProbe:
    available: bool
    backend: str | None = None                     # "seatbelt" | "bwrap" | None
    reason: str | None = None                      # 不可用原因
    hint: str | None = None                        # 修复指引（如安装 bwrap）

@dataclass(frozen=True)
class SandboxResult:
    status: Literal["ok", "denied", "failed", "unavailable", "cancelled"]
    exit_code: int | None = None
    stdout: bytes = b""
    stderr: bytes = b""
    reason: str | None = None

class Sandbox(Protocol):
    def probe(self) -> SandboxProbe: ...

    def wrap_argv(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        policy: SandboxPolicy,
    ) -> Sequence[str]: ...

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: Path,
        policy: SandboxPolicy,
        env: Mapping[str, str] | None = None,
        stdin: bytes | None = None,
        timeout: float | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> SandboxResult: ...
```

- `default_sandbox()` 按当前平台返回对应适配器（`SeatbeltSandbox` / `BwrapSandbox` / `WindowsStubSandbox`）。
- 内部结构：`types.py`（公共类型、协议与 `EPERM`/`EROFS` 写拦截信号识别）、`_process.py`（可取消的 `communicate` 等待辅助）、`_posix.py`（POSIX 独立进程组执行与结果归类共享辅助）、`macos.py`、`linux.py`、`windows.py`；各平台适配器彼此独立，不互相 import。
- `probe()` 供启动阶段与状态显示探测当前平台沙箱是否可用及修复建议（macOS 真实运行最小 `sandbox-exec` 探测以拦住嵌套沙箱；Linux 真实运行最小 `bwrap` 探测以拦住容器禁 userns 假阳性）。
- `wrap_argv()` 与 `run()` 分别支撑后台受管进程（复用 `tools/builtin/processes` 的独立进程组与输出缓冲）和一次性前台受限执行；接口不泄露 SBPL 或 `bwrap` 参数等平台细节。沙箱不可用时 `wrap_argv()` 抛 `SandboxUnavailableError`，`run()` 返回 `status="unavailable"`。
- 当 `policy.mode == "danger-full-access"` 或调用方经审批显式提权跳过沙箱时，不经本层包装直接运行。

## 四、执行模型

### 4.1 前台与后台命令

- `run_shell_command`（前台与 `background=True`）和 `run_powershell` 在受限模式下经 `sandbox` 启动子进程，策略在 spawn 时落实。
- 输出解码、截断上限、超时与进程组整树回收沿用 `tools/builtin/processes` 的不变量；沙箱包装不得破坏新 session / 进程组边界。
- 子进程因写边界被内核拒绝时，返回 `denied` 与清晰原因（含当前可写范围提示），由工具层回填给模型；模型如需出沙箱，在下一次调用显式携带提权参数走调用前审批。

### 4.2 文件工具与委派

- 内置文件工具（`read`/`write`/`edit`/`move`/`delete`/`grep`/`find`）留在 `tools` 进程内执行，不经本模块；写类操作直接消费 `boundary.SandboxPolicy` 做 `realpath` 规范化校验。
- 委派子代理与后台任务继承父级 `SandboxPolicy`，允许单向收窄、绝不放宽；其发起的所有子进程走同一执行路径。

## 五、平台适配

| 平台 | 机制 | 策略表达能力 | 排期 |
|---|---|---|---|
| **macOS** | Seatbelt（`/usr/bin/sandbox-exec` + 动态 SBPL） | 默认放行读与网络，全局 `deny file-write*`，按 `writable_roots` 放行写，再对 `readonly_subpaths` 与无副作用设备节点（`/dev/null`）精确规则收口 | **首版** |
| **Linux** | `bubblewrap`（`bwrap`） | `--ro-bind / /`，对 `writable_roots` 执行 `--bind`，对 `readonly_subpaths` 执行 `--ro-bind` 挖只读洞；不隔离网络命名空间，保持联网零摩擦 | **首版** |
| **Windows** | Restricted Token + 目录 ACL + MIC（待专项验证） | 首版显式返回 `SandboxProbe(available=False)`，不伪装支持 | **后置专项** |

- Linux 不做放弃顶层只读保护的 Landlock 降级：未安装 `bwrap` 或环境禁用 user namespace 时，`probe()` 返回 `available=False` 并给出安装/环境修复提示，由外层显式进入「无沙箱逐条审批降级」或拒绝（非交互/子代理）。
- 平台能力差异如实说明：
  - macOS Seatbelt 通过 SBPL `(deny file-write* (literal …) (subpath …))` 同时阻断修改已有受保护目录以及新建尚不存在的顶层 `.git`/`.agents`/`.aws`/`.aaa`。
  - Linux `bwrap` 对工作区内已存在的受保护顶层子目录执行 `--ro-bind` 挖只读洞；Linux 挂载点必须以宿主机 inode 存在，在可写 `--bind` 工作区内挂载不存在路径会污染宿主机工作区，故 `bwrap` 不为不存在的受保护子目录创建占位文件（内置文件工具在全平台仍通过进程内 `SandboxPolicy.can_write` 阻断写入或新建这些路径）。
  - 跨平台一致保护：在两平台均能仅放行新建 `.git` 而保持其余隔离之前，`judge` 在受限模式下（含 `escalate=True`）统一拒绝 `git init` 并提示用户手动初始化或切换完全开放模式，绝不为此整次解除隔离。
- 写拒绝归类只匹配内核写隔离错误信号（Seatbelt 的 `EPERM` / `"operation not permitted"` 与 `bwrap` 的 `EROFS` / `"read-only file system"`），不匹配通用 `EACCES`（`"permission denied"`），避免将普通非可执行文件或 SSH 认证失败误报为沙箱拦截。

## 六、测试方向

- **探针与失败语义**：可用、缺依赖、无权限（如禁 userns）、Windows 未支持四类场景均返回预期 `SandboxProbe` / `unavailable`，绝不静默放行。
- **写边界实测（macOS / Linux）**：
  - `read-only`：写工作区、写 `/tmp`、重定向写入均被拒；读文件与写 `/dev/null` 成功；
  - `workspace-write`：写工作区普通文件与 `/tmp` 成功；写工作区外路径被拒；改写或新建工作区顶层 `.git`、`.agents`、`.aws`、`.aaa` 被拒；符号链接指向工作区外写入被拒；
  - 读与网络：受限模式下读系统工具链与常规本地/网络操作不受沙箱阻断。
- **生命周期与回收**：超时杀整棵子进程树、后台 job `job_kill` 与退出清理不残留子进程或临时 profile 文件。
- **结构化违规识别**：能稳定区分「沙箱写拒绝（`denied`）」与「普通命令非零退出（`ok` 带非零 `exit_code`）」。
