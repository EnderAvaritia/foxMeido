"""history_images.py - 恢复历史消息中的图片（引用回复 / 近期追问 / 归档图片）。

参考 HyperBot 的做法：
- 引用回复：从适配器 Reply、归档原始消息段或平台回源拿到原消息图片段，
  下载后作为当前轮的多模态图片输入；
- 未引用追问：当前消息没有图片且文本像是在指代刚才的图片时，找回同一
  发送者近期（默认 5 分钟内）最近一条带图片的归档消息；
- 归档工具：按 message_id 读取指定历史消息的图片。

链接优先使用消息段里的临时地址，失败时通过平台接口（Milky
``get_resource_temp_url`` / OneBot ``get_msg``、``get_image``）刷新后重试。
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from nonebot.log import logger

from plugins.protocol.media import (
    fetch_message_segments,
    image_segment_urls,
    image_segments,
    refresh_image_segment_urls,
    reply_segments,
)

from .context import fetch_image_data_url

RECENT_MEDIA_LOOKBACK_SECONDS = 5 * 60
RECENT_MEDIA_MESSAGE_LIMIT = 20

# 近期媒体追问意图判断（不调用模型，低延迟）。
# 单字“图”排除“图书馆”，避免无关词误触发；更宽泛的动词与指代组合
# 由 _MEDIA_ACTION_RE + _MEDIA_REFERENCE_RE 负责，例如
# “翻译一下图上的字”“评价一下刚才那张照片”“我发的那个你看到了吗”。
_RECENT_MEDIA_QUERY_RE = re.compile(
    r"(?:"
    r"分析|解析|识别|描述|形容|解读|辨认|总结|读取|提取|处理|解释|"
    r"看看|看下|看一下|瞧|瞅|"
    r"看.{0,8}(?:图(?!书)|图片|照片|相片|截图|画面)|"
    r"(?:这|那|这个|那个|上面(?:的)?)(?:张|个|幅)?(?:图(?!书)|图片|照片|相片|截图|画面)|"
    r"(?:刚才|刚刚|刚|上一条|前面|之前).{0,10}(?:图(?!书)|图片|照片|相片|截图|画面|那个|这个|那张|这张)|"
    r"(?:我|刚才|刚刚|刚|上一条).{0,8}(?:发|拍|传)的?(?:那张|这张|那个|这个|图(?!书)|图片|照片|相片|截图|画面)|"
    r"(?:图(?!书)|图片|照片|相片|截图|画面)(?:里|中|上|内容|是什么|是啥|有什么|有啥|怎么样|如何|好看|写了什么|写的什么|画了什么)|"
    r"上面.{0,10}(?:什么|啥|谁|哪|多少|写了|画的|文字|内容)|"
    r"里面.{0,6}(?:什么|啥|谁|哪|多少|写了|画的|文字|内容)|"
    r"这个文件|那个文件|上面的|刚才的|刚刚的|上一条|"
    r"(?:这个|那个|这张|那张|它)(?:呢|怎么样|如何|咋样)|"
    r"这(?:是|张|个)?(?:什么|啥)|那(?:是|张|个)?(?:什么|啥)|"
    r"\b(?:image|images|photo|photos|picture|pictures|screenshot|screenshots|attached)\b|"
    r"analy[sz]e|summari[sz]e|extract|describe|identify|recogni[sz]e|"
    r"read\s+(?:it|this)|take\s+a\s+look|what(?:'s|\s+is)\s+(?:in|on)\b"
    r")",
    re.IGNORECASE,
)

# 宽泛视觉动作 + 图片/近期指代组合，覆盖“翻译/评价/说说/介绍/找/读/看”等。
_MEDIA_ACTION_RE = re.compile(
    r"(?:"
    r"看(?:看|下|一下|一眼|图|这|那|它|上面|刚才|发的|拍的|见|得见|清|懂)|"
    r"瞧|瞅|"
    r"读(?:一下|读|图|这|那|上面|它)|"
    r"认(?:一下|一认|出|识)|"
    r"描述|形容|分析|解析|识别|解读|解释|总结|概括|提取|读取|处理|"
    r"翻译|评价|点评|说说|讲讲|介绍|说明|判断|猜|理解|检查|观察|欣赏|辨认|对比|比较|"
    r"找(?:一下|找|图|这|那|上面)|"
    r"describe|analy[sz]e|explain|summari[sz]e|extract|translate|identify|recogni[sz]e|"
    r"look\s+at|take\s+a\s+look|tell\s+me|what\s+(?:is|are)|what's"
    r")",
    re.IGNORECASE,
)
_MEDIA_REFERENCE_RE = re.compile(
    r"(?:"
    r"图片|照片|相片|截图|画面|图像|影像|表情包|图(?!书)|"
    r"刚才|刚刚|上一条|上面|前面|我刚|我(?:发|拍|传)的|"
    r"(?:这|那)(?:张|个|幅|段|里|中|上)|这个|那个|它|"
    r"\b(?:image|images|photo|photos|picture|pictures|screenshot|screenshots|attached)\b"
    r")",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class ImageSource:
    """一张待下载图片的候选地址与刷新回调。"""

    urls: list[str]
    refresh: Callable[[], Awaitable[list[str]]] | None = None


def recent_media_query(text: str) -> bool:
    """判断无图消息是否像是在追问最近的图片/照片。"""
    cleaned = (text or "").strip()
    if not cleaned:
        return False
    if _RECENT_MEDIA_QUERY_RE.search(cleaned):
        return True
    return bool(
        _MEDIA_ACTION_RE.search(cleaned)
        and _MEDIA_REFERENCE_RE.search(cleaned)
    )


async def _archived_segments(chat_id: str, message_id: int) -> list[dict[str, Any]]:
    """从消息归档读取指定消息的原始消息段；归档关闭或不存在时返回空列表。"""
    try:
        from plugins.message_archive import get_archive_config
        from plugins.message_archive.store import get_message_by_id
    except Exception:  # noqa: BLE001 - 归档模块缺失不影响对话
        return []
    config = get_archive_config()
    if not config.enabled:
        return []
    try:
        row = await asyncio.to_thread(
            get_message_by_id,
            config.db_path,
            chat_id,
            int(message_id),
            include_segments=True,
        )
    except Exception as exc:  # noqa: BLE001 - 归档读取失败按无记录处理
        logger.warning(
            "读取归档图片消息段失败 message_id={}: {}: {}",
            message_id,
            type(exc).__name__,
            exc,
        )
        return []
    if not row:
        return []
    return list(row.get("segments") or [])


async def collect_image_sources(
    bot: Any,
    chat: Any,
    segments: list[Any],
    *,
    message_seq: int | None = None,
    refresh_first: bool = False,
    image_offset: int = 0,
) -> list[ImageSource]:
    """把消息段转换为可下载的图片源列表（含平台刷新回退）。"""
    images = image_segments(segments)
    if not images:
        return []

    fresh_cache: dict[str, Any] = {}

    async def _fresh_urls() -> list[list[str]]:
        if "value" not in fresh_cache:
            if bot is None or message_seq is None:
                fresh_cache["value"] = []
            else:
                fresh_segments = await fetch_message_segments(bot, chat, int(message_seq))
                fresh_cache["value"] = [
                    image_segment_urls(segment)
                    for segment in image_segments(fresh_segments)
                ]
        return list(fresh_cache["value"])

    fresh_first: list[list[str]] = []
    if refresh_first:
        fresh_first = await _fresh_urls()

    sources: list[ImageSource] = []
    for index, segment in enumerate(images):
        stored = image_segment_urls(segment)

        def _make_refresh(
            idx: int = index, seg: dict[str, Any] = segment
        ) -> Callable[[], Awaitable[list[str]]]:
            async def _refresh() -> list[str]:
                urls: list[str] = []
                fresh = await _fresh_urls()
                fresh_index = idx + image_offset
                if fresh_index < len(fresh):
                    urls.extend(fresh[fresh_index])
                urls.extend(await refresh_image_segment_urls(bot, seg))
                return list(dict.fromkeys(url for url in urls if url))

            return _refresh

        fresh_index = index + image_offset
        if refresh_first and fresh_index < len(fresh_first):
            primary = list(dict.fromkeys([*fresh_first[fresh_index], *stored]))
        else:
            primary = stored
        sources.append(ImageSource(urls=primary, refresh=_make_refresh()))
    return sources


async def _try_urls(
    urls: list[str], *, max_bytes: int, timeout: float
) -> str | None:
    for url in dict.fromkeys(url for url in urls if url):
        data_url = await fetch_image_data_url(
            url, max_bytes=max_bytes, timeout=timeout
        )
        if data_url:
            return data_url
    return None


async def load_image_sources_data_urls(
    sources: list[ImageSource],
    *,
    max_images: int = 2,
    max_bytes: int = 5 * 1024 * 1024,
    timeout: float = 15.0,
) -> list[str]:
    """依次下载图片源；候选地址失败时调用刷新回调再试一次。"""
    results: list[str] = []
    for source in sources[: max(1, max_images)]:
        data_url = await _try_urls(
            source.urls, max_bytes=max_bytes, timeout=timeout
        )
        if data_url is None and source.refresh is not None:
            try:
                refreshed = await source.refresh()
            except Exception as exc:  # noqa: BLE001 - 刷新失败仅影响该张图片
                logger.warning(
                    "刷新历史图片链接失败: {}: {}",
                    type(exc).__name__,
                    exc,
                )
                refreshed = []
            data_url = await _try_urls(
                refreshed, max_bytes=max_bytes, timeout=timeout
            )
        if data_url:
            results.append(data_url)
    return results


async def load_reply_image_data_urls(
    bot: Any,
    event: Any,
    *,
    chat: Any,
    chat_id: str,
    message_seq: int,
    max_images: int = 2,
    max_bytes: int = 5 * 1024 * 1024,
    timeout: float = 15.0,
) -> list[str]:
    """恢复引用消息中的图片（适配器 Reply → 归档消息段 → 平台回源）。"""
    segments = reply_segments(event)
    refresh_first = False
    if not image_segments(segments):
        archived = await _archived_segments(chat_id, message_seq)
        if image_segments(archived):
            segments = archived
            refresh_first = True
    sources = await collect_image_sources(
        bot,
        chat,
        segments,
        message_seq=message_seq,
        refresh_first=refresh_first,
    )
    if not sources and bot is not None:
        fresh = await fetch_message_segments(bot, chat, int(message_seq))
        sources = await collect_image_sources(
            bot, chat, fresh, refresh_first=False
        )
    return await load_image_sources_data_urls(
        sources,
        max_images=max_images,
        max_bytes=max_bytes,
        timeout=timeout,
    )


async def load_recent_image_data_urls(
    bot: Any,
    *,
    chat: Any,
    chat_id: str,
    user_id: int,
    question: str,
    before_time: float | None = None,
    max_images: int = 2,
    max_bytes: int = 5 * 1024 * 1024,
    timeout: float = 15.0,
) -> tuple[list[str], int | None]:
    """未引用回复时，找回同一发送者近期带图片的消息并下载图片。"""
    if not recent_media_query(question):
        return [], None
    try:
        from plugins.message_archive import get_archive_config
        from plugins.message_archive.store import find_recent_media_message
    except Exception:  # noqa: BLE001 - 归档模块缺失时跳过
        return [], None
    config = get_archive_config()
    if not config.enabled:
        logger.info(
            "近期图片追问未处理：消息归档未启用 (chat_id={}, user_id={})",
            chat_id,
            user_id,
        )
        return [], None
    cutoff = time.time() + 1.0 if before_time is None else float(before_time)
    try:
        row = await asyncio.to_thread(
            find_recent_media_message,
            config.db_path,
            chat_id,
            user_id=int(user_id),
            before_time=cutoff,
            after_time=cutoff - RECENT_MEDIA_LOOKBACK_SECONDS,
            limit=RECENT_MEDIA_MESSAGE_LIMIT,
        )
    except Exception as exc:  # noqa: BLE001 - 查询失败不影响当前回复
        logger.warning(
            "查找近期图片消息失败: {}: {}", type(exc).__name__, exc
        )
        return [], None
    if not row:
        logger.info(
            "未找到近期图片归档消息 (chat_id={}, user_id={}, window={}s)",
            chat_id,
            user_id,
            RECENT_MEDIA_LOOKBACK_SECONDS,
        )
        return [], None
    message_id = row.get("message_id")
    message_seq = int(message_id) if message_id is not None else None
    sources = await collect_image_sources(
        bot,
        chat,
        list(row.get("segments") or []),
        message_seq=message_seq,
        refresh_first=True,
    )
    data_urls = await load_image_sources_data_urls(
        sources,
        max_images=max_images,
        max_bytes=max_bytes,
        timeout=timeout,
    )
    if not data_urls:
        logger.warning(
            "近期图片消息下载失败 (chat_id={}, message_id={}, sources={})",
            chat_id,
            message_seq,
            len(sources),
        )
        return [], None
    return data_urls, message_seq


async def load_message_image_data_urls(
    bot: Any,
    *,
    chat: Any,
    message_seq: int,
    segments: list[Any],
    image_index: int | None = None,
    max_images: int = 1,
    max_bytes: int = 5 * 1024 * 1024,
    timeout: float = 15.0,
) -> list[str]:
    """按消息 ID 恢复归档或平台消息中的图片；可只取指定序号的图片。"""
    images = image_segments(segments)
    if not images and bot is not None:
        segments = await fetch_message_segments(bot, chat, int(message_seq))
        images = image_segments(segments)
    if not images:
        return []
    offset = 0
    if image_index is not None:
        if image_index < 0 or image_index >= len(images):
            return []
        selected = [images[image_index]]
        offset = image_index
    else:
        selected = images
    sources = await collect_image_sources(
        bot,
        chat,
        selected,
        message_seq=message_seq,
        refresh_first=True,
        image_offset=offset,
    )
    return await load_image_sources_data_urls(
        sources,
        max_images=max_images,
        max_bytes=max_bytes,
        timeout=timeout,
    )
