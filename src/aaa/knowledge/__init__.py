"""知识库：主动检索、带出处的内置或外置引擎。"""

from .builtin import (
    BuiltinKnowledge,
    EmbedModelConfig,
    index_dir,
    open_builtin,
    vector_db_ids,
)
from .host import KnowledgeHost
from .protocol import KnowledgeEngine, KnowledgeEngineError, KnowledgeEntry, SearchQuery
from .registry import engine_ids, get_engine

__all__ = [
    "BuiltinKnowledge",
    "EmbedModelConfig",
    "KnowledgeEngine",
    "KnowledgeEngineError",
    "KnowledgeEntry",
    "KnowledgeHost",
    "SearchQuery",
    "engine_ids",
    "get_engine",
    "index_dir",
    "open_builtin",
    "vector_db_ids",
]
