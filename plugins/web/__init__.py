"""plugins.web - AI 对话可用的本地网页抓取与可插拔搜索工具。"""

from __future__ import annotations

from .config import WebConfig, get_web_config
from .fetch import FetchResult, fetch_url
from .intent import WebIntent, detect_web_intent
from .search import (
    SearchResponse,
    SearchResult,
    reset_search_state,
    search_configured,
    search_web,
)

__all__ = [
    "WebConfig",
    "get_web_config",
    "FetchResult",
    "fetch_url",
    "WebIntent",
    "detect_web_intent",
    "SearchResponse",
    "SearchResult",
    "search_web",
    "search_configured",
    "reset_search_state",
]
