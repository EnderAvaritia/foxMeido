"""search.py - 可插拔网页搜索（Tavily / Bocha / SearXNG / DuckDuckGo）。

对外提供 ``search_web`` / ``search_configured`` / ``reset_search_state``，
内部通过 ``SearchChain`` 依次尝试已配置的 provider，并带缓存与熔断。
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
from bs4 import BeautifulSoup
from nonebot.log import logger

from plugins.env_utils import get_httpx_proxy
from plugins.net_utils import is_public_url

from .config import WebConfig, get_web_config

_MAX_RESULTS_LIMIT = 10
_CACHE_MAX_ENTRIES = 128
_DDG_URL = "https://html.duckduckgo.com/html/"
_DDG_HEADERS_ACCEPT = (
    "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"
)


@dataclass(frozen=True)
class SearchResult:
    """单条搜索结果。"""

    title: str
    url: str
    snippet: str = ""
    date: str = ""
    site_name: str = ""


@dataclass(frozen=True)
class SearchResponse:
    """一次搜索的整体结果。"""

    status: str  # "ok" | "empty" | "unavailable"
    query: str
    results: tuple[SearchResult, ...] = ()
    provider: str = ""
    error: str = ""


def _text(value: Any) -> str:
    """安全转换为去除首尾空白的字符串。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    return str(value).strip()


def _finalize_results(raw: list[SearchResult], count: int) -> list[SearchResult]:
    """过滤非法/重复结果并限制条数。"""
    cleaned: list[SearchResult] = []
    seen: set[str] = set()
    for item in raw:
        if len(cleaned) >= count:
            break
        title = _text(item.title)
        url = _text(item.url)
        if not title or not url:
            continue
        if not is_public_url(url):
            continue
        if url in seen:
            continue
        seen.add(url)
        cleaned.append(
            SearchResult(
                title=title,
                url=url,
                snippet=_text(item.snippet),
                date=_text(item.date),
                site_name=_text(item.site_name),
            )
        )
    return cleaned


def _make_client(config: WebConfig) -> httpx.AsyncClient:
    """按配置创建 httpx 客户端，仅在配置了代理时传 proxy。"""
    kwargs: dict[str, Any] = {"timeout": config.search_timeout_seconds}
    proxy = get_httpx_proxy()
    if proxy:
        kwargs["proxy"] = proxy
    return httpx.AsyncClient(**kwargs)


class SearchProvider:
    """搜索 provider 基类。"""

    name: str = ""

    def __init__(self, config: WebConfig) -> None:
        self.config = config

    def available(self) -> bool:
        """是否已配置可用。"""
        return True

    async def search(self, query: str, count: int) -> list[SearchResult]:
        raise NotImplementedError


class TavilyProvider(SearchProvider):
    """Tavily Search API。"""

    name = "tavily"

    def available(self) -> bool:
        return bool(self.config.tavily_api_key)

    async def search(self, query: str, count: int) -> list[SearchResult]:
        base = self.config.tavily_api_base.rstrip("/")
        url = f"{base}/search"
        headers = {
            "Authorization": f"Bearer {self.config.tavily_api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "query": query,
            "max_results": count,
            "search_depth": "basic",
        }
        async with _make_client(self.config) as client:
            response = await client.post(url, headers=headers, json=payload)
            response.raise_for_status()
            data = response.json()

        items = data.get("results") if isinstance(data, dict) else None
        raw: list[SearchResult] = []
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, dict):
                    continue
                raw.append(
                    SearchResult(
                        title=_text(item.get("title")),
                        url=_text(item.get("url")),
                        snippet=_text(item.get("content")),
                        date=_text(item.get("published_date")),
                        site_name="",
                    )
                )
        return _finalize_results(raw, count)


class BochaProvider(SearchProvider):
    """博查 Web Search API。"""

    name = "bocha"

    def available(self) -> bool:
        return bool(self.config.bocha_api_key)

    async def search(self, query: str, count: int) -> list[SearchResult]:
        base = self.config.bocha_api_base.rstrip("/")
        if base.endswith("/v1"):
            url = f"{base}/web-search"
        else:
            url = f"{base}/v1/web-search"
        headers = {
            "Authorization": f"Bearer {self.config.bocha_api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "query": query,
            "count": count,
            "summary": True,
            "freshness": "noLimit",
        }
        async with _make_client(self.config) as client:
            response = await client.post(url, headers=headers, json=payload)
            response.raise_for_status()
            data = response.json()

        if isinstance(data, dict) and "code" in data:
            code = data.get("code")
            if code not in (200, "200"):
                msg = data.get("msg") or data.get("message") or ""
                raise RuntimeError(f"bocha 返回错误码 {code}: {msg}")

        pages = data.get("data") if isinstance(data, dict) else None
        web_pages = pages.get("webPages") if isinstance(pages, dict) else None
        items = web_pages.get("value") if isinstance(web_pages, dict) else None

        raw: list[SearchResult] = []
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, dict):
                    continue
                snippet = _text(item.get("summary")) or _text(item.get("snippet"))
                raw.append(
                    SearchResult(
                        title=_text(item.get("name")),
                        url=_text(item.get("url")),
                        snippet=snippet,
                        date=_text(item.get("datePublished")),
                        site_name=_text(item.get("siteName")),
                    )
                )
        return _finalize_results(raw, count)


class SearxngProvider(SearchProvider):
    """自建 SearXNG JSON 搜索。"""

    name = "searxng"

    def available(self) -> bool:
        return bool(self.config.searxng_base_url)

    async def search(self, query: str, count: int) -> list[SearchResult]:
        base = self.config.searxng_base_url.rstrip("/")
        url = base if base.endswith("/search") else f"{base}/search"
        params = {
            "q": query,
            "format": "json",
            "language": self.config.searxng_language,
        }
        async with _make_client(self.config) as client:
            response = await client.get(url, params=params)
            if response.status_code == 403:
                raise RuntimeError(
                    "SearXNG 未开启 JSON 输出"
                    "（settings.yml search.formats 需包含 json）"
                )
            response.raise_for_status()
            data = response.json()

        items = data.get("results") if isinstance(data, dict) else None
        raw: list[SearchResult] = []
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, dict):
                    continue
                date = item.get("publishedDate")
                if not date:
                    date = item.get("published_date")
                raw.append(
                    SearchResult(
                        title=_text(item.get("title")),
                        url=_text(item.get("url")),
                        snippet=_text(item.get("content")),
                        date=_text(date),
                        site_name=_text(item.get("engine")),
                    )
                )
        return _finalize_results(raw, count)


def _unwrap_ddg_url(href: str) -> str:
    """还原 DuckDuckGo 跳转链接中的真实目标 URL。"""
    value = (href or "").strip().replace("&amp;", "&")
    if not value:
        return ""
    if value.startswith("//"):
        value = f"https:{value}"
    parsed = urlsplit(value)
    host = (parsed.hostname or "").lower()
    if host.endswith("duckduckgo.com") and parsed.path.startswith("/l/"):
        targets = parse_qs(parsed.query).get("uddg")
        if targets and targets[0]:
            return targets[0]
    return value


class DuckDuckGoProvider(SearchProvider):
    """DuckDuckGo HTML 端点（无需 API Key）。"""

    name = "duckduckgo"

    def available(self) -> bool:
        return True

    async def search(self, query: str, count: int) -> list[SearchResult]:
        headers = {
            "User-Agent": self.config.user_agent,
            "Accept": _DDG_HEADERS_ACCEPT,
        }
        async with _make_client(self.config) as client:
            response = await client.post(
                _DDG_URL,
                data={"q": query},
                headers=headers,
            )
            body = response.text or ""
            if response.status_code == 202 or "anomaly" in body.lower():
                raise RuntimeError("DuckDuckGo 返回验证码/风控页面")
            response.raise_for_status()

        soup = BeautifulSoup(body, "lxml")
        raw: list[SearchResult] = []
        for node in soup.select(".result"):
            classes = node.get("class") or []
            if any("result--ad" in cls for cls in classes):
                continue
            link = node.select_one("a.result__a")
            if link is None:
                continue
            href = _unwrap_ddg_url(str(link.get("href") or ""))
            title = link.get_text(" ", strip=True)
            snippet_node = node.select_one(".result__snippet")
            snippet = (
                snippet_node.get_text(" ", strip=True) if snippet_node else ""
            )
            url_node = node.select_one(".result__url")
            site_name = url_node.get_text(" ", strip=True) if url_node else ""
            raw.append(
                SearchResult(
                    title=title,
                    url=href,
                    snippet=snippet,
                    site_name=site_name,
                )
            )
            if len(_finalize_results(raw, count)) >= count:
                break
        return _finalize_results(raw, count)


_PROVIDER_CLASSES: dict[str, type[SearchProvider]] = {
    "tavily": TavilyProvider,
    "bocha": BochaProvider,
    "searxng": SearxngProvider,
    "duckduckgo": DuckDuckGoProvider,
}


def build_providers(config: WebConfig | None = None) -> list[SearchProvider]:
    """按配置顺序构建可用的搜索 provider 列表。"""
    cfg = config or get_web_config()
    providers: list[SearchProvider] = []
    seen: set[str] = set()
    for raw_name in cfg.search_providers:
        key = (raw_name or "").strip().lower()
        if not key or key in seen:
            continue
        cls = _PROVIDER_CLASSES.get(key)
        if cls is None:
            continue
        seen.add(key)
        provider = cls(cfg)
        if provider.available():
            providers.append(provider)
    return providers


class SearchChain:
    """按顺序尝试 provider，带缓存、总超时与逐 provider 熔断。"""

    def __init__(
        self,
        providers: list[SearchProvider],
        config: WebConfig,
        *,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.providers = list(providers)
        self.config = config
        self._clock = clock or time.monotonic
        self._cache: OrderedDict[tuple[str, int], tuple[float, SearchResponse]] = (
            OrderedDict()
        )
        self._failures: dict[str, int] = {}
        self._cooldown_until: dict[str, float] = {}

    def reset(self) -> None:
        """清空缓存与熔断状态。"""
        self._cache.clear()
        self._failures.clear()
        self._cooldown_until.clear()

    def _normalize_count(self, count: int) -> int:
        try:
            value = int(count)
        except (TypeError, ValueError):
            value = 0
        if value <= 0:
            value = int(self.config.search_max_results)
        return max(1, min(_MAX_RESULTS_LIMIT, value))

    def _cache_get(self, query: str, count: int) -> SearchResponse | None:
        ttl = self.config.search_cache_ttl_seconds
        if ttl <= 0:
            return None
        key = (query, count)
        entry = self._cache.get(key)
        if entry is None:
            return None
        timestamp, response = entry
        if self._clock() - timestamp < ttl:
            return response
        self._cache.pop(key, None)
        return None

    def _cache_put(self, query: str, count: int, response: SearchResponse) -> None:
        if self.config.search_cache_ttl_seconds <= 0:
            return
        if response.status not in ("ok", "empty"):
            return
        key = (query, count)
        if key not in self._cache and len(self._cache) >= _CACHE_MAX_ENTRIES:
            self._cache.popitem(last=False)
        self._cache[key] = (self._clock(), response)

    def _record_failure(self, name: str) -> None:
        failures = self._failures.get(name, 0) + 1
        threshold = max(1, int(self.config.search_failure_threshold))
        cooldown = self.config.search_cooldown_seconds
        if failures >= threshold and cooldown > 0:
            self._cooldown_until[name] = self._clock() + cooldown
            self._failures[name] = 0
        else:
            self._failures[name] = failures

    def _record_success(self, name: str) -> None:
        self._failures[name] = 0
        self._cooldown_until.pop(name, None)

    async def search(self, query: str, count: int) -> SearchResponse:
        clean_query = query.strip() if isinstance(query, str) else ""
        if not clean_query:
            return SearchResponse(
                status="unavailable",
                query="",
                error="搜索关键词为空",
            )

        limit = self._normalize_count(count)
        cached = self._cache_get(clean_query, limit)
        if cached is not None:
            return cached

        available = [p for p in self.providers if p.available()]
        if not available:
            return SearchResponse(
                status="unavailable",
                query=clean_query,
                error="未配置可用的搜索服务（SEARCH_PROVIDERS）",
            )

        errors: list[str] = []
        last_empty_provider = ""
        any_success = False
        deadline = self._clock() + self.config.search_total_timeout_seconds

        for provider in available:
            name = provider.name
            now = self._clock()
            if now < self._cooldown_until.get(name, 0.0):
                errors.append(f"{name}: 熔断中")
                continue
            remaining = deadline - now
            if remaining <= 0:
                errors.append(f"{name}: 搜索总超时")
                break
            per_timeout = min(self.config.search_timeout_seconds, remaining)
            try:
                results = await asyncio.wait_for(
                    provider.search(clean_query, limit),
                    timeout=per_timeout,
                )
            except Exception as exc:  # noqa: BLE001 - 任一 provider 失败都继续降级
                short = f"{type(exc).__name__}: {str(exc)[:120]}"
                errors.append(f"{name}: {short}")
                logger.warning("搜索 provider {} 失败: {}", name, short)
                self._record_failure(name)
                continue

            self._record_success(name)
            any_success = True
            if results:
                response = SearchResponse(
                    status="ok",
                    query=clean_query,
                    results=tuple(results[:limit]),
                    provider=name,
                )
                self._cache_put(clean_query, limit, response)
                return response
            last_empty_provider = name

        if any_success and last_empty_provider:
            response = SearchResponse(
                status="empty",
                query=clean_query,
                provider=last_empty_provider,
            )
            self._cache_put(clean_query, limit, response)
            return response

        return SearchResponse(
            status="unavailable",
            query=clean_query,
            error="; ".join(errors)[:400],
        )


def search_configured(config: WebConfig | None = None) -> bool:
    """搜索功能是否可用（开关打开且至少配置了一个可用 provider）。"""
    cfg = config or get_web_config()
    if not cfg.search_enabled:
        return False
    return bool(build_providers(cfg))


_chain: SearchChain | None = None
_chain_signature: tuple[Any, ...] | None = None


def _key_digest(value: str) -> str:
    """对密钥做短摘要，仅用于判断配置是否变化，不保存明文。"""
    if not value:
        return ""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def _config_signature(config: WebConfig) -> tuple[Any, ...]:
    """用于判断是否需要重建搜索链的配置签名（不含明文 key）。"""
    return (
        tuple(config.search_providers),
        float(config.search_timeout_seconds),
        float(config.search_total_timeout_seconds),
        int(config.search_max_results),
        int(config.search_cache_ttl_seconds),
        int(config.search_failure_threshold),
        int(config.search_cooldown_seconds),
        _key_digest(config.tavily_api_key),
        _key_digest(config.bocha_api_key),
        config.tavily_api_base,
        config.bocha_api_base,
        config.searxng_base_url,
        config.searxng_language,
        config.user_agent,
    )


async def search_web(query: str, count: int | None = None) -> SearchResponse:
    """执行网页搜索；配置变化时自动重建搜索链。"""
    global _chain, _chain_signature

    config = get_web_config()
    if not config.search_enabled:
        clean_query = query.strip() if isinstance(query, str) else ""
        return SearchResponse(
            status="unavailable",
            query=clean_query,
            error="搜索功能未启用",
        )
    if count is None:
        count = config.search_max_results

    signature = _config_signature(config)
    if _chain is None or _chain_signature != signature:
        _chain = SearchChain(build_providers(config), config)
        _chain_signature = signature
    return await _chain.search(query, count)


def reset_search_state() -> None:
    """清空模块级搜索链与缓存（测试或重载配置时使用）。"""
    global _chain, _chain_signature
    if _chain is not None:
        _chain.reset()
    _chain = None
    _chain_signature = None
