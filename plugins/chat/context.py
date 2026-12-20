"""context.py - 提取 AI 对话的引用消息与图片上下文。"""

from __future__ import annotations

import asyncio
import base64
import re
from typing import Any

import httpx
from nonebot.log import logger

from plugins.env_utils import get_httpx_proxy
from plugins.net_utils import is_safe_public_url_async

_MAX_QUOTED_CHARS = 1000
_TEXT_URL_RE = re.compile(r"https?://[^\s<>\"'，。！？；：、）】》]+", re.IGNORECASE)
_URL_TRAILING_CHARS = ".,;:!?)]}>\"'*`"
_ALLOWED_IMAGE_TYPES = {
    "image/jpeg",
    "image/jpg",
    "image/png",
    "image/gif",
    "image/webp",
}


def _iter_segments(value: Any) -> list[Any]:
    """把事件/消息/引用对象统一展开为消息段列表。"""
    if value is None:
        return []
    if isinstance(value, dict):
        segments = value.get("segments")
        if isinstance(segments, list):
            return segments
        return [value]
    if isinstance(value, (str, bytes)):
        return []

    message = getattr(value, "message", None)
    if message is not None and message is not value and not isinstance(message, (str, bytes)):
        return _iter_segments(message)

    segments = getattr(value, "segments", None)
    if isinstance(segments, list):
        return segments
    try:
        return list(value)
    except TypeError:
        return []


def _segment_parts(segment: Any) -> tuple[str, dict[str, Any]]:
    if isinstance(segment, dict):
        seg_type = str(segment.get("type") or "")
        data = segment.get("data")
        return seg_type, data if isinstance(data, dict) else {}
    seg_type = str(getattr(segment, "type", "") or "")
    data = getattr(segment, "data", None)
    return seg_type, data if isinstance(data, dict) else {}


def _segments_to_text(segments: list[Any]) -> str:
    parts: list[str] = []
    for segment in segments:
        seg_type, data = _segment_parts(segment)
        if seg_type == "text":
            parts.append(str(data.get("text") or ""))
        elif seg_type == "markdown":
            parts.append(str(data.get("content") or data.get("text") or ""))
        elif seg_type in ("image", "mface"):
            parts.append("[图片]")
        elif seg_type == "face":
            parts.append("[表情]")
        elif seg_type == "record":
            parts.append("[语音]")
        elif seg_type == "video":
            parts.append("[视频]")
        elif seg_type == "file":
            name = data.get("name") or data.get("file_name") or ""
            parts.append(f"[文件:{name}]" if name else "[文件]")
        elif seg_type in ("mention", "at"):
            target = data.get("user_id") or data.get("qq")
            if target:
                parts.append(f"@{target}")
    return "".join(parts).strip()


def _reply_sender_name(reply: Any) -> str:
    if isinstance(reply, dict):
        for key in ("sender_name", "nickname", "sender"):
            value = reply.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return ""
    sender = getattr(reply, "sender", None)
    candidates = [
        getattr(sender, "nickname", None) if sender is not None else None,
        getattr(sender, "card", None) if sender is not None else None,
        getattr(reply, "sender_name", None),
        getattr(reply, "nickname", None),
    ]
    for candidate in candidates:
        if candidate:
            return str(candidate).strip()
    sender_id = getattr(reply, "sender_id", None)
    return str(sender_id) if sender_id is not None else ""


def _reply_from_event(event: Any) -> Any:
    reply = getattr(event, "reply", None)
    if reply is not None:
        return reply
    for segment in _iter_segments(getattr(event, "original_message", None)):
        seg_type, data = _segment_parts(segment)
        if seg_type == "reply" and data.get("segments"):
            return data
    return None


def extract_quoted_text(event: Any) -> str:
    """提取被引用消息的文本摘要；取不到时返回空字符串。"""
    reply = _reply_from_event(event)
    if reply is None:
        return ""
    segments = _iter_segments(reply)
    text = _segments_to_text(segments)
    if not text:
        getter = getattr(reply, "get_plaintext", None)
        if callable(getter):
            try:
                text = str(getter() or "").strip()
            except Exception:  # noqa: BLE001 - 引用内容解析失败按无引用处理
                text = ""
    if not text:
        return ""
    sender = _reply_sender_name(reply)
    if sender:
        text = f"{sender}: {text}"
    if len(text) > _MAX_QUOTED_CHARS:
        text = text[:_MAX_QUOTED_CHARS] + "…"
    return text


def extract_text_urls(text: str, *, limit: int = 4) -> list[str]:
    """提取文本中的 http(s) 链接（去重保序，去掉常见尾随标点）。"""
    if not text:
        return []
    urls: list[str] = []
    for match in _TEXT_URL_RE.finditer(text):
        url = match.group(0).rstrip(_URL_TRAILING_CHARS)
        if not url:
            continue
        if url not in urls:
            urls.append(url)
        if len(urls) >= max(1, limit):
            break
    return urls


def _image_urls_from_segments(segments: list[Any]) -> list[str]:
    urls: list[str] = []
    for segment in segments:
        seg_type, data = _segment_parts(segment)
        if seg_type not in ("image", "mface"):
            continue
        for key in ("temp_url", "url", "file"):
            value = data.get(key)
            if isinstance(value, str) and value.strip().startswith(("http://", "https://")):
                urls.append(value.strip())
                break
    return urls


def extract_image_urls(event: Any) -> list[str]:
    """提取当前消息及引用消息中的图片 URL（去重保序）。"""
    urls: list[str] = []
    for segment in _iter_segments(getattr(event, "original_message", None)):
        seg_type, _ = _segment_parts(segment)
        if seg_type == "reply":
            continue
        urls.extend(_image_urls_from_segments([segment]))

    reply = _reply_from_event(event)
    if reply is not None:
        urls.extend(_image_urls_from_segments(_iter_segments(reply)))

    deduped: list[str] = []
    for url in urls:
        if url not in deduped:
            deduped.append(url)
    return deduped


def _image_client_kwargs(timeout: float) -> dict[str, Any]:
    client_kwargs: dict[str, Any] = {
        "timeout": timeout,
        "follow_redirects": False,
    }
    proxy = get_httpx_proxy()
    if proxy:
        client_kwargs["proxy"] = proxy
        client_kwargs["verify"] = False
    return client_kwargs


async def _fetch_image_bytes(
    client: httpx.AsyncClient,
    url: str,
    max_bytes: int,
    *,
    require_content_type: bool = False,
) -> tuple[bytes, str] | None:
    if not await is_safe_public_url_async(url):
        logger.warning("跳过不安全的图片地址")
        return None
    try:
        async with client.stream("GET", url) as response:
            if not 200 <= response.status_code < 300:
                return None
            content_type = (
                response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            )
            if require_content_type:
                if content_type not in _ALLOWED_IMAGE_TYPES:
                    return None
            elif content_type:
                if not content_type.startswith("image/"):
                    return None
                if content_type not in _ALLOWED_IMAGE_TYPES:
                    return None
            chunks: list[bytes] = []
            total = 0
            async for chunk in response.aiter_bytes():
                total += len(chunk)
                if total > max_bytes:
                    return None
                chunks.append(chunk)
        content = b"".join(chunks)
        if not content:
            return None
        return content, content_type or "image/jpeg"
    except Exception as exc:  # noqa: BLE001 - 单张图片下载失败不影响对话
        logger.warning("下载 AI 图片失败: {}: {}", type(exc).__name__, exc)
        return None


async def _download_image_data_url(
    client: httpx.AsyncClient,
    url: str,
    max_bytes: int,
) -> str | None:
    fetched = await _fetch_image_bytes(client, url, max_bytes)
    if fetched is None:
        return None
    content, mime = fetched
    encoded = base64.b64encode(content).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def image_bytes_to_data_urls(images: list[tuple[bytes, str]]) -> list[str]:
    """把已下载的 (bytes, mime) 图片转换为多模态 data URL。"""
    return [
        f"data:{mime};base64,{base64.b64encode(content).decode('ascii')}"
        for content, mime in images
    ]


async def load_image_data_urls(
    urls: list[str],
    *,
    max_images: int = 2,
    max_bytes: int = 5 * 1024 * 1024,
    timeout: float = 15.0,
) -> list[str]:
    """安全下载图片并转换为 OpenAI 多模态可用的 data URL。"""
    selected = list(urls)[: max(1, max_images)]
    if not selected:
        return []

    async with httpx.AsyncClient(**_image_client_kwargs(timeout)) as client:
        results = await asyncio.gather(
            *[
                _download_image_data_url(client, url, max_bytes)
                for url in selected
            ],
            return_exceptions=True,
        )
    return [item for item in results if isinstance(item, str) and item]


async def load_image_link_bytes(
    urls: list[str],
    *,
    max_images: int = 2,
    max_bytes: int = 5 * 1024 * 1024,
    timeout: float = 15.0,
) -> list[tuple[bytes, str]]:
    """安全下载文本中的图片链接；仅接受明确返回图片 Content-Type 的响应。"""
    selected = list(urls)[: max(1, max_images)]
    if not selected:
        return []

    async with httpx.AsyncClient(**_image_client_kwargs(timeout)) as client:
        results = await asyncio.gather(
            *[
                _fetch_image_bytes(
                    client, url, max_bytes, require_content_type=True
                )
                for url in selected
            ],
            return_exceptions=True,
        )
    return [item for item in results if isinstance(item, tuple)]


def build_user_content(
    speaker: str,
    question: str,
    *,
    quoted_text: str = "",
    image_data_urls: list[str] | None = None,
) -> tuple[str | list[dict[str, Any]], str]:
    """返回 (发送给模型的内容, 写入历史的纯文本)。"""
    base = f"{speaker}: {question}" if speaker else question
    if quoted_text:
        plain = f"[引用消息]\n{quoted_text}\n\n[当前问题]\n{base}"
    else:
        plain = base
    image_data_urls = image_data_urls or []
    if not image_data_urls:
        return plain, plain

    text_with_images = f"{plain}\n[附带 {len(image_data_urls)} 张图片]"
    content: list[dict[str, Any]] = [{"type": "text", "text": text_with_images}]
    content.extend(
        {"type": "image_url", "image_url": {"url": url}} for url in image_data_urls
    )
    return content, text_with_images
