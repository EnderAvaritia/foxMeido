"""config.py - Web 工具配置（全部来自环境变量 / .env，每次调用重新读取）。

配置项：
    CHAT_WEB_TOOLS_ENABLED   是否向 AI 对话提供 web 工具（默认 true）
    CHAT_WEB_FETCH_ENABLED   是否提供 web_fetch 工具（默认 true）
    CHAT_WEB_SEARCH_ENABLED  是否提供 web_search 工具（默认 true）
    SEARCH_PROVIDERS         搜索 provider 链，按顺序尝试，逗号/空格分隔：
                             tavily,bocha,searxng,duckduckgo（默认空 = 不启用搜索）
    SEARCH_TIMEOUT_SECONDS   单个 provider 请求超时秒数（默认 10）
    SEARCH_TOTAL_TIMEOUT_SECONDS 整条搜索链总超时秒数（默认 20）
    SEARCH_MAX_RESULTS       默认返回结果数，1-10（默认 5）
    SEARCH_CACHE_TTL_SECONDS 相同查询缓存秒数（默认 300，0 关闭）
    SEARCH_FAILURE_THRESHOLD 连续失败多少次后熔断该 provider（默认 3）
    SEARCH_COOLDOWN_SECONDS  熔断冷却秒数（默认 60）
    WEB_FETCH_TIMEOUT_SECONDS 单次抓取超时秒数（默认 15）
    WEB_FETCH_MAX_BYTES      单页最大下载字节数（默认 5 MiB）
    WEB_FETCH_MAX_CHARS      返回给模型的正文最大字符数（默认 3500，上限 3500）
    WEB_FETCH_MAX_REDIRECTS  最大重定向跳数（默认 4）
    WEB_FETCH_USER_AGENT     抓取用 User-Agent（可选）
    GITHUB_TOKEN             可选 GitHub Token（提高 API 速率限制）
    TAVILY_API_KEY / TAVILY_API_BASE
    BOCHA_API_KEY / BOCHA_API_BASE
    SEARXNG_BASE_URL / SEARXNG_LANGUAGE
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from nonebot.log import logger

from plugins.env_utils import _env_bool, _env_float, _env_int, _read_dotenv

# ToolRegistry 会把工具结果统一截断到 4000 字符，因此 web_fetch 正文默认更短。
MAX_FETCH_CHARS_LIMIT = 3500

KNOWN_SEARCH_PROVIDERS = ("tavily", "bocha", "searxng", "duckduckgo")

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)


@dataclass(frozen=True)
class WebConfig:
    """Web 工具配置快照。"""

    tools_enabled: bool = True
    fetch_enabled: bool = True
    search_enabled: bool = True

    search_providers: tuple[str, ...] = ()
    search_timeout_seconds: float = 10.0
    search_total_timeout_seconds: float = 20.0
    search_max_results: int = 5
    search_cache_ttl_seconds: int = 300
    search_failure_threshold: int = 3
    search_cooldown_seconds: int = 60

    fetch_timeout_seconds: float = 15.0
    fetch_max_bytes: int = 5 * 1024 * 1024
    fetch_max_chars: int = MAX_FETCH_CHARS_LIMIT
    fetch_max_redirects: int = 4
    user_agent: str = DEFAULT_USER_AGENT
    github_token: str = ""

    tavily_api_key: str = ""
    tavily_api_base: str = "https://api.tavily.com"
    bocha_api_key: str = ""
    bocha_api_base: str = "https://api.bocha.cn"
    searxng_base_url: str = ""
    searxng_language: str = "zh-CN"


def _parse_providers(raw: str) -> tuple[str, ...]:
    """解析 provider 列表：小写、去重、忽略未知名称并告警。"""
    providers: list[str] = []
    for token in re.split(r"[,;\s]+", (raw or "").strip().lower()):
        if not token:
            continue
        if token not in KNOWN_SEARCH_PROVIDERS:
            logger.warning(
                "SEARCH_PROVIDERS 包含未知搜索 provider {!r}，已忽略（支持：{}）",
                token,
                ", ".join(KNOWN_SEARCH_PROVIDERS),
            )
            continue
        if token not in providers:
            providers.append(token)
    return tuple(providers)


def get_web_config() -> WebConfig:
    """每次调用时从环境变量 / .env 读取 Web 工具配置。"""
    return WebConfig(
        tools_enabled=_env_bool("CHAT_WEB_TOOLS_ENABLED", "true"),
        fetch_enabled=_env_bool("CHAT_WEB_FETCH_ENABLED", "true"),
        search_enabled=_env_bool("CHAT_WEB_SEARCH_ENABLED", "true"),
        search_providers=_parse_providers(_read_dotenv("SEARCH_PROVIDERS")),
        search_timeout_seconds=_env_float(
            "SEARCH_TIMEOUT_SECONDS", 10.0, minimum=1.0, maximum=60.0
        ),
        search_total_timeout_seconds=_env_float(
            "SEARCH_TOTAL_TIMEOUT_SECONDS", 20.0, minimum=1.0, maximum=120.0
        ),
        search_max_results=_env_int(
            "SEARCH_MAX_RESULTS", 5, minimum=1, maximum=10
        ),
        search_cache_ttl_seconds=_env_int(
            "SEARCH_CACHE_TTL_SECONDS", 300, minimum=0, maximum=86400
        ),
        search_failure_threshold=_env_int(
            "SEARCH_FAILURE_THRESHOLD", 3, minimum=1, maximum=10
        ),
        search_cooldown_seconds=_env_int(
            "SEARCH_COOLDOWN_SECONDS", 60, minimum=0, maximum=3600
        ),
        fetch_timeout_seconds=_env_float(
            "WEB_FETCH_TIMEOUT_SECONDS", 15.0, minimum=1.0, maximum=60.0
        ),
        fetch_max_bytes=_env_int(
            "WEB_FETCH_MAX_BYTES",
            5 * 1024 * 1024,
            minimum=1024,
            maximum=20 * 1024 * 1024,
        ),
        fetch_max_chars=_env_int(
            "WEB_FETCH_MAX_CHARS",
            MAX_FETCH_CHARS_LIMIT,
            minimum=500,
            maximum=MAX_FETCH_CHARS_LIMIT,
        ),
        fetch_max_redirects=_env_int(
            "WEB_FETCH_MAX_REDIRECTS", 4, minimum=0, maximum=10
        ),
        user_agent=(
            _read_dotenv("WEB_FETCH_USER_AGENT").strip() or DEFAULT_USER_AGENT
        ),
        github_token=_read_dotenv("GITHUB_TOKEN").strip(),
        tavily_api_key=_read_dotenv("TAVILY_API_KEY").strip(),
        tavily_api_base=(
            _read_dotenv("TAVILY_API_BASE").strip() or "https://api.tavily.com"
        ).rstrip("/"),
        bocha_api_key=_read_dotenv("BOCHA_API_KEY").strip(),
        bocha_api_base=(
            _read_dotenv("BOCHA_API_BASE").strip() or "https://api.bocha.cn"
        ).rstrip("/"),
        searxng_base_url=_read_dotenv("SEARXNG_BASE_URL").strip().rstrip("/"),
        searxng_language=(
            _read_dotenv("SEARXNG_LANGUAGE").strip() or "zh-CN"
        ),
    )
