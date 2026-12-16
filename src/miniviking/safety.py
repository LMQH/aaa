"""记忆写入前的敏感信息清理、用户禁记指令与屏蔽词表。"""

from __future__ import annotations

import re
import threading
from pathlib import Path

_SECRET_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
    re.compile(r"\b(?:sk|rk|pk)-[A-Za-z0-9_-]{16,}\b"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{10,}\b", re.I),
    re.compile(
        r"(?i)\b(api[_-]?key|access[_-]?token|secret|password|passwd|token)\b"
        r"\s*[:=]\s*[\"']?[^\s\"']{6,}[\"']?"
    ),
)

_FORGET_PHRASES = (
    "不要记住", "别记住", "不要保存", "别保存", "不要记录", "别记录",
    "不要写入记忆", "忘记这个", "忘掉这个", "don't remember", "do not remember",
    "forget this",
)


def redact_secrets(text: object) -> str:
    value = str(text or "")
    for pattern in _SECRET_PATTERNS:
        if pattern.groups:
            value = pattern.sub(lambda match: f"{match.group(1)}=[REDACTED]", value)
        else:
            value = pattern.sub("[REDACTED]", value)
    return value


def redact_payload(value):
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, list):
        return [redact_payload(item) for item in value]
    if isinstance(value, dict):
        return {key: redact_payload(item) for key, item in value.items()}
    return value


def has_forget_directive(text: object) -> bool:
    value = str(text or "").casefold()
    return any(phrase.casefold() in value for phrase in _FORGET_PHRASES)


class BlockList:
    """用户显式禁止进入记忆的词/短语（每行一条，忽略大小写）。"""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()

    def list(self) -> list[str]:
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return []
        return [line.strip() for line in lines if line.strip()]

    def add(self, term: str) -> list[str]:
        text = str(term or "").strip()
        if not text:
            raise ValueError("禁记内容不能为空")
        with self._lock:
            terms = self.list()
            if text not in terms:
                terms.append(text)
            self._save(terms)
        return terms

    def remove(self, term: str) -> list[str]:
        text = str(term or "").strip()
        with self._lock:
            terms = [item for item in self.list() if item != text]
            self._save(terms)
        return terms

    def contains(self, text: object) -> bool:
        value = str(text or "").casefold()
        if not value:
            return False
        return any(term.casefold() in value for term in self.list())

    def matches(self, *texts: object) -> bool:
        return any(self.contains(text) for text in texts)

    def _save(self, terms: list[str]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(".tmp")
        temp.write_text("\n".join(terms) + ("\n" if terms else ""), encoding="utf-8")
        try:
            temp.chmod(0o600)
        except OSError:
            pass
        temp.replace(self.path)
