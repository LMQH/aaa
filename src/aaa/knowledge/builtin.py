"""内置知识库：Agno Knowledge + 可切换向量库 + OpenAI 兼容嵌入器。

索引路径按（引擎，嵌入模型）分目录，换嵌入模型即换目录，旧向量不迁移。
启动不联网：端点或依赖不可用时构造失败，由宿主降级为关闭。
"""

import logging
import os
import re
from pathlib import Path
from typing import Tuple

from agno.knowledge.embedder.openai_like import OpenAILikeEmbedder
from agno.knowledge.knowledge import Knowledge

from .host import INSTRUCTIONS, SettingsLike
from .protocol import KnowledgeEngineError
from .stores import resolve_store, store_ids

logger = logging.getLogger("aaa.knowledge")


def vector_db_ids() -> Tuple[str, ...]:
    """可用存储后端；含内置 lancedb 与发现的插件。"""
    return store_ids()


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9._-]+", "-", text.strip().lower()).strip("-") or "default"


def index_dir(settings: SettingsLike) -> Path:
    """索引根：内置/<嵌入模型>-<维度>/；换模型即新建目录。"""
    model = _slug(str(settings.get("knowledge.embed_model")))
    dimensions = int(settings.get("knowledge.embed_dimensions"))
    root = Path(settings.get("knowledge.data_root")).expanduser()
    return root / "builtin" / f"{model}-{dimensions}"


def build_embedder(settings: SettingsLike) -> OpenAILikeEmbedder:
    """OpenAI 兼容 embeddings 端点；端点为空直接拒绝（不猜默认地址）。"""
    base_url = str(settings.get("knowledge.embed_base_url")).strip()
    if not base_url:
        raise KnowledgeEngineError(
            "内置知识库缺少嵌入端点：设置 knowledge.embed_base_url（OpenAI 兼容 /v1/embeddings）"
        )
    api_key_env = str(settings.get("knowledge.embed_api_key_env")).strip()
    api_key = (os.environ.get(api_key_env) if api_key_env else "") or "not-provided"
    return OpenAILikeEmbedder(
        id=str(settings.get("knowledge.embed_model")),
        dimensions=int(settings.get("knowledge.embed_dimensions")),
        api_key=api_key,
        base_url=base_url,
        client_params={"timeout": float(settings.get("knowledge.embed_timeout"))},
    )


def build_vector_db(settings: SettingsLike, embedder) -> object:
    name = str(settings.get("knowledge.vector_db"))
    if name not in store_ids():
        raise KnowledgeEngineError(
            f"未知向量存储：{name}（可选：{'、'.join(store_ids()) or '无'}）"
        )
    return resolve_store(name, index_dir(settings) / name, embedder)


class BuiltinKnowledge(Knowledge):
    """只覆写提示块：检索与存储仍由 Agno 原生执行。"""

    def build_context(self, **kwargs) -> str:
        return INSTRUCTIONS

    async def abuild_context(self, **kwargs) -> str:
        return INSTRUCTIONS


def open_builtin(settings: SettingsLike) -> BuiltinKnowledge:
    """构造内置知识库；任何失败都抛 KnowledgeEngineError 由宿主降级。"""
    embedder = build_embedder(settings)
    vector_db = build_vector_db(settings, embedder)
    contents_dir = Path(settings.get("knowledge.data_root")).expanduser() / "builtin"
    contents_dir.mkdir(parents=True, exist_ok=True)
    from agno.db.sqlite import SqliteDb

    return BuiltinKnowledge(
        name="aaa-knowledge",
        vector_db=vector_db,
        contents_db=SqliteDb(db_file=str(contents_dir / "contents.db")),
        max_results=int(settings.get("knowledge.search_limit")),
    )
