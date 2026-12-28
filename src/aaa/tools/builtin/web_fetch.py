"""公开网页只读抓取工具：读取一手原文并清洗为紧凑文本。

不替代 `web_search`（搜索发现链接），专门承担 Deep Research 与文档核实中的
「抓取一手原文」职责：
- 仅允许 `http://` / `https://`，每次连接及重定向均校验证实为公网 IP（防 SSRF）；
- 受超时、原始字节上限与输出字符上限约束，防止大页面撑爆上下文；
- 响应 Agno `run_context.run_id` 协作式取消；
- 登记 `read_only=True` 元数据，使主会话 `on-request` 与委派子代理均可只读放行。
"""

from __future__ import annotations

import html
import ipaddress
import re
import socket
import urllib.parse
from typing import Optional

import httpx
from agno.run import RunContext
from agno.tools.function import Function

from ...boundary.policy import set_tool_meta
from ._sandbox_exec import CANCELLED_ERROR, cancel_check_for

DEFAULT_TIMEOUT_SECONDS = 20.0
DEFAULT_MAX_CHARS = 20_000
MAX_RAW_BYTES = 2 * 1024 * 1024  # 2 MiB 原始响应读取上限
MAX_REDIRECTS = 5
_USER_AGENT = "aaa-web-fetch/1.0 (+https://github.com/LMQH/aaa)"

_ALLOWED_SCHEMES = frozenset({"http", "https"})
_TEXT_MIME_PREFIXES = ("text/",)
_TEXT_MIME_EXACT = frozenset({
    "application/json",
    "application/xml",
    "application/xhtml+xml",
    "application/javascript",
    "application/x-javascript",
    "application/ld+json",
    "application/rss+xml",
    "application/atom+xml",
    "application/yaml",
    "application/x-yaml",
})

_IGNORED_BLOCK_RE = re.compile(
    r"<(script|style|noscript|svg|template)\b[^>]*>.*?(?:</\1\s*>|$)|<!--.*?(?:-->|$)",
    re.IGNORECASE | re.DOTALL,
)
_TITLE_RE = re.compile(r"<title\b[^>]*>(.*?)</title\s*>", re.IGNORECASE | re.DOTALL)
_BLOCK_TAG_RE = re.compile(
    r"</?(?:address|article|aside|blockquote|body|br|dd|div|dl|dt|fieldset|"
    r"figcaption|figure|footer|form|h[1-6]|head|header|hr|html|li|main|nav|"
    r"ol|p|pre|section|table|tbody|tfoot|thead|title|tr|ul)\b[^>]*>",
    re.IGNORECASE,
)
_CELL_TAG_RE = re.compile(r"</?(?:td|th)\b[^>]*>", re.IGNORECASE)
_ANY_TAG_RE = re.compile(r"</?[a-zA-Z!?][^>]*>")


def _is_public_ip(raw_ip: str) -> bool:
    """只允许全球可路由公网 IP，拒绝回环、私网、链路本地、保留与多播地址。"""
    try:
        ip = ipaddress.ip_address(raw_ip.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(ip.is_global)


def _validate_public_url(url: str) -> str:
    """校验 URL 协议与目标地址，阻断本机/内网/云元数据 SSRF 访问。"""
    cleaned = (url or "").strip()
    if not cleaned:
        raise ValueError("URL 不能为空")
    parsed = urllib.parse.urlparse(cleaned)
    scheme = (parsed.scheme or "").lower()
    if scheme not in _ALLOWED_SCHEMES:
        raise ValueError(f"仅支持 http/https 协议，不支持 {scheme or '未知协议'}")
    hostname = (parsed.hostname or "").strip()
    if not hostname:
        raise ValueError("URL 缺少有效主机名")
    lowered = hostname.lower().rstrip(".")
    if lowered in ("localhost", "localhost.localdomain") or lowered.endswith(".local"):
        raise ValueError(f"拒绝访问本机或局域网地址：{hostname}")

    # 字面量 IP 直接判断
    try:
        ipaddress.ip_address(lowered.split("%", 1)[0])
    except ValueError:
        pass
    else:
        if not _is_public_ip(lowered):
            raise ValueError(f"拒绝访问非公网 IP 地址：{hostname}")
        return cleaned

    port = parsed.port or (443 if scheme == "https" else 80)
    try:
        infos = socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ValueError(f"无法解析主机名 {hostname}：{exc}") from exc
    if not infos:
        raise ValueError(f"无法解析主机名：{hostname}")
    for _family, _socktype, _proto, _canon, sockaddr in infos:
        ip_text = str(sockaddr[0])
        if not _is_public_ip(ip_text):
            raise ValueError(f"拒绝访问解析到内网或保留地址的主机：{hostname}")
    return cleaned


def _extract_html_text(raw_html: str) -> tuple[str, str]:
    """从 HTML 提取 (title, 清洗后的纯文本正文)，跳过脚本/样式与注释。"""
    title_match = _TITLE_RE.search(raw_html)
    title = ""
    if title_match:
        title = " ".join(html.unescape(_ANY_TAG_RE.sub("", title_match.group(1))).split())

    cleaned = _IGNORED_BLOCK_RE.sub("", raw_html)
    cleaned = _TITLE_RE.sub("", cleaned)
    cleaned = _BLOCK_TAG_RE.sub("\n", cleaned)
    cleaned = _CELL_TAG_RE.sub(" | ", cleaned)
    cleaned = _ANY_TAG_RE.sub("", cleaned)
    cleaned = html.unescape(cleaned)

    lines: list[str] = []
    blank = False
    for raw_line in cleaned.splitlines():
        line = " ".join(raw_line.split())
        if not line:
            if lines and not blank:
                lines.append("")
                blank = True
            continue
        lines.append(line)
        blank = False
    return title, "\n".join(lines).strip()


def _is_supported_content_type(content_type: str) -> bool:
    mime = (content_type or "").split(";", 1)[0].strip().lower()
    if not mime:
        return True
    if any(mime.startswith(prefix) for prefix in _TEXT_MIME_PREFIXES):
        return True
    return mime in _TEXT_MIME_EXACT or mime.endswith("+json") or mime.endswith("+xml")


def _fetch_url(
    url: str,
    *,
    timeout: float,
    max_bytes: int = MAX_RAW_BYTES,
    cancel_check=None,
    client: Optional[httpx.Client] = None,
) -> tuple[str, str, bytes, bool]:
    """手动逐跳跟踪重定向并校验每一跳公网地址，返回 `(final_url, content_type, data, raw_truncated)`。"""
    current = _validate_public_url(url)
    owns_client = client is None
    active_client = client or httpx.Client(
        timeout=httpx.Timeout(read=timeout, connect=min(10.0, timeout), write=min(10.0, timeout), pool=10.0),
        follow_redirects=False,
        headers={
            "User-Agent": _USER_AGENT,
            "Accept": "text/html, text/markdown, text/plain, application/json;q=0.9, */*;q=0.1",
        },
    )
    try:
        for _ in range(MAX_REDIRECTS + 1):
            if cancel_check is not None and cancel_check():
                raise InterruptedError(CANCELLED_ERROR)
            with active_client.stream("GET", current) as response:
                if response.is_redirect:
                    location = response.headers.get("location")
                    if not location:
                        raise RuntimeError(f"HTTP {response.status_code} 缺少重定向目标")
                    next_url = urllib.parse.urljoin(str(response.url), location)
                    current = _validate_public_url(next_url)
                    continue
                if response.status_code >= 400:
                    raise RuntimeError(f"HTTP {response.status_code}")
                content_type = response.headers.get("content-type", "")
                if not _is_supported_content_type(content_type):
                    mime = content_type.split(";", 1)[0].strip() or "unknown"
                    raise ValueError(f"不支持读取非文本内容类型：{mime}")
                chunks: list[bytes] = []
                total = 0
                truncated = False
                for chunk in response.iter_bytes(chunk_size=16384):
                    if cancel_check is not None and cancel_check():
                        raise InterruptedError(CANCELLED_ERROR)
                    if not chunk:
                        continue
                    remaining = max_bytes - total
                    if len(chunk) > remaining:
                        if remaining > 0:
                            chunks.append(chunk[:remaining])
                        truncated = True
                        break
                    chunks.append(chunk)
                    total += len(chunk)
                return str(response.url), content_type, b"".join(chunks), truncated
        raise RuntimeError(f"重定向次数超过上限（{MAX_REDIRECTS}）")
    finally:
        if owns_client:
            active_client.close()


def _decode_body(raw: bytes, content_type: str) -> str:
    match = re.search(r"charset=([^\s;]+)", content_type or "", re.IGNORECASE)
    if match:
        encoding = match.group(1).strip("\"'")
        try:
            return raw.decode(encoding, errors="replace")
        except LookupError:
            pass
    return raw.decode("utf-8", errors="replace")


def build_web_fetch(
    *,
    enabled: bool = True,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    default_max_chars: int = DEFAULT_MAX_CHARS,
) -> Optional[Function]:
    """构造只读网页原文抓取工具；关闭时返回 None。"""
    if not enabled:
        return None
    timeout = max(1.0, float(timeout_seconds))
    hard_cap = max(500, int(default_max_chars))

    def web_fetch(
        url: str,
        max_chars: Optional[int] = None,
        run_context: Optional[RunContext] = None,
    ) -> str:
        """抓取公开 HTTP(S) 网页或文档原文并清洗为可读文本，用于核实一手信源。

        Args:
            url: 公开网页地址（仅支持 http:// 或 https://，禁止内网地址）。
            max_chars: 返回正文的最大字符数（默认取配置上限，最大不超过配置上限）。
        """
        cancel_check = cancel_check_for(run_context)
        if cancel_check is not None and cancel_check():
            return CANCELLED_ERROR
        limit = hard_cap if max_chars is None else max(200, min(int(max_chars), hard_cap))
        try:
            final_url, content_type, raw, raw_truncated = _fetch_url(
                url,
                timeout=timeout,
                cancel_check=cancel_check,
            )
            text = _decode_body(raw, content_type)
            mime = (content_type or "").split(";", 1)[0].strip().lower()
            title = ""
            if "html" in mime or text.lstrip()[:64].lower().startswith(("<!doctype html", "<html")):
                title, body = _extract_html_text(text)
            else:
                body = text.strip()
            total_chars = len(body)
            clipped = total_chars > limit
            if clipped:
                body = body[:limit].rstrip()
            header = [f"URL: {final_url}"]
            if title:
                header.append(f"Title: {title}")
            result = "\n".join(header) + "\n\n" + (body or "（页面无可读文本正文）")
            if clipped:
                result += f"\n\n[内容已截断，仅展示前 {limit} / 共 {total_chars} 字符]"
            elif raw_truncated:
                result += "\n\n[原始响应体超过字节上限，已截断读取]"
            return result
        except InterruptedError:
            return CANCELLED_ERROR
        except Exception as exc:
            detail = f"{type(exc).__name__}：{str(exc)[:200]}" if str(exc) else type(exc).__name__
            return f"Error: 网页抓取失败（{detail}）。"

    tool = Function.from_callable(web_fetch)
    tool.requires_confirmation = True
    set_tool_meta(tool, read_only=True)
    return tool
