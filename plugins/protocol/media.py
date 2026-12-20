"""media.py - 协议中立的消息段、引用与历史图片解析。

只依赖适配器对象的公开属性/方法，不直接 import onebot / milky 类型。
供消息归档、AI 对话引用图片与历史图片读取共用。
"""

from __future__ import annotations

from typing import Any

from nonebot.log import logger

IMAGE_SEGMENT_TYPES = frozenset({"image", "mface"})
FILE_SEGMENT_TYPES = frozenset({"file"})
_MEDIA_MARKERS = {
    "face": "[表情]",
    "record": "[语音]",
    "video": "[视频]",
}
_MAX_STRING_CHARS = 4096


def _sanitize(value: Any, depth: int = 0) -> Any:
    """把消息段数据裁剪成可 JSON 序列化的结构，避免保存 base64 大字段。"""
    if depth > 4:
        return None
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        if value.startswith("base64://"):
            return ""
        if len(value) > _MAX_STRING_CHARS:
            return value[:_MAX_STRING_CHARS]
        return value
    if isinstance(value, (list, tuple)):
        return [_sanitize(item, depth + 1) for item in value]
    if isinstance(value, dict):
        return {
            str(key): _sanitize(item, depth + 1)
            for key, item in value.items()
            if isinstance(key, (str, int))
        }
    return str(value)[:_MAX_STRING_CHARS]


def segment_parts(segment: Any) -> tuple[str, dict[str, Any]]:
    """读取消息段的 (类型, 数据)，兼容 dict 与适配器对象。"""
    if isinstance(segment, dict):
        seg_type = str(segment.get("type") or "")
        data = segment.get("data")
        return seg_type, data if isinstance(data, dict) else {}
    seg_type = str(getattr(segment, "type", "") or "")
    data = getattr(segment, "data", None)
    if data is None:
        dump = getattr(segment, "dump", None)
        if callable(dump):
            try:
                data = dump()
            except Exception:  # noqa: BLE001 - 适配器对象异常时按空数据处理
                data = None
    return seg_type, data if isinstance(data, dict) else {}


def normalize_segments(value: Any) -> list[dict[str, Any]]:
    """把 Message / 消息段列表 / 事件归一化为可存储的消息段字典列表。"""
    if value is None or isinstance(value, (str, bytes)):
        return []
    segments = getattr(value, "segments", None)
    if isinstance(segments, list):
        value = segments
    elif not isinstance(value, (list, tuple)):
        try:
            value = list(value)
        except TypeError:
            return []

    result: list[dict[str, Any]] = []
    for segment in value:
        seg_type, data = segment_parts(segment)
        if not seg_type:
            continue
        result.append({"type": seg_type, "data": _sanitize(data)})
    return result


def event_segments(event: Any) -> list[dict[str, Any]]:
    """提取事件中的原始消息段（优先 Milky 原始段，其次 original_message）。"""
    data = getattr(event, "data", None)
    if data is not None:
        raw = data.get("segments") if isinstance(data, dict) else getattr(data, "segments", None)
        if isinstance(raw, list) and raw:
            return normalize_segments(raw)
    original = getattr(event, "original_message", None)
    if original is None:
        original = getattr(event, "message", None)
    return normalize_segments(original)


def reply_segments(event: Any) -> list[dict[str, Any]]:
    """提取引用消息的消息段：优先适配器 Reply 对象，其次原始 reply 段。"""
    reply = getattr(event, "reply", None)
    if reply is not None:
        if isinstance(reply, dict):
            raw = reply.get("segments")
            if isinstance(raw, list):
                return normalize_segments(raw)
            message = reply.get("message")
            if message is not None:
                return normalize_segments(message)
        else:
            raw = getattr(reply, "segments", None)
            if isinstance(raw, list) and raw:
                return normalize_segments(raw)
            message = getattr(reply, "message", None)
            if message is not None and message is not reply:
                return normalize_segments(message)

    for segment in event_segments(event):
        seg_type, data = segment_parts(segment)
        if seg_type == "reply":
            nested = data.get("segments")
            if isinstance(nested, list):
                return normalize_segments(nested)
    return []


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def reply_message_id(event: Any) -> int | None:
    """提取被引用消息的平台消息 ID / message_seq。"""
    reply = getattr(event, "reply", None)
    if reply is not None:
        if isinstance(reply, dict):
            for key in ("message_id", "message_seq", "real_id", "id"):
                number = _positive_int(reply.get(key))
                if number is not None:
                    return number
        else:
            for attr in ("message_id", "message_seq", "real_id", "id"):
                number = _positive_int(getattr(reply, attr, None))
                if number is not None:
                    return number

    for segment in event_segments(event):
        seg_type, data = segment_parts(segment)
        if seg_type != "reply":
            continue
        for key in ("id", "message_id", "message_seq"):
            number = _positive_int(data.get(key))
            if number is not None:
                return number
    return None


def is_image_segment(segment: Any) -> bool:
    seg_type, _ = segment_parts(segment)
    return seg_type in IMAGE_SEGMENT_TYPES


def image_segments(segments: list[Any]) -> list[dict[str, Any]]:
    """返回消息中的图片段（保持原顺序）。"""
    return [segment for segment in segments if is_image_segment(segment)]


def is_file_segment(segment: Any) -> bool:
    seg_type, _ = segment_parts(segment)
    return seg_type in FILE_SEGMENT_TYPES


def file_segments(segments: list[Any]) -> list[dict[str, Any]]:
    """返回消息中的文件段（保持原顺序）。"""
    return [segment for segment in segments if is_file_segment(segment)]


def _http_url(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if value.startswith(("http://", "https://")):
        return value
    return ""


def image_segment_urls(segment: Any) -> list[str]:
    """提取图片段里可直接下载的 HTTP(S) 地址（去重保序）。"""
    _, data = segment_parts(segment)
    urls: list[str] = []
    for key in ("temp_url", "url", "uri", "file", "download_url", "download_uri"):
        url = _http_url(data.get(key))
        if url and url not in urls:
            urls.append(url)
    return urls


def segments_plaintext(segments: list[Any]) -> str:
    """把消息段转为归档/摘要用纯文本（保留媒体占位符）。"""
    parts: list[str] = []
    for segment in segments:
        seg_type, data = segment_parts(segment)
        if seg_type == "text":
            parts.append(str(data.get("text") or ""))
        elif seg_type == "markdown":
            parts.append(str(data.get("content") or data.get("text") or ""))
        elif seg_type in IMAGE_SEGMENT_TYPES:
            parts.append("[图片]")
        elif seg_type in _MEDIA_MARKERS:
            parts.append(_MEDIA_MARKERS[seg_type])
        elif seg_type == "file":
            name = data.get("name") or data.get("file_name") or ""
            parts.append(f"[文件:{name}]" if name else "[文件]")
        elif seg_type in ("mention", "at", "reply"):
            continue
    return "".join(parts).strip()


def _adapter_name(bot: Any) -> str:
    adapter = getattr(bot, "adapter", None)
    getter = getattr(adapter, "get_name", None)
    name = ""
    if callable(getter):
        try:
            name = str(getter() or "")
        except Exception:  # noqa: BLE001 - 能力探测失败按模块名判断
            name = ""
    return name or type(bot).__module__ or ""


def is_milky_bot(bot: Any) -> bool:
    return "milky" in _adapter_name(bot).lower()


def is_onebot_v11_bot(bot: Any) -> bool:
    return "onebot" in _adapter_name(bot).lower()


def _scene_for_chat(chat: Any) -> str:
    scene = str(getattr(chat, "scene", "") or "")
    if scene == "group":
        return "group"
    if scene == "temp":
        return "temp"
    return "friend"


async def _onebot_call(bot: Any, api: str, **data: Any) -> Any:
    call_api = getattr(bot, "call_api", None)
    if callable(call_api):
        return await call_api(api, **data)
    method = getattr(bot, api, None)
    if callable(method):
        return await method(**data)
    raise RuntimeError(f"Bot 不支持 {api}")


def _onebot_message_segments(value: Any) -> list[dict[str, Any]]:
    """兼容 OneBot 的 CQ 码字符串与消息段数组两种返回格式。"""
    if isinstance(value, str):
        try:
            from nonebot.adapters.onebot.v11 import Message as OneBotMessage

            return normalize_segments(OneBotMessage(value))
        except Exception:  # noqa: BLE001 - 适配器缺失或解析失败按空处理
            return []
    return normalize_segments(value)


async def fetch_message_segments(bot: Any, chat: Any, message_seq: int) -> list[dict[str, Any]]:
    """从平台回源获取单条消息的原始消息段；失败返回空列表。"""
    if bot is None:
        return []
    seq = _positive_int(message_seq)
    if seq is None:
        return []
    try:
        if is_milky_bot(bot):
            message = await bot.get_message(
                message_scene=_scene_for_chat(chat),
                peer_id=int(getattr(chat, "peer_id", 0)),
                message_seq=seq,
            )
            return normalize_segments(getattr(message, "segments", None) or message)
        result = await _onebot_call(bot, "get_msg", message_id=seq)
        if isinstance(result, dict):
            message = result.get("message")
            if message is None:
                message = result.get("segments")
            return _onebot_message_segments(message)
        message = getattr(result, "segments", None)
        if message is None:
            message = getattr(result, "message", None)
        return _onebot_message_segments(message)
    except Exception as exc:  # noqa: BLE001 - 平台历史可能已失效
        logger.warning(
            "回源获取消息失败 seq={} adapter={}: {}: {}",
            seq,
            _adapter_name(bot),
            type(exc).__name__,
            exc,
        )
        return []


async def refresh_image_segment_urls(bot: Any, segment: Any) -> list[str]:
    """通过平台资源接口刷新单张图片的临时下载链接。"""
    if bot is None:
        return []
    _, data = segment_parts(segment)
    urls: list[str] = []

    if is_milky_bot(bot):
        resource_id = data.get("resource_id")
        getter = getattr(bot, "get_resource_temp_url", None)
        if isinstance(resource_id, str) and resource_id and callable(getter):
            try:
                url = _http_url(await getter(resource_id=resource_id))
                if url:
                    urls.append(url)
            except Exception as exc:  # noqa: BLE001 - 刷新失败保留原链接
                logger.warning(
                    "刷新图片临时链接失败 resource_id={}: {}: {}",
                    resource_id,
                    type(exc).__name__,
                    exc,
                )
        return urls

    file_value = data.get("file")
    if isinstance(file_value, str) and file_value and not file_value.startswith(("http://", "https://", "base64://")):
        try:
            result = await _onebot_call(bot, "get_image", file=file_value)
        except Exception as exc:  # noqa: BLE001 - 部分实现不支持 get_image
            logger.warning(
                "刷新 OneBot 图片链接失败 file={}: {}: {}",
                file_value,
                type(exc).__name__,
                exc,
            )
        else:
            if isinstance(result, dict):
                candidates = [result.get("url"), result.get("file")]
            else:
                candidates = [getattr(result, "url", None), getattr(result, "file", None)]
            for candidate in candidates:
                url = _http_url(candidate)
                if url and url not in urls:
                    urls.append(url)
    return urls
