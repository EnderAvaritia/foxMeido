"""fetch.py - 公网网页抓取与 GitHub 仓库/文件读取。

提供：
    parse_github_target(value) -> GitHubTarget | None
    fetch_url(url, *, config=None) -> FetchResult
    extract_text_from_html(html) -> (title, text)

所有网络请求都经过 SSRF 校验，并限制下载大小、重定向次数与返回字符数。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from urllib.parse import unquote, urljoin, urlsplit

import httpx
from bs4 import BeautifulSoup

from plugins.env_utils import get_httpx_proxy
from plugins.net_utils import is_safe_public_url_async

from .config import WebConfig, get_web_config

_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_TRAILING_PUNCTUATION = ".,;:!?)]}>，。；：！？）】》"
_MAX_URL_LENGTH = 2048

_OWNER_REPO_SEG_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_GITHUB_SHORT_RE = re.compile(
    r"^github:([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/?$", re.IGNORECASE
)
_BARE_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_CHARSET_RE = re.compile(r"charset\s*=\s*[\"']?([^;\"'\s]+)", re.IGNORECASE)
_HTML_SNIFF_RE = re.compile(r"<(?:!doctype\s+html|html)\b", re.IGNORECASE)
_BLANK_LINES_RE = re.compile(r"\n{3,}")

_GITHUB_API_BASE = "https://api.github.com"
_GITHUB_RAW_BASE = "https://raw.githubusercontent.com"
_GITHUB_WEB_BASE = "https://github.com"

_STRIPPED_HTML_TAGS = (
    "script",
    "style",
    "noscript",
    "template",
    "svg",
    "iframe",
    "nav",
    "footer",
    "header",
    "aside",
    "form",
    "button",
)

_INVALID_URL_MESSAGE = "仅支持公网可访问的 http/https 链接"


@dataclass(frozen=True)
class GitHubTarget:
    """解析后的 GitHub 目标。"""

    owner: str
    repo: str
    ref: str = ""
    path: str = ""


@dataclass(frozen=True)
class FetchResult:
    """抓取结果。status 为 ok 或 error。"""

    status: str
    url: str
    title: str = ""
    content: str = ""
    content_type: str = ""
    truncated: bool = False
    error: str = ""


@dataclass(frozen=True)
class _RawResponse:
    """内部网络响应快照。"""

    status: int
    final_url: str
    content_type: str
    charset: str
    body: bytes
    truncated: bool


class _FetchFailure(Exception):
    """内部可预期失败，携带面向用户的中文错误信息。"""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


def _error(url: str, message: str) -> FetchResult:
    return FetchResult(status="error", url=url, error=message)


def _clean_url(value: str) -> str:
    """去掉首尾空白以及聊天中常见的尾部标点。"""
    if not isinstance(value, str):
        return ""
    cleaned = value.strip()
    while cleaned and cleaned[-1] in _TRAILING_PUNCTUATION:
        cleaned = cleaned[:-1]
    return cleaned.strip()


def _valid_repo_segment(segment: str) -> bool:
    if segment in (".", ".."):
        return False
    return bool(_OWNER_REPO_SEG_RE.fullmatch(segment))


def parse_github_target(value: str) -> GitHubTarget | None:
    """解析 GitHub 仓库/文件引用，无法识别时返回 None。"""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None

    short_match = _GITHUB_SHORT_RE.fullmatch(text)
    if short_match:
        owner, repo = short_match.group(1), short_match.group(2)
        if not (_valid_repo_segment(owner) and _valid_repo_segment(repo)):
            return None
        return GitHubTarget(owner=owner, repo=repo)

    try:
        parsed = urlsplit(text)
    except ValueError:
        return None

    if parsed.scheme.lower() not in ("http", "https"):
        return None

    host = (parsed.hostname or "").lower()
    segments = [seg for seg in parsed.path.split("/") if seg]
    if len(segments) < 2:
        return None

    owner = segments[0]
    repo = segments[1]
    if repo.lower().endswith(".git"):
        repo = repo[:-4]
    if not (_valid_repo_segment(owner) and _valid_repo_segment(repo)):
        return None

    if host in ("github.com", "www.github.com"):
        if len(segments) == 2:
            return GitHubTarget(owner=owner, repo=repo)
        if len(segments) >= 5 and segments[2] == "blob":
            ref = unquote(segments[3])
            path = unquote("/".join(segments[4:]))
            if not ref or not path:
                return None
            return GitHubTarget(owner=owner, repo=repo, ref=ref, path=path)
        return None

    if host == "raw.githubusercontent.com":
        if len(segments) < 4:
            return None
        ref = unquote(segments[2])
        path = unquote("/".join(segments[3:]))
        if not ref or not path:
            return None
        return GitHubTarget(owner=owner, repo=repo, ref=ref, path=path)

    return None


def extract_text_from_html(html: str) -> tuple[str, str]:
    """从 HTML 中提取标题和正文文本。"""
    soup = BeautifulSoup(html or "", "lxml")

    title = ""
    if soup.title is not None:
        title = soup.title.get_text(" ", strip=True)

    for tag in soup(_STRIPPED_HTML_TAGS):
        tag.decompose()

    container = None
    for selector in ("article", "main"):
        node = soup.find(selector)
        if node is not None and len(node.get_text(" ", strip=True)) >= 200:
            container = node
            break
    if container is None:
        container = soup.body if soup.body is not None else soup

    text = container.get_text("\n", strip=True)
    text = _BLANK_LINES_RE.sub("\n\n", text)
    return title, text.strip()


def _is_valid_http_url(url: str) -> bool:
    if not isinstance(url, str):
        return False
    if not url or len(url) > _MAX_URL_LENGTH:
        return False
    try:
        parsed = urlsplit(url)
        # 触发端口解析，拒绝非法端口
        _ = parsed.port
    except ValueError:
        return False
    if parsed.scheme.lower() not in ("http", "https"):
        return False
    if not parsed.hostname:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    return True


def _extract_charset(content_type: str) -> str:
    match = _CHARSET_RE.search(content_type or "")
    return match.group(1) if match else ""


def _decode_bytes(data: bytes, charset: str = "") -> str:
    candidates: list[str] = []
    if charset:
        candidates.append(charset)
    for fallback in ("utf-8", "gb18030"):
        if fallback not in [item.lower() for item in candidates]:
            candidates.append(fallback)
    for encoding in candidates:
        try:
            return data.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", errors="replace")


def _is_text_content_type(content_type: str) -> bool:
    media_type = (content_type or "").split(";", 1)[0].strip().lower()
    if not media_type:
        return True
    if media_type.startswith("text/"):
        return True
    if media_type in {
        "application/json",
        "application/xml",
        "application/xhtml+xml",
        "application/rss+xml",
        "application/atom+xml",
    }:
        return True
    return any(token in media_type for token in ("json", "xml", "markdown"))


def _is_html_content_type(content_type: str) -> bool:
    media_type = (content_type or "").split(";", 1)[0].strip().lower()
    return "html" in media_type


def _looks_like_html(text: str) -> bool:
    return bool(_HTML_SNIFF_RE.search((text or "")[:4096]))


def _get_header(headers, name: str) -> str:
    """从 httpx.Headers 或普通 dict 中按大小写无关方式读取头部。"""
    if headers is None:
        return ""
    target = name.lower()
    if hasattr(headers, "items"):
        for key, value in headers.items():
            if str(key).lower() == target:
                return "" if value is None else str(value)
    getter = getattr(headers, "get", None)
    if callable(getter):
        value = getter(target)
        if value is not None:
            return str(value)
    return ""


def _normalize_blank_lines(text: str) -> str:
    return _BLANK_LINES_RE.sub("\n\n", text or "")


def _truncate_chars(text: str, max_chars: int) -> tuple[str, bool]:
    limit = max(0, int(max_chars))
    if len(text) > limit:
        return text[:limit], True
    return text, False


def _new_client(config: WebConfig) -> httpx.AsyncClient:
    kwargs: dict = {
        "timeout": config.fetch_timeout_seconds,
        "follow_redirects": False,
    }
    proxy = get_httpx_proxy()
    if proxy:
        kwargs["proxy"] = proxy
    return httpx.AsyncClient(**kwargs)


async def _request(
    client: httpx.AsyncClient,
    start_url: str,
    headers: dict[str, str],
    config: WebConfig,
    *,
    check_safety: bool,
) -> _RawResponse:
    """执行 GET，手动跟随重定向并按上限读取响应体。"""
    current_url = start_url
    redirects = 0

    while True:
        async with client.stream("GET", current_url, headers=headers) as response:
            status = response.status_code
            response_headers = getattr(response, "headers", None)
            location = _get_header(response_headers, "location")

            if status in _REDIRECT_STATUSES:
                if not location:
                    raise _FetchFailure(f"HTTP {status}")
                if redirects >= config.fetch_max_redirects:
                    raise _FetchFailure("重定向次数过多")
                next_url = urljoin(current_url, location)
                if not _is_valid_http_url(next_url):
                    raise _FetchFailure("重定向地址不安全")
                if check_safety and not await is_safe_public_url_async(next_url):
                    raise _FetchFailure("重定向地址不安全")
                current_url = next_url
                redirects += 1
                continue

            content_type = _get_header(response_headers, "content-type")
            charset = _extract_charset(content_type)
            max_bytes = max(0, int(config.fetch_max_bytes))
            chunks: list[bytes] = []
            total = 0
            truncated = False

            async for chunk in response.aiter_bytes():
                if not chunk:
                    continue
                if total >= max_bytes:
                    truncated = True
                    break
                remaining = max_bytes - total
                if len(chunk) > remaining:
                    chunks.append(chunk[:remaining])
                    total += remaining
                    truncated = True
                    break
                chunks.append(chunk)
                total += len(chunk)

            return _RawResponse(
                status=status,
                final_url=current_url,
                content_type=content_type,
                charset=charset,
                body=b"".join(chunks),
                truncated=truncated,
            )


async def _fetch_generic(url: str, config: WebConfig) -> FetchResult:
    headers = {
        "User-Agent": config.user_agent,
        "Accept": (
            "text/html,application/xhtml+xml,application/json,"
            "text/plain;q=0.9,*/*;q=0.1"
        ),
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }

    async with _new_client(config) as client:
        raw = await _request(
            client, url, headers, config, check_safety=True
        )

    if raw.status >= 400:
        return _error(url, f"HTTP {raw.status}")
    if not _is_text_content_type(raw.content_type):
        return _error(
            url,
            f"该链接不是可读取的文本页面（Content-Type: {raw.content_type or 'unknown'}）",
        )

    text = _decode_bytes(raw.body, raw.charset)
    title = ""
    if _is_html_content_type(raw.content_type) or _looks_like_html(text):
        title, text = extract_text_from_html(text)
    else:
        text = text.strip()

    content = _normalize_blank_lines(text).strip()
    content, char_truncated = _truncate_chars(content, config.fetch_max_chars)
    return FetchResult(
        status="ok",
        url=raw.final_url,
        title=title,
        content=content,
        content_type=raw.content_type,
        truncated=raw.truncated or char_truncated,
    )


def _github_headers(config: WebConfig, accept: str) -> dict[str, str]:
    headers = {
        "User-Agent": config.user_agent,
        "Accept": accept,
    }
    if config.github_token:
        headers["Authorization"] = f"Bearer {config.github_token}"
    return headers


async def _fetch_github_repo(target: GitHubTarget, config: WebConfig) -> FetchResult:
    owner, repo = target.owner, target.repo
    repo_url = f"{_GITHUB_WEB_BASE}/{owner}/{repo}"

    async with _new_client(config) as client:
        repo_response = await _request(
            client,
            f"{_GITHUB_API_BASE}/repos/{owner}/{repo}",
            _github_headers(config, "application/vnd.github+json"),
            config,
            check_safety=False,
        )

        if repo_response.status == 404:
            return _error(repo_url, "GitHub 仓库不存在或不可访问")
        if repo_response.status == 403:
            body_text = _decode_bytes(repo_response.body, repo_response.charset)
            if "rate limit" in body_text.lower():
                return _error(repo_url, "GitHub API 速率限制")
            return _error(repo_url, "GitHub API 请求失败（HTTP 403）")
        if repo_response.status >= 400:
            return _error(
                repo_url,
                f"GitHub API 请求失败（HTTP {repo_response.status}）",
            )

        try:
            metadata = json.loads(
                _decode_bytes(repo_response.body, repo_response.charset)
            )
        except (ValueError, TypeError):
            return _error(repo_url, "GitHub API 返回无法解析")
        if not isinstance(metadata, dict):
            return _error(repo_url, "GitHub API 返回无法解析")

        readme_text = ""
        readme_truncated = False
        readme_response = await _request(
            client,
            f"{_GITHUB_API_BASE}/repos/{owner}/{repo}/readme",
            _github_headers(config, "application/vnd.github.raw"),
            config,
            check_safety=False,
        )
        if readme_response.status == 200:
            readme_text = _decode_bytes(
                readme_response.body, readme_response.charset
            ).strip()
            readme_truncated = readme_response.truncated

    lines: list[str] = [f"仓库: {owner}/{repo}"]
    description = metadata.get("description")
    if description:
        lines.append(f"描述: {description}")
    language = metadata.get("language")
    if language:
        lines.append(f"语言: {language}")
    stars = metadata.get("stargazers_count")
    if stars is not None:
        lines.append(f"Star: {stars}")
    default_branch = metadata.get("default_branch")
    if default_branch:
        lines.append(f"默认分支: {default_branch}")
    updated_at = metadata.get("pushed_at") or metadata.get("updated_at")
    if updated_at:
        lines.append(f"更新时间: {updated_at}")
    html_url = metadata.get("html_url") or repo_url
    lines.append(f"链接: {html_url}")

    content = "\n".join(lines)
    if readme_text:
        content += f"\n\n# README\n{readme_text}"
    content = _normalize_blank_lines(content)
    content, char_truncated = _truncate_chars(content, config.fetch_max_chars)

    return FetchResult(
        status="ok",
        url=repo_url,
        title=f"{owner}/{repo}",
        content=content,
        content_type="text/markdown",
        truncated=repo_response.truncated or readme_truncated or char_truncated,
    )


async def _fetch_github_file(target: GitHubTarget, config: WebConfig) -> FetchResult:
    owner, repo = target.owner, target.repo
    raw_url = (
        f"{_GITHUB_RAW_BASE}/{owner}/{repo}/{target.ref}/{target.path}"
    )
    headers = {
        "User-Agent": config.user_agent,
        "Accept": "*/*",
    }

    async with _new_client(config) as client:
        response = await _request(
            client, raw_url, headers, config, check_safety=False
        )

    if response.status == 404:
        return _error(raw_url, "GitHub 文件不存在或不可访问")
    if response.status >= 400:
        return _error(raw_url, f"GitHub 请求失败（HTTP {response.status}）")

    text = _decode_bytes(response.body, response.charset).strip()
    content = _normalize_blank_lines(text).strip()
    content, char_truncated = _truncate_chars(content, config.fetch_max_chars)
    return FetchResult(
        status="ok",
        url=raw_url,
        title=f"{owner}/{repo}/{target.path}",
        content=content,
        content_type=response.content_type or "text/plain",
        truncated=response.truncated or char_truncated,
    )


async def _fetch_github(target: GitHubTarget, config: WebConfig) -> FetchResult:
    if target.ref and target.path:
        return await _fetch_github_file(target, config)
    return await _fetch_github_repo(target, config)


async def fetch_url(url: str, *, config: WebConfig | None = None) -> FetchResult:
    """抓取公网网页或 GitHub 仓库/文件，永不抛出异常。"""
    cfg = config or get_web_config()
    cleaned = _clean_url(url)

    target = parse_github_target(cleaned)
    if target is None and _BARE_REPO_RE.fullmatch(cleaned):
        target = parse_github_target(f"github:{cleaned}")

    try:
        if target is not None:
            return await _fetch_github(target, cfg)
        if not _is_valid_http_url(cleaned):
            return _error(cleaned, _INVALID_URL_MESSAGE)
        if not await is_safe_public_url_async(cleaned):
            return _error(cleaned, _INVALID_URL_MESSAGE)
        return await _fetch_generic(cleaned, cfg)
    except _FetchFailure as exc:
        return _error(cleaned, exc.message)
    except httpx.TimeoutException:
        return _error(cleaned, "请求超时")
    except httpx.HTTPError as exc:
        return _error(cleaned, f"请求失败（{type(exc).__name__}）")
    except Exception as exc:  # noqa: BLE001 - 对外必须返回错误结果
        return _error(cleaned, f"抓取失败（{type(exc).__name__}）")
