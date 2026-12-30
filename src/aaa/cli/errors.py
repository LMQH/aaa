"""错误标识与界面文案。

标识不另造码表：运行错误沿用 Agno 事件的 `error_type` / `error_id`，其余错误用
Python 异常类名。这里只做取值、转发、终端呈现清洗与中文呈现；标识本身保持诊断用途，
不承诺跨 Agno 版本稳定。
"""

import html
import re
from typing import Optional, Tuple

from .render import sanitize


def safe_text(text: str) -> str:
    """展示前移除终端指令与常见凭据，保留多行结构。"""
    text = re.sub(r"[\u202a-\u202e\u2066-\u2069]", "", sanitize(text))
    text = re.sub(r"(?i)(https?://)[^/\s@]+@", r"\1***@", text)
    text = re.sub(r"(?i)([?&](?:api[_-]?)?key=)[^&\s\"'#;]+", r"\1***", text)
    text = re.sub(r"(?i)\b(?:sk-[\w-]{6,}|AIza[\w-]{12,}|gh[pousr]_[\w-]+|xox[baprs]-[\w-]+)", "***", text)
    return re.sub(
        r"""(?ix)((?:bearer|basic)\s+|(?:[\w-]*(?:api[_-]?key|password|token|secret)|authorization)["']?\s*
            (?:[:=]\s*|\s+)(?:(?:bearer|basic)\s+)?["']?)[^\s"',;&}]+""", r"\1***", text,
    )


# 已知标识的中文结论；未登记的标识走调用方给的回退文案。
# Agno 3.1.12 的流式事件只带 error_type，限流与上下文超限会退化为
# model_provider_error（细分只写在异常的 error_id，不进事件），因此这里不给
# 它们单独的结论，避免按不可达的标识呈现。
_LABELS = {
    "model_authentication_error": "密钥无效或无权访问，请用 /provide 检查密钥。",
    "model_provider_error": "上游渠道错误",
    "ConfigError": "配置错误",
    "MemoryEngineError": "记忆引擎错误",
    "KnowledgeEngineError": "知识库引擎错误",
    "AnimationError": "启动动画错误",
}

_HTML_SUMMARY_LIMIT = 240
_MAX_TEXT_LEN = 400
_HTML_SUFFIX = "（上游返回 HTML 错误页，详见日志）"
_TRUNCATE_SUFFIX = "…（详见日志）"
_GENERIC_HTML_TITLES = frozenset({"error", "错误"})

_HTML_PREFIX_RE = re.compile(r"^(?:<!doctype\s+html\b|<html(?:\s|>|/|$))", re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"<html(?:\s[^>]*)?>", re.IGNORECASE)
_HTML_SECTION_TAG_RE = re.compile(r"<(?:body|head)(?:\s[^>]*)?>", re.IGNORECASE)
_HTML_START_RE = re.compile(r"<!doctype\s+html\b|<html(?:\s|>|/|$)", re.IGNORECASE)
_HTML_END_RE = re.compile(r"</html\s*>", re.IGNORECASE)
_IGNORED_BLOCK_RE = re.compile(
    r"<(script|style)\b[^>]*>.*?(?:</\1\s*>|$)|<!--.*?(?:-->|$)",
    re.IGNORECASE | re.DOTALL,
)
_PRE_RE = re.compile(r"<pre\b[^>]*>(.*?)</pre\s*>", re.IGNORECASE | re.DOTALL)
_H1_RE = re.compile(r"<h1\b[^>]*>(.*?)</h1\s*>", re.IGNORECASE | re.DOTALL)
_TITLE_RE = re.compile(r"<title\b[^>]*>(.*?)</title\s*>", re.IGNORECASE | re.DOTALL)
_HEAD_RE = re.compile(r"<head\b[^>]*>.*?</head\s*>", re.IGNORECASE | re.DOTALL)
_BODY_RE = re.compile(r"<body\b[^>]*>(.*?)(?:</body\s*>|$)", re.IGNORECASE | re.DOTALL)
_BLOCK_TAG_RE = re.compile(
    r"</?(?:address|article|aside|blockquote|body|br|dd|div|dl|dt|fieldset|"
    r"figcaption|figure|footer|form|h[1-6]|head|header|hr|html|li|main|nav|"
    r"noscript|ol|p|pre|section|table|tbody|tfoot|thead|title|tr|ul)\b[^>]*>",
    re.IGNORECASE,
)
_CELL_TAG_RE = re.compile(r"</?(?:td|th)\b[^>]*>", re.IGNORECASE)
_ANY_TAG_RE = re.compile(r"</?[a-zA-Z!?][^>]*>")


def _collapse_spaces(text: str) -> str:
    return " ".join(text.split())


def _truncate_line(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def _looks_like_html(text: str) -> bool:
    """识别上游返回的 HTML 错误页（含带 HTTP 前缀包裹的情况）。"""
    stripped = text.lstrip()
    if _HTML_PREFIX_RE.match(stripped):
        return True
    return bool(_HTML_TAG_RE.search(text) and _HTML_SECTION_TAG_RE.search(text))


def _slice_html(text: str) -> str:
    start = _HTML_START_RE.search(text)
    if not start:
        return text
    chunk = text[start.start() :]
    ends = list(_HTML_END_RE.finditer(chunk))
    if ends:
        chunk = chunk[: ends[-1].end()]
    return chunk


def _strip_tags_preserve_lines(fragment: str) -> str:
    text = _BLOCK_TAG_RE.sub("\n", fragment)
    text = _CELL_TAG_RE.sub(" ", text)
    text = _ANY_TAG_RE.sub("", text)
    return html.unescape(text)


def _extract_html_summary(text: str) -> str:
    """按 <pre> -> <h1> -> 非泛泛 <title> -> 首个正文行提取 HTML 错误页摘要。"""
    cleaned = _IGNORED_BLOCK_RE.sub("", _slice_html(text))

    for pattern in (_PRE_RE, _H1_RE):
        for match in pattern.finditer(cleaned):
            candidate = _collapse_spaces(_strip_tags_preserve_lines(match.group(1)))
            if candidate:
                return _truncate_line(candidate, _HTML_SUMMARY_LIMIT)

    for match in _TITLE_RE.finditer(cleaned):
        candidate = _collapse_spaces(_strip_tags_preserve_lines(match.group(1)))
        if candidate and candidate.lower() not in _GENERIC_HTML_TITLES:
            return _truncate_line(candidate, _HTML_SUMMARY_LIMIT)

    body_match = _BODY_RE.search(cleaned)
    fallback_source = body_match.group(1) if body_match else _HEAD_RE.sub("", cleaned)
    fallback_source = _TITLE_RE.sub("", fallback_source)
    for line in _strip_tags_preserve_lines(fallback_source).splitlines():
        candidate = _collapse_spaces(line)
        if candidate:
            return _truncate_line(candidate, _HTML_SUMMARY_LIMIT)

    return "HTTP 错误"


def _clean_error_text(text: str) -> str:
    """清洗上游错误原文：HTML 提取摘要，超长或多行报错压缩并封顶，短单行原样保留。"""
    if _looks_like_html(text):
        return f"{_extract_html_summary(text)}{_HTML_SUFFIX}"
    if len(text) <= _MAX_TEXT_LEN and len(text.splitlines()) <= 1:
        return text
    compact = _collapse_spaces(text)
    if len(compact) <= _MAX_TEXT_LEN:
        return compact
    head = compact[: _MAX_TEXT_LEN - len(_TRUNCATE_SUFFIX)].rstrip()
    return f"{head}{_TRUNCATE_SUFFIX}"


def identify_event(event) -> Tuple[Optional[str], Optional[str]]:
    """Agno 运行错误事件的两个标识；缺失为 None。"""
    error_type = getattr(event, "error_type", None)
    error_id = getattr(event, "error_id", None)
    return error_type if error_type else None, error_id if error_id else None


def identify_exc(exc: BaseException) -> Tuple[Optional[str], Optional[str]]:
    """异常的两个标识：Agno 异常用 `.type` / `.error_id`，其余用类名。"""
    slug = getattr(exc, "type", None)
    error_type = slug if isinstance(slug, str) and slug else type(exc).__name__
    error_id = getattr(exc, "error_id", None)
    return error_type, error_id if isinstance(error_id, str) and error_id else None


def display_message(
    message: Optional[str],
    error_type: Optional[str],
    error_id: Optional[str] = None,
    fallback: str = "运行失败",
) -> str:
    """界面上的一行：中文结论 +（需要时）上游原话。"""
    key = error_id or error_type
    label = _LABELS.get(key) or _LABELS.get(error_type) or fallback
    text = (message or "").strip()
    if error_type != "ConfigError":
        cause = f"{error_type} {key} {text}".lower()
        if "model_authentication_error" in cause or re.search(r"\b401\b|invalid[_ ]api[_ ]key", cause):
            return _LABELS["model_authentication_error"]
        if re.search(r"\b402\b|quota|insufficient[_ ](?:balance|credit)|余额不足|配额", cause):
            return "余额或配额不足，请到模型平台查看可用额度。"
        if re.search(r"\b429\b|rate[_ ]limit|too many requests", cause):
            return "请求太频繁，请稍后重试。"
        if re.search(r"connection|connecterror|timeout|timed out|network|unreachable|dns error|网络不可达", cause):
            return "无法连接模型平台，请检查网络连接。"
    if not text:
        return label
    return f"{label}：{safe_text(_clean_error_text(safe_text(text)))}"
