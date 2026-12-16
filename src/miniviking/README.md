# MiniViking

随 aaa 一起安装的外置记忆引擎：自动把对话蒸馏成可检索的上下文树，并在后续对话开始前自动召回注入。引擎以本机共享服务运行（`miniviking serve`），aaa 通过共享客户端连接；aaa 核心不直接 import 本包内部实现。机制与不变量见 [DESIGN.md](DESIGN.md)。

## 启用

在 aaa 里选择并手动重启（默认关闭）：

```text
/memory engine external:miniviking
```

`external:miniviking` 路由到共享 miniviking 服务，不再加载旧的进程内 `aaa.memory_engines` 入口点。启用后 Agno 内置记忆关闭；启动失败时 aaa 以关闭状态运行，已保存的选择保留。

共享引擎默认根目录为 `~/.aaa/engine/`（尊重 `aaa` 的 `AAA_BASE_HOME`），可通过 `~/.aaa/engine-client.toml` 的 `[engine].root` 覆盖。aaa 在需要时自动拉起引擎；同一规范化 engine root 只允许一个活跃实例。

## 它做什么

- **自动蒸馏**：每轮结束后后台调用 LLM，抽取值得长期保留的信息（偏好、事实、决定、约定），写成记忆节点并滚动更新会话摘要；同标题自动合并，按 `run_id` 幂等。
- **自动召回**：每轮开始前按输入查本地索引（中文子串友好），命中条目带 `viking://` URI 注入 system prompt；下一轮不重复注入。
- **一棵上下文树**：用户认知、Agent 交互记忆、导入的资源、技能说明都是同一文件树上的节点；文件树是事实源，SQLite 包含可重建索引与持久化任务状态。
- **显式读写**：模型可用下表工具直接读写记忆树；删除、导入、写技能会请求人工确认。

| 工具 | 用途 | 确认 |
|---|---|---|
| `viking_search` | 关键词/语义检索（memory / resource / skill / all） | 否 |
| `viking_read` | 读节点：abstract / overview / full；可查导入任务状态 | 否 |
| `viking_browse` | 浏览树：tree / list / stat | 否 |
| `viking_remember` | 显式写入一条 Agent 交互记忆 | 否 |
| `viking_forget` | 按精确 URI 删除 | 是 |
| `viking_add_resource` | 导入本地文件/目录（后台切块、摘要、入索引） | 是 |
| `viking_add_skill` | 写入技能说明（SKILL.md，数据不执行） | 是 |

## 数据在哪

默认引擎根为 `~/.aaa/engine/`：

```text
├── config.toml        # 引擎配置：模型、限额、检索与嵌入
├── policy.toml        # 按 Agent 的用户认知读取/贡献权限
├── state.sqlite3      # 可重建检索索引 + 持久化任务状态
├── models/            # 本地嵌入模型缓存（用户私有 0700）
├── logs/              # 引擎运行日志
├── run/               # 本地 IPC socket / named pipe 与实例锁
└── vault/
    ├── <account>/<user>/memories/            # 用户认知（跨 Agent，受 policy 控制）
    └── <account>/<user>/agents/<agent>/      # Agent 私有交互空间
        ├── memories/
        ├── sessions/
        ├── resources/
        ├── skills/
        └── journal/
```

数据按 `account/user/agent` 隔离；身份由宿主注入，模型不能通过工具参数指定身份。用户认知归属于 `(account, user)`，默认同一用户的 Agent 可读可贡献，可按 Agent 在 `policy.toml` 中关闭；`/memory cognition`、`/memory access`、`/memory block` 提供治理入口。

## 语义检索（可选增强）

默认开启 BGE 语义检索，需要安装可选增强（llama.cpp 跑 GGUF + sqlite-vec 向量索引，**不需要 torch**，仅约 50MB 依赖）。**两种安装方式**：

1. **在 aaa 里装（推荐，无需命令行）**：`/memory embedding install`——后台安装（默认源失败自动改用国内镜像重试），`/memory embedding` 查看进度；选中 miniviking 引擎时也会主动询问是否安装。
2. **命令行**：`pip install 'aaa[embedding]'`（或 uv/pipx 等效命令）。

- 内置默认模型 `bge-small-zh-v1.5`（f16，512 维）；支持全部 BGE 系列按模型名配置。
- 启用引擎后首次使用自动从国内镜像 **hf-mirror.com** **直连下载** GGUF 权重（约 48MB，来源 `CompendiumLabs/{model}-gguf`，BGE 全系 base/large/m3 同模式）到 `<engine_root>/models/`，全程不走代理；之后纯本地推理，查询嵌入本地完成，不发起网络请求。
- 也可改用远程 embedding API（OpenAI 兼容端点，如 SiliconFlow 的 bge-m3）：

```toml
[embedding]
provider = "api"
model = "BAAI/bge-m3"
base_url = "https://api.siliconflow.cn/v1"
api_key = "sk-..."

# 本地来源覆盖（可选）：
# model = "bge-m3"
# model_path = "/path/to/bge-m3-f16.gguf"   # 本地文件，跳过下载
# repo = "CompendiumLabs/bge-m3-gguf"       # 自定义 GGUF 仓库
# file = "bge-m3-f16.gguf"                  # 自定义文件名
```

- 未安装增强、权重下载失败或推理异常时，**自动降级为纯关键词检索**并告警，记忆功能不受影响。
- 换嵌入模型后，后台任务自动对全部节点重新生成向量。

## 模型与配置

共享引擎自持 `<engine_root>/config.toml`。抽取与摘要默认 `inherit = true`：若未显式配置完整模型，会回落读取 aaa 默认渠道的 OpenAI 兼容模型；需要独立模型或关闭继承时：

```toml
[llm]
inherit = false
provider = "my-provider"
model = "my-model"
base_url = "https://..."
api_key = "sk-..."        # 或 api_key_env = "MINIVIKING_API_KEY"

[limits]                   # 均有内置默认值，可只写需要覆盖的键
max_memories_per_turn = 6
chunk_chars = 4000
```

服务化引擎不接收宿主的 `HostModels`; 旧进程内插件协议中的 host 模型注入已退役。模型不可用（未配置、调用失败重试耗尽）时退化为机械摘要：原始轮次仍可检索，记忆功能不断。

## 边界

- 只做本地文件/目录导入，不做 URL；网络请求只有两类——蒸馏所配的模型与嵌入（GGUF 权重下载 / API），且都不阻断使用（失败降级）。
- 中文检索为关键词（FTS5 trigram + 抽取关键词）与 BGE 语义的混合；共享服务进程是唯一写入者，多个客户端并发接入由服务端串行化，不支持绕过服务直接让多个进程写同一引擎根。
- `/memory` 显示的条目数来自本引擎；与 aaa 的技能目录（`agno.skills`）是两套体系，互不影响。

## 与 OpenViking 的关系

MiniViking 的定位与一部分机制借鉴自 [OpenViking](https://github.com/volcengine/OpenViking)（火山引擎开源的 Agent 上下文数据库）：上下文树的组织方式（记忆、资源、技能同构存放）、`viking://` 式 URI 寻址、L0/L1 摘要分层，以及"GGUF 权重 + llama.cpp 本地推理"的嵌入方案。

但它不是 OpenViking 的移植或子集——只借鉴设计思想，未复制任何代码：

- **体量**：OpenViking 是服务化的独立产品（自带原生向量引擎、Web 网关与云 API 生态）；MiniViking 是随 aaa 分发的轻量共享引擎，事实源就是一个文件树加 SQLite。
- **运行形态**：OpenViking 独立部署，经 SDK/MCP 被多个宿主使用；MiniViking 作为 aaa 的内置外置引擎，由 aaa 按需拉起/停止，也可通过 `miniviking serve` 前台运行，服务本机同一用户的多个 aaa Agent/进程。
- **许可**：OpenViking 为 AGPL-3.0；MiniViking 是 aaa 的原创实现，仅受 aaa 自身许可约束。

## 开发与测试

- 手动运行共享引擎：`PYTHONPATH=src .venv/bin/python -m miniviking serve --engine-root <path>`；aaa 会按需拉起同一入口。
- 测试（不联网、假模型）：

```bash
PYTHONPATH=src:tests AGNO_TELEMETRY=false .venv/bin/python -B -m unittest test_miniviking
```

- 打包：`uv build`；wheel 同时含 `aaa/` 与 `miniviking/`，控制台入口为 `aaa` 与 `miniviking`；不再声明旧的 `aaa.memory_engines` 进程内入口点。
