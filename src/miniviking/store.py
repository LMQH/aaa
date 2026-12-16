"""文件树存储：URI、frontmatter、原子写与命名空间隔离。

新布局：
  vault/<account>/<user>/memories/<rel>             用户认知记忆
  vault/<account>/<user>/agents/<agent>/<kind>/<rel> Agent 交互内容

文件树是唯一事实源；SQLite 只是派生索引。所有落盘路径都校验在命名空间根之下。
旧 URI `viking://<user>/<agent>/<kind>/<rel>` 作为 default 账号的兼容别名解析。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, Optional, Sequence, Tuple

import yaml

from .safety import redact_payload, redact_secrets

KINDS: Tuple[str, ...] = ("memories", "sessions", "resources", "skills")
KIND_SET = frozenset(KINDS)
AGENT_KINDS: Tuple[str, ...] = (*KINDS, "journal")
AGENT_KIND_SET = frozenset(AGENT_KINDS)
USER_SCOPE = "@user"
_UNSAFE = re.compile(r"[^\w.-]+", re.UNICODE)
_PREFIX = "viking://"


def slug(text: object, fallback: str = "node") -> str:
    """路径与标题键的稳定 slug；发生改写时追加哈希避免碰撞。"""
    raw = str(text or "").strip()
    cleaned = _UNSAFE.sub("_", raw).strip("._-")
    if not cleaned:
        cleaned = fallback
    if cleaned != raw or len(cleaned) > 64:
        digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:8]
        cleaned = f"{cleaned[:56]}-{digest}"
    return cleaned


def clean_rel(rel: object) -> str:
    text = str(rel or "").replace("\\", "/").strip("/")
    if not text:
        return ""
    parts = []
    for part in text.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise ValueError("路径不能包含 ..")
        parts.append(part)
    return "/".join(parts)


def _uri_parts(uri: str) -> list[str]:
    text = str(uri or "").strip()
    if not text.startswith(_PREFIX):
        raise ValueError("URI 不合法")
    body = text[len(_PREFIX):].strip("/")
    if not body:
        raise ValueError("URI 不合法")
    parts = body.split("/")
    if any(not part for part in parts):
        raise ValueError("URI 不合法")
    return parts


@dataclass(frozen=True)
class ParsedUri:
    account: str
    user: str
    agent: Optional[str]
    kind: str
    rel: str


def parse_uri(uri: str) -> ParsedUri:
    """解析规范 URI；旧 URI 由 Namespace.parse 做存在性兼容解析。"""
    parts = _uri_parts(uri)
    if len(parts) >= 5 and parts[2] == "agents":
        kind = parts[4]
        if kind not in AGENT_KIND_SET:
            raise ValueError(f"未知节点类型：{kind}")
        return ParsedUri(
            account=parts[0], user=parts[1], agent=parts[3], kind=kind,
            rel=clean_rel("/".join(parts[5:])),
        )
    if len(parts) >= 3 and parts[2] == "memories":
        return ParsedUri(
            account=parts[0], user=parts[1], agent=None, kind="memories",
            rel=clean_rel("/".join(parts[3:])),
        )
    raise ValueError("URI 不合法")


@dataclass(frozen=True)
class Node:
    uri: str
    kind: str
    rel: str
    path: Path
    title: str
    abstract: str = ""
    overview: str = ""
    body: str = ""
    tags: Tuple[str, ...] = ()
    keywords: Tuple[str, ...] = ()
    created: int = 0
    updated: int = 0
    source: str = ""
    importance: float = 0.0
    title_key: str = ""
    memory_type: str = "fact"
    source_type: str = ""
    scope: str = ""
    status: str = "active"
    version: int = 1
    source_agent: str = ""
    source_session: str = ""
    source_run: str = ""


def _atomic_write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    temp.write_text(text, encoding="utf-8")
    os.chmod(temp, 0o600)
    temp.replace(path)


def _split(text: str) -> Tuple[dict, str]:
    if not text.startswith("---\n"):
        return {}, text
    end = text.find("\n---\n", 4)
    if end < 0:
        return {}, text
    try:
        meta = yaml.safe_load(text[4:end]) or {}
    except Exception:
        return {}, text
    return (meta if isinstance(meta, dict) else {}), text[end + 5:]


def _strings(value: object) -> Tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(str(item) for item in value if str(item).strip())


class Store:
    """vault 根；按账号/用户/Agent 分出命名空间。"""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)

    def namespace(
        self, user_id: str, agent_id: str, account_id: str = "default",
    ) -> "Namespace":
        return Namespace(
            self, slug(account_id, "account"), slug(user_id, "user"), slug(agent_id, "agent"),
        )

    def user_namespace(self, user_id: str, account_id: str = "default") -> "Namespace":
        return Namespace(self, slug(account_id, "account"), slug(user_id, "user"), None)

    def iter_nodes(self) -> Iterator[Node]:
        """遍历全部命名空间的节点，用于索引重建。"""
        for path in sorted(self.root.rglob("*.md")):
            rel = path.relative_to(self.root)
            parts = rel.parts
            account: str
            user: str
            agent: Optional[str]
            kind: str
            node_rel: str
            if len(parts) >= 4 and parts[2] == "memories":
                account, user, kind = parts[0], parts[1], "memories"
                agent = None
                node_rel = "/".join(parts[3:])
                uri = f"viking://{account}/{user}/memories/{node_rel}"
            elif len(parts) >= 6 and parts[2] == "agents" and parts[4] in KIND_SET:
                account, user, agent, kind = parts[0], parts[1], parts[3], parts[4]
                node_rel = "/".join(parts[5:])
                uri = f"viking://{account}/{user}/agents/{agent}/{kind}/{node_rel}"
            else:
                continue
            try:
                node = self._read_path(path, uri, kind, node_rel)
            except Exception:
                continue
            if node is not None:
                yield node

    @staticmethod
    def _read_path(path: Path, uri: str, kind: str, rel: str) -> Optional[Node]:
        try:
            meta, body = _split(path.read_text(encoding="utf-8"))
        except Exception:
            return None
        title = str(meta.get("title") or Path(rel).stem)
        return Node(
            uri=uri,
            kind=kind,
            rel=rel,
            path=path,
            title=title,
            abstract=str(meta.get("abstract") or ""),
            overview=str(meta.get("overview") or ""),
            body=body,
            tags=_strings(meta.get("tags")),
            keywords=_strings(meta.get("keywords")),
            created=int(meta.get("created") or 0),
            updated=int(meta.get("updated") or 0),
            source=str(meta.get("source") or ""),
            importance=float(meta.get("importance") or 0.0),
            title_key=slug(title, "node"),
            memory_type=str(meta.get("memory_type") or "fact"),
            source_type=str(meta.get("source_type") or ""),
            scope=str(meta.get("scope") or ""),
            status=str(meta.get("status") or "active"),
            version=int(meta.get("version") or 1),
            source_agent=str(meta.get("source_agent") or ""),
            source_session=str(meta.get("source_session") or ""),
            source_run=str(meta.get("source_run") or ""),
        )


class Namespace:
    def __init__(self, store: Store, account: str, user: str, agent: Optional[str]) -> None:
        self.store = store
        self.account = account
        self.user = user
        self.agent = agent
        if agent is None:
            self.base = self.store.root / account / user
        else:
            self.base = self.store.root / account / user / "agents" / agent

    @property
    def owner(self) -> str:
        """索引 owner key：账号/用户；用于把不同账号的用户隔开。"""
        return f"{self.account}/{self.user}"

    @property
    def agent_key(self) -> str:
        return self.agent if self.agent is not None else USER_SCOPE

    def _require_kind(self, kind: str) -> None:
        allowed = AGENT_KIND_SET if self.agent is not None else frozenset({"memories"})
        if kind not in allowed:
            raise ValueError(f"未知节点类型：{kind}")

    def uri(self, kind: str, rel: str = "") -> str:
        self._require_kind(kind)
        cleaned = clean_rel(rel)
        suffix = f"/{cleaned}" if cleaned else ""
        if self.agent is None:
            return f"viking://{self.account}/{self.user}/memories{suffix}"
        return f"viking://{self.account}/{self.user}/agents/{self.agent}/{kind}{suffix}"

    def parse(self, uri: str) -> Tuple[str, str]:
        """返回 `(kind, rel)`；接受当前命名空间规范 URI 与旧 URI 兼容别名。"""
        parts = _uri_parts(uri)
        # 规范 Agent URI
        if (
            len(parts) >= 5
            and parts[2] == "agents"
            and self.agent is not None
            and parts[0] == self.account
            and parts[1] == self.user
            and parts[3] == self.agent
            and parts[4] in AGENT_KIND_SET
        ):
            return parts[4], clean_rel("/".join(parts[5:]))
        # 规范用户认知 URI
        if (
            len(parts) >= 3
            and parts[2] == "memories"
            and self.agent is None
            and parts[0] == self.account
            and parts[1] == self.user
        ):
            return "memories", clean_rel("/".join(parts[3:]))
        # 旧 URI：viking://<user>/<agent>/<kind>/<rel>，只有 default 账号兼容
        if (
            self.agent is not None
            and self.account == "default"
            and len(parts) >= 3
            and parts[0] == self.user
            and parts[1] in (self.agent, "aaa-main")
            and parts[2] in KIND_SET
        ):
            return parts[2], clean_rel("/".join(parts[3:]))
        raise ValueError("URI 不属于当前命名空间")

    def path(self, kind: str, rel: str = "") -> Path:
        self._require_kind(kind)
        root = (self.base / kind).resolve()
        target = (root / clean_rel(rel)).resolve()
        if target != root and not target.is_relative_to(root):
            raise ValueError("路径越界")
        return target

    def write(
        self, kind: str, rel: str, *, title: str, abstract: str = "", overview: str = "",
        body: str = "", tags: Sequence[str] = (), keywords: Sequence[str] = (),
        source: str = "", importance: float = 0.0, created: Optional[int] = None,
        memory_type: str = "fact", source_type: str = "", scope: str = "",
        status: str = "active", version: int = 1,
        source_agent: str = "", source_session: str = "", source_run: str = "",
    ) -> Node:
        cleaned = clean_rel(rel)
        if not cleaned:
            raise ValueError("缺少节点路径")
        now = int(time.time())
        stamp = int(created or now)
        title = redact_secrets(title)
        abstract = redact_secrets(abstract)
        overview = redact_secrets(overview)
        body = redact_secrets(body)
        meta = {
            "kind": kind,
            "title": str(title),
            "abstract": str(abstract),
            "overview": str(overview),
            "tags": [redact_secrets(item) for item in tags],
            "keywords": [redact_secrets(item) for item in keywords],
            "created": stamp,
            "updated": now,
            "source": str(source),
            "importance": float(importance),
            "memory_type": memory_type or "fact",
            "source_type": source_type,
            "scope": scope,
            "status": status or "active",
            "version": int(version),
            "source_agent": source_agent,
            "source_session": source_session,
            "source_run": source_run,
        }
        text = "---\n" + yaml.safe_dump(meta, allow_unicode=True, sort_keys=False) + "---\n" + str(body)
        target = self.path(kind, cleaned)
        _atomic_write(target, text)
        return Node(
            uri=self.uri(kind, cleaned),
            kind=kind,
            rel=cleaned,
            path=target,
            title=str(title),
            abstract=str(abstract),
            overview=str(overview),
            body=str(body),
            tags=tuple(tags),
            keywords=tuple(keywords),
            created=stamp,
            updated=now,
            source=str(source),
            importance=float(importance),
            title_key=slug(title, "node"),
            memory_type=memory_type or "fact",
            source_type=source_type,
            scope=scope,
            status=status or "active",
            version=int(version),
            source_agent=source_agent,
            source_session=source_session,
            source_run=source_run,
        )

    def read(self, uri: str) -> Optional[Node]:
        try:
            kind, rel = self.parse(uri)
        except ValueError:
            return None
        if self.agent is None and kind != "memories":
            return None
        target = self.path(kind, rel)
        if not target.is_file():
            return None
        canonical_kind = kind
        canonical_rel = rel
        return Store._read_path(target, self.uri(canonical_kind, canonical_rel), canonical_kind, canonical_rel)

    def read_rel(self, kind: str, rel: str) -> Optional[Node]:
        try:
            return self.read(self.uri(kind, rel))
        except ValueError:
            return None

    def exists(self, uri: str) -> bool:
        try:
            kind, rel = self.parse(uri)
            return self.path(kind, rel).exists()
        except ValueError:
            return False

    def delete(self, uri: str) -> bool:
        try:
            kind, rel = self.parse(uri)
            target = self.path(kind, rel)
        except ValueError:
            return False
        if not target.is_file():
            return False
        target.unlink()
        return True

    def is_dir(self, kind: str, rel: str = "") -> bool:
        try:
            return self.path(kind, rel).is_dir()
        except ValueError:
            return False

    def entries(self, kind: str, rel: str = "") -> list[tuple[str, bool]]:
        target = self.path(kind, rel)
        if target.is_file():
            return [(clean_rel(rel), False)]
        if not target.is_dir():
            return []
        items = []
        kind_root = self.path(kind)
        for child in sorted(target.iterdir(), key=lambda item: item.name.lower()):
            if child.name.startswith("."):
                continue
            items.append((str(child.relative_to(kind_root)).replace(os.sep, "/"), child.is_dir()))
        return items

    def write_journal(self, rel: str, payload: dict) -> bool:
        if self.agent is None:
            raise ValueError("原始轮次只能写入 Agent 交互命名空间")
        cleaned = clean_rel(rel)
        if not cleaned:
            raise ValueError("缺少记录路径")
        target = (self.base / "journal" / cleaned).resolve()
        root = (self.base / "journal").resolve()
        if target != root and not target.is_relative_to(root):
            raise ValueError("路径越界")
        if target.exists():
            return False
        text = json.dumps(redact_payload(payload), ensure_ascii=False, indent=2)
        _atomic_write(target, text)
        return True

    def read_journal(self, rel: str) -> Optional[dict]:
        if self.agent is None:
            return None
        cleaned = clean_rel(rel)
        target = (self.base / "journal" / cleaned).resolve()
        root = (self.base / "journal").resolve()
        if target != root and not target.is_relative_to(root):
            return None
        try:
            return json.loads(target.read_text(encoding="utf-8"))
        except Exception:
            return None
