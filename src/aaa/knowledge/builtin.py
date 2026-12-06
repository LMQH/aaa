"""内置知识库：Agno Knowledge + 可切换向量库 + OpenAI 兼容嵌入器。

索引路径按（渠道，嵌入模型，维度）隔离：换渠道、换模型或换维度即新建目录，
旧向量不迁移、不自动删除。启动不联网：端点或依赖不可用时构造失败，由宿主降级为关闭。
"""

import hashlib
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple

from agno.knowledge.embedder.openai_like import OpenAILikeEmbedder
from agno.knowledge.knowledge import Knowledge

from .host import INSTRUCTIONS, SettingsLike
from .protocol import KnowledgeEngineError
from .stores import resolve_store, store_ids

logger = logging.getLogger("aaa.knowledge")

OPENAI_COMPAT_EMBED_APIS = frozenset({
    "openai",
    "openai-completions",
    "deepseek",
    "moonshot",
    "dashscope",
    "minimax",
    "openrouter",
    "siliconflow",
    "glm",
})


@dataclass(frozen=True)
class EmbedModelConfig:
    """宿主按第 3 层 `knowledge_embed` 角色解析出的只读嵌入模型配置。"""

    provider: str
    model_id: str
    api: str
    base_url: str
    api_key: str
    dimensions: Optional[int] = None


def vector_db_ids() -> Tuple[str, ...]:
    """可用存储后端；含内置 lancedb 与发现的插件。"""
    return store_ids()


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9._-]+", "-", text.strip().lower()).strip("-") or "default"


def index_dir(settings: SettingsLike, embed: EmbedModelConfig) -> Path:
    """索引根：内置/<渠道>-<嵌入模型>-<维度>-<身份哈希>/；用完整身份防简化拼接碰撞。"""
    if not embed.dimensions or embed.dimensions <= 0:
        raise KnowledgeEngineError(
            f"嵌入模型 {embed.provider}/{embed.model_id} 缺少正整数维度（dimensions），请在 /provide 中补齐"
        )
    provider = _slug(embed.provider)
    model = _slug(embed.model_id)
    dims = int(embed.dimensions)
    identity = f"{embed.provider}\0{embed.model_id}\0{dims}".encode("utf-8")
    digest = hashlib.sha256(identity).hexdigest()[:12]
    root = Path(settings.get("knowledge.data_root")).expanduser()
    return root / "builtin" / f"{provider}-{model}-{dims}-{digest}"


def build_embedder(settings: SettingsLike, embed: Optional[EmbedModelConfig]) -> OpenAILikeEmbedder:
    """OpenAI 兼容 embeddings 端点；未配置或协议不兼容直接拒绝。"""
    if embed is None:
        raise KnowledgeEngineError(
            "内置知识库未配置嵌入模型：请先用 /provide 接入嵌入模型，并在 /model list 中配置 embedding 表"
        )
    if embed.api not in OPENAI_COMPAT_EMBED_APIS:
        raise KnowledgeEngineError(
            f"内置知识库暂不支持 {embed.api} 原生嵌入协议（{embed.provider}/{embed.model_id}），请改绑 OpenAI 兼容端点"
        )
    base_url = str(embed.base_url or "").strip()
    if not base_url:
        raise KnowledgeEngineError(
            f"嵌入模型 {embed.provider}/{embed.model_id} 缺少端点地址（base_url）"
        )
    if not embed.dimensions or embed.dimensions <= 0:
        raise KnowledgeEngineError(
            f"嵌入模型 {embed.provider}/{embed.model_id} 缺少正整数维度（dimensions），请在 /provide 中补齐"
        )
    return OpenAILikeEmbedder(
        id=embed.model_id,
        dimensions=int(embed.dimensions),
        api_key=embed.api_key or "not-provided",
        base_url=base_url,
        client_params={"timeout": float(settings.get("knowledge.embed_timeout"))},
    )


def build_vector_db(settings: SettingsLike, embedder, embed: EmbedModelConfig) -> object:
    name = str(settings.get("knowledge.vector_db"))
    if name not in store_ids():
        raise KnowledgeEngineError(
            f"未知向量存储：{name}（可选：{'、'.join(store_ids()) or '无'}）"
        )
    return resolve_store(name, index_dir(settings, embed) / name, embedder)


class BuiltinKnowledge(Knowledge):
    """只覆写提示块：检索与存储仍由 Agno 原生执行。"""

    embed_label: str = ""
    embed_index_path: Optional[Path] = None

    def build_context(self, **kwargs) -> str:
        return INSTRUCTIONS

    async def abuild_context(self, **kwargs) -> str:
        return INSTRUCTIONS


def open_builtin(
    settings: SettingsLike,
    *,
    embed: Optional[EmbedModelConfig] = None,
) -> BuiltinKnowledge:
    """构造内置知识库；任何失败都抛 KnowledgeEngineError 由宿主降级。"""
    embedder = build_embedder(settings, embed)
    assert embed is not None
    idx_path = index_dir(settings, embed)
    vector_db = build_vector_db(settings, embedder, embed)
    contents_dir = Path(settings.get("knowledge.data_root")).expanduser() / "builtin"
    contents_dir.mkdir(parents=True, exist_ok=True)
    from agno.db.sqlite import SqliteDb

    knowledge = BuiltinKnowledge(
        name="aaa-knowledge",
        vector_db=vector_db,
        contents_db=SqliteDb(db_file=str(contents_dir / "contents.db")),
        max_results=int(settings.get("knowledge.search_limit")),
    )
    knowledge.embed_label = f"{embed.provider}/{embed.model_id}"
    knowledge.embed_index_path = idx_path
    return knowledge
