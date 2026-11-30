# 知识引擎

知识库是**主动检索面**：模型需要时调用 `search_knowledge_base`，结果带出处；没有每轮自动注入。记忆（[memory-engine.md](memory-engine.md)）管对话中涌现、被动召回的事实，两者按数据来源与权威分工。

## 位置与发现

- 用户目录：`~/.aaa/knowledge_engines/<id>.py`
- 项目目录：仓库根 `.aaa/knowledge_engines/<id>.py`（需仓库信任）
- 安装包：entry point `aaa.knowledge_engines`

优先级：项目目录 > 用户目录 > 入口点；同名时本地文件优先。发现阶段不执行插件代码，只用 `/knowledge` 选择后加载。

## 写法

```python
from pathlib import Path

from aaa.knowledge.protocol import KnowledgeEntry, SearchQuery


class Engine:
    def __init__(self, data_dir):     # 独立数据目录，引擎自管存储
        self.data_dir = data_dir

    def search(self, query: SearchQuery):
        for hit in self._rank(query.text, query.limit):
            yield KnowledgeEntry(content=hit.text, source=hit.path)

    def insert(self, path: Path):     # 必须是文件或目录；切块、嵌入、去重自管
        self._ingest(path)

    def close(self):                  # 可选
        ...


ENGINE = Engine
```

规则：

- 工厂只接收一个 `Path`（`<knowledge.data_root>/external-<id>/`），不传 Agent、模型或 Agno 对象。
- `search(SearchQuery)` 返回 `KnowledgeEntry` 序列；`source` 是模型引用与用户回溯的唯一依据，不要留空。
- `insert(path)` 是必需方法：`/knowledge add` 确认后把文件或目录原样交给它，怎么切、怎么算、怎么去重、存在哪，全归引擎。启动时校验 `search` 与 `insert` 都存在，缺任一则本次以关闭状态启动并提示。
- 检索有超时（`knowledge.search_timeout`）与字符预算（`knowledge.search_chars`）；异常或超时由宿主转成 `Error: <原因>`，不打断执行循环。入库不设超时，与长任务一致，失败转成提示。
- 可选 `close()` 在退出时调用；重复关闭要幂等。
- 入库只由 `/knowledge add` 触发，不做后台自动索引、不做轮前注入。

## 启用与生效

`/knowledge` 弹菜单选择，或 `/knowledge engine external:<id>` 直达。选择只保存，**重启后生效**；切换不迁移、不删除数据。

## 内置引擎

`/knowledge engine builtin` 使用 Agno `Knowledge`：

- 向量库：`knowledge.vector_db`，默认 `lancedb`；可选内置 lancedb 与已安装的存储后端插件（见下节）。
- 嵌入：`knowledge.embed_base_url` 指向任意 OpenAI 兼容 `/v1/embeddings` 端点；默认本地 BGE-small-zh-v1.5 服务（512 维）。miniviking 可以配置同一个地址，但两边代码互不依赖。
- 索引路径按嵌入模型与存储后端分目录：`~/.aaa/knowledge/builtin/<模型>-<维度>/<存储后端>/`；换模型或换后端即换目录，旧向量不迁移。
- 端点为空时启动即关闭并提示，不做联网探测。
- 入库：`/knowledge add <文件或目录>`，确认一次后由 Agno 原生 `insert` 切块、嵌入并写入 `contents.db` 与 LanceDB，重复入库按内容去重。

## 存储后端（VectorDb）

内置引擎的存储可换成插件：插件直接实现 Agno 的 `agno.vectordb.VectorDb`，aaa 只发现、构造并交给 `Knowledge`，不做适配层。

位置：

- 用户目录：`~/.aaa/knowledge_stores/<id>.py`
- 安装包：entry point `aaa.knowledge_stores`

发现阶段只列文件名与入口点，不执行插件代码；项目级 `.aaa/knowledge_stores` 不参与发现。

写法（导出可调用对象 `STORE`）：

```python
from agno.vectordb.lancedb import LanceDb


def STORE(path, embedder):
    return LanceDb(uri=str(path), table_name="knowledge", embedder=embedder)
```

规则：

- `STORE(path, embedder)` 返回 `agno.vectordb.VectorDb` 实例；`path` 是该后端专属的索引目录，宿主已创建。返回其他类型、加载或构造抛异常都按启动失败处理：知识库降级为关闭并提示，不重试、不回退内置。
- 插件需要额外配置时自读环境变量或自己的配置文件；宿主只传 `(path, embedder)`。
- 名字须匹配 `[a-z0-9][a-z0-9_-]*`，不合规的文件名与入口点在发现期直接忽略。
- 通过 `/config knowledge.vector_db` 或 `/knowledge` 选择，重启生效。索引落 `<knowledge.data_root>/builtin/<模型>-<维度>/<id>/`：换嵌入模型或换后端即换目录，不做迁移。
- 内置 `lancedb` 始终可选，不需要插件。

## 边界

- 不做每轮自动注入，也不写会话历史；那属于 memory 的召回通路。
- 不接管 Agent 执行循环，不修改系统提示词模板。
- 检索工具由 Agno 原生注入，插件不自行注册同名工具。
