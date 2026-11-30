"""外置知识引擎的最小协议：主动检索带出处，入库自管。

引擎自己负责切块、嵌入、去重与存储；宿主只给路径和检索预算，不碰
执行路径。检索是显式动作：没有轮前注入，也没有轮后观察——那属于 memory。
"""

from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Protocol, Sequence


@dataclass(frozen=True)
class KnowledgeEntry:
    """一条检索命中；`source` 是模型引用与用户回溯的唯一依据。"""

    content: str
    source: str = ""
    score: Optional[float] = None


@dataclass(frozen=True)
class SearchQuery:
    """一次检索的作用域与预算；字段由宿主填入，引擎不自行推断。"""

    text: str
    limit: int = 5


class KnowledgeEngine(Protocol):
    """外部知识引擎必须实现的最小接口；实现方不得接管 Agent 执行路径。"""

    def search(self, query: SearchQuery) -> Sequence[KnowledgeEntry]: ...

    def insert(self, path: Path) -> None:
        """入库一个文件或目录；切块、嵌入、去重全由引擎自己决定。"""
        ...


class KnowledgeEngineError(ValueError):
    """外置引擎来源、发现、构造或契约不满足；调用方应在启动期暴露。"""
