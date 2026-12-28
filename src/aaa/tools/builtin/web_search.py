"""统一网页搜索入口：网络调用交给 Agno 的公开工具方法。

各服务的返回形状不同，这里只按源码里已写明的字段收敛为
标题、链接和摘要；没有在 Agno 源码中固定返回结构的服务不接入。
"""

import json
import os
import urllib.error
import urllib.request
from typing import Any, Callable, Dict

from agno.tools.function import Function

from ...boundary.policy import set_tool_meta

# DeepSeek 的搜索接口：Agno 没有对应工具包，直接按官方文档调用。
DEEPSEEK_SEARCH_URL = "https://api.deepseek.com/v1/tools/search"
DEEPSEEK_TIMEOUT_SECONDS = 30
DEEPSEEK_MAX_QUERY_CHARS = 128
# 单次结果与摘要上限：与文件、命令类工具的预算口径一致，避免一次检索塞满上下文。
RESULTS_LIMIT = 10
SNIPPET_LIMIT = 500


def _deepseek(query: str) -> str:
    if len(query) > DEEPSEEK_MAX_QUERY_CHARS:
        raise RuntimeError(f"搜索词超过 {DEEPSEEK_MAX_QUERY_CHARS} 字符")
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    if not key:
        raise RuntimeError("未设置 DEEPSEEK_API_KEY")
    request = urllib.request.Request(
        DEEPSEEK_SEARCH_URL,
        data=json.dumps({"query": query, "count": 10, "need_content": False}).encode("utf-8"),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=DEEPSEEK_TIMEOUT_SECONDS) as response:
            return response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            message = json.loads(body)["error"]["message"]
        except (ValueError, KeyError, TypeError):
            message = body
        raise RuntimeError(f"HTTP {exc.code}：{str(message)[:200]}") from exc


def _keenable(query: str) -> str:
    from agno.tools.keenable import KeenableTools

    return KeenableTools(format="json").web_search(query)


def _baidu(query: str) -> str:
    from agno.tools.baidusearch import BaiduSearchTools

    return BaiduSearchTools().baidu_search(query)


def _exa(query: str) -> str:
    from agno.tools.exa import ExaTools

    return ExaTools(text=True, text_length_limit=SNIPPET_LIMIT).search_exa(query)


def _tavily(query: str) -> str:
    from agno.tools.tavily import TavilyTools

    return TavilyTools(include_answer=False, enable_extract=False, format="json").web_search_using_tavily(query)


def _serply(query: str) -> str:
    from agno.tools.serply import SerplyTools

    return SerplyTools().search_web(query)


def _searchapi(query: str) -> str:
    from agno.tools.searchapi import SearchApiTools

    return SearchApiTools().search_google(query)


def _sofya(query: str) -> str:
    from agno.tools.sofya import SofyaTools

    return SofyaTools(format="json", include_answer=False).search_web(query)


def _perplexity(query: str) -> str:
    from agno.tools.perplexity import PerplexitySearch

    return PerplexitySearch().search(query)


def _parallel(query: str) -> str:
    from agno.tools.parallel import ParallelTools

    return ParallelTools(enable_extract=False).parallel_search(objective=query)


def _valyu(query: str) -> str:
    from agno.tools.valyu import ValyuTools

    return ValyuTools(enable_academic_search=False, enable_paper_search=False).search_web(query)


def _oxylabs(query: str) -> str:
    from agno.tools.oxylabs import OxylabsTools

    return OxylabsTools().search_google(query)


_CALLS: Dict[str, Callable[[str], str]] = {
    "keenable": _keenable,
    "baidu": _baidu,
    "exa": _exa,
    "tavily": _tavily,
    "serply": _serply,
    "searchapi": _searchapi,
    "sofya": _sofya,
    "perplexity": _perplexity,
    "parallel": _parallel,
    "valyu": _valyu,
    "oxylabs": _oxylabs,
    "deepseek": _deepseek,
}

# (结果列表所在路径, 链接字段, 标题字段, 摘要字段候选)
_SHAPES: Dict[str, tuple] = {
    "keenable": (("results",), "url", "title", ("content",)),
    "baidu": ((), "url", "title", ("abstract",)),
    "exa": ((), "url", "title", ("text",)),
    "tavily": (("results",), "url", "title", ("content",)),
    "serply": (("results",), "link", "title", ("description",)),
    "searchapi": (("organic_results",), "link", "title", ("snippet",)),
    "sofya": (("results",), "url", "title", ("content",)),
    "perplexity": ((), "url", "title", ("snippet",)),
    "parallel": (("results",), "url", "title", ("excerpts",)),
    "valyu": ((), "url", "title", ("content", "description")),
    "oxylabs": (("results",), "url", "title", ("description",)),
    "deepseek": (("results",), "url", "title", ("snippet", "summary")),
}

AUTH_HINTS = {
    "baidu": "",
    "keenable": "",
    "exa": "EXA_API_KEY",
    "tavily": "TAVILY_API_KEY",
    "serply": "SERPLY_API_KEY",
    "searchapi": "SEARCHAPI_API_KEY",
    "sofya": "SOFYA_API_KEY",
    "perplexity": "PERPLEXITY_API_KEY",
    "parallel": "PARALLEL_API_KEY",
    "valyu": "VALYU_API_KEY",
    "oxylabs": "OXYLABS_USERNAME 与 OXYLABS_PASSWORD",
    "deepseek": "DEEPSEEK_API_KEY",
}

PROVIDERS = tuple(_CALLS)


def _snippet(item: Dict[str, Any], keys: tuple) -> str:
    for key in keys:
        value = item.get(key)
        if isinstance(value, list):
            value = "\n".join(str(part) for part in value if isinstance(part, str))
        if value:
            return str(value)
    return ""


def _normalize(provider: str, raw: str) -> str:
    path, url_key, title_key, snippet_keys = _SHAPES[provider]
    text = raw.strip() if isinstance(raw, str) else ""
    # Agno 客户端把服务端故障与零命中都作为普通字符串返回，不是 JSON。
    if text.startswith("Error"):
        raise RuntimeError(text[:200])
    if text.startswith("No results found"):
        return "[]"
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return f"Error: {provider} 网页搜索返回了无法解析的内容。"
    if isinstance(data, dict) and data.get("error"):
        return f"Error: {provider} 网页搜索失败：{str(data['error'])[:200]}"
    for key in path:
        data = data.get(key, {}) if isinstance(data, dict) else {}
    if not isinstance(data, list):
        return f"Error: {provider} 网页搜索返回了意外的结果结构。"
    results = []
    for item in data[:RESULTS_LIMIT]:
        if not isinstance(item, dict) or not item.get(url_key):
            continue
        snippet = _snippet(item, snippet_keys)
        if len(snippet) > SNIPPET_LIMIT:
            snippet = snippet[: SNIPPET_LIMIT - 1].rstrip() + "…"
        results.append({"title": item.get(title_key) or "", "url": item[url_key], "snippet": snippet})
    return json.dumps(results, ensure_ascii=False)


def build_web_search(provider: str) -> Function | None:
    if provider == "off":
        return None
    if provider not in _CALLS:
        raise ValueError(f"未知网页搜索服务：{provider}")

    def web_search(query: str) -> str:
        """搜索公开网页，返回标题、链接和摘要；不读取网页全文。"""
        try:
            text = str(query).strip()
            if not text:
                return "Error: 搜索词不能为空。"
            return _normalize(provider, _CALLS[provider](text))
        except Exception as exc:
            detail = f"{type(exc).__name__}：{str(exc)[:160]}" if str(exc) else type(exc).__name__
            hint = AUTH_HINTS[provider]
            # 只有鉴权类失败才提示密钥；配额、长度、网络错误不能指向密钥。
            auth = any(marker in detail for marker in ("401", "403", "API_KEY", "api key", "未设置", "Unauthorized"))
            return (f"Error: {provider} 网页搜索失败（{detail}）"
                    f"{'；请检查 ' + hint if auth and hint else ''}。")

    tool = Function.from_callable(web_search)
    tool.requires_confirmation = True
    set_tool_meta(tool, read_only=True)
    return tool
