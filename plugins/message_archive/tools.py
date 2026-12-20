"""tools.py - AI 对话可用的消息归档工具（仅限当前会话）。"""

from __future__ import annotations

import asyncio
import re
from datetime import datetime, timedelta
from typing import Any

from nonebot.log import logger

from plugins.chat.tools import ToolContext, ToolRegistry, ToolResult
from plugins.protocol import ChatRef
from plugins.protocol.media import is_image_segment

from . import get_archive_config
from .store import get_message_by_id, list_messages_between, search_messages

_MAX_CONTENT_CHARS = 300
_MAX_MESSAGE_CONTENT_CHARS = 1000
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _chat_id_from_session(session: str) -> str:
    """把对话 session（group-123 / private-456）转换为归档 chat_id。"""
    session = (session or "").strip()
    for prefix, scene in (("group-", "group"), ("private-", "private")):
        if session.startswith(prefix):
            peer = session[len(prefix) :].strip()
            if peer:
                return f"{scene}:{peer}"
    return ""


def _parse_limit(value: Any, default: int, maximum: int) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, min(parsed, maximum))


def _parse_message_id(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        number = value
    elif isinstance(value, str) and value.strip().isdigit():
        number = int(value.strip())
    else:
        return None
    return number if number >= 0 else None


def _parse_image_index(value: Any) -> int | None:
    if value is None:
        return 0
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip()
        if not value.isdigit():
            return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def _chat_ref_from_chat_id(chat_id: str) -> ChatRef | None:
    scene, _, peer = (chat_id or "").partition(":")
    if scene not in ("group", "private") or not peer.isdigit():
        return None
    return ChatRef(scene=scene, peer_id=int(peer))


def _format_time(timestamp: Any, fmt: str = "%Y-%m-%d %H:%M") -> str:
    try:
        return datetime.fromtimestamp(float(timestamp)).strftime(fmt)
    except (TypeError, ValueError, OSError):
        return "未知时间"


def _format_message_line(
    row: dict[str, Any],
    *,
    use_snippet: bool = False,
    compact: bool = False,
) -> str:
    nickname = str(row.get("nickname") or row.get("user_id") or "未知").strip()
    user_id = row.get("user_id")
    if compact or user_id is None:
        sender = nickname
    else:
        sender = f"{nickname}({user_id})"
    message_id = row.get("message_id")
    id_part = f" #{message_id}" if message_id is not None else ""
    raw = row.get("snippet") if use_snippet and row.get("snippet") else row.get("content")
    content = " ".join(str(raw or "").split())
    if len(content) > _MAX_CONTENT_CHARS:
        content = content[:_MAX_CONTENT_CHARS] + "…"
    time_fmt = "%H:%M" if compact else "%Y-%m-%d %H:%M"
    return f"[{_format_time(row.get('created_at'), time_fmt)}] {sender}{id_part}: {content}"


def _resolve_day(value: Any) -> tuple[float, float, str] | None:
    """解析 date 参数为 [start, end) 时间戳与日期文本。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        token = "today"
    elif isinstance(value, str):
        token = value.strip().lower()
    else:
        return None

    today = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    if token in ("today", "今天"):
        day = today
    elif token in ("yesterday", "昨天"):
        day = today - timedelta(days=1)
    elif _DATE_RE.match(token):
        try:
            day = datetime.strptime(token, "%Y-%m-%d")
        except ValueError:
            return None
    else:
        return None
    start = day.timestamp()
    end = (day + timedelta(days=1)).timestamp()
    return start, end, day.strftime("%Y-%m-%d")


def _prepare_context(context: ToolContext) -> tuple[Any | None, str, str]:
    """校验归档开关与会话，返回 (config, chat_id, 错误信息)。"""
    config = get_archive_config()
    if not config.enabled:
        return None, "", "消息归档功能未启用，无法查询历史消息"
    chat_id = _chat_id_from_session(context.session)
    if not chat_id:
        return None, "", "无法确定当前会话，不能查询归档消息"
    return config, chat_id, ""


async def _read_messages_handler(
    args: dict[str, Any], context: ToolContext
) -> ToolResult:
    config, chat_id, error = _prepare_context(context)
    if error:
        return ToolResult(error)

    resolved = _resolve_day(args.get("date"))
    if resolved is None:
        return ToolResult("date 参数格式不正确，请使用 today、yesterday 或 YYYY-MM-DD")
    start, end, date_text = resolved
    user = args.get("user")
    user = user.strip() if isinstance(user, str) else ""
    limit = _parse_limit(
        args.get("limit"), config.max_results, config.max_results
    )

    try:
        rows, total = await asyncio.to_thread(
            list_messages_between,
            config.db_path,
            chat_id,
            start,
            end,
            limit,
            user,
        )
    except Exception as exc:  # noqa: BLE001 - 不向模型暴露内部异常细节
        logger.warning("归档读取工具失败: {}: {}", type(exc).__name__, exc)
        return ToolResult("读取归档消息失败，请稍后重试")

    if total == 0:
        target = f"「{user}」的" if user else ""
        return ToolResult(f"{date_text} 没有{target}归档消息")

    lines = [_format_message_line(row, compact=True) for row in rows]
    header = f"{date_text} 当前会话归档消息"
    if user:
        header += f"（发言人：{user}）"
    shown = len(lines)
    hidden = max(total - shown, 0)
    if hidden > 0:
        header += f"：共 {total} 条，仅返回最近 {shown} 条"
    else:
        header += f"（共 {total} 条，按时间正序）："
    return ToolResult("\n".join([header, *lines]))


async def _search_messages_handler(
    args: dict[str, Any], context: ToolContext
) -> ToolResult:
    config, chat_id, error = _prepare_context(context)
    if error:
        return ToolResult(error)

    query = args.get("query")
    if not isinstance(query, str) or not query.strip():
        return ToolResult("请提供要搜索的关键词")
    query = query.strip()
    limit = _parse_limit(
        args.get("limit"), config.max_results, config.max_results
    )

    try:
        rows = await asyncio.to_thread(
            search_messages, config.db_path, chat_id, query, limit
        )
    except Exception as exc:  # noqa: BLE001 - 不向模型暴露内部异常细节
        logger.warning("归档搜索工具失败: {}: {}", type(exc).__name__, exc)
        return ToolResult("搜索归档消息失败，请稍后重试")

    if not rows:
        return ToolResult(f"当前会话归档中未找到包含「{query}」的消息")

    lines = [_format_message_line(row, use_snippet=True) for row in rows]
    header = f"归档搜索「{query}」（找到 {len(rows)} 条）："
    return ToolResult("\n".join([header, *lines]))


async def _get_message_handler(
    args: dict[str, Any], context: ToolContext
) -> ToolResult:
    config, chat_id, error = _prepare_context(context)
    if error:
        return ToolResult(error)

    message_id = _parse_message_id(args.get("message_id"))
    if message_id is None:
        return ToolResult("message_id 必须是数字")

    try:
        row = await asyncio.to_thread(
            get_message_by_id,
            config.db_path,
            chat_id,
            message_id,
            include_segments=True,
        )
    except Exception as exc:  # noqa: BLE001 - 不向模型暴露内部异常细节
        logger.warning("归档消息查询工具失败: {}: {}", type(exc).__name__, exc)
        return ToolResult("查询归档消息失败，请稍后重试")

    if row is None:
        return ToolResult(
            f"当前会话归档中未找到消息 ID {message_id}"
            "（可能该消息早于归档开启，或不属于当前会话）"
        )

    content = str(row.get("content") or "").strip()
    if len(content) > _MAX_MESSAGE_CONTENT_CHARS:
        content = content[:_MAX_MESSAGE_CONTENT_CHARS] + "…"
    sender = str(row.get("nickname") or row.get("user_id") or "未知").strip()
    lines = [
        f"消息 ID：{message_id}",
        f"发送者：{sender}（QQ {row.get('user_id')}）",
        f"时间：{_format_time(row.get('created_at'), '%Y-%m-%d %H:%M:%S')}",
        f"内容：{content}",
    ]
    images = [
        segment for segment in row.get("segments") or [] if is_image_segment(segment)
    ]
    if images:
        lines.append(
            f"图片：共 {len(images)} 张"
            f"（查看图片请调用 chat_get_message_image，image_index 从 0 开始）"
        )
    return ToolResult("\n".join(lines))


async def _get_message_image_handler(
    args: dict[str, Any], context: ToolContext
) -> ToolResult:
    config, chat_id, error = _prepare_context(context)
    if error:
        return ToolResult(error)

    message_id = _parse_message_id(args.get("message_id"))
    if message_id is None:
        return ToolResult("message_id 必须是数字")
    image_index = _parse_image_index(args.get("image_index"))
    if image_index is None:
        return ToolResult("image_index 必须是非负整数（从 0 开始）")

    chat_config = context.config
    if chat_config is not None and not getattr(
        chat_config, "vision_enabled", False
    ):
        return ToolResult("当前未启用图片理解（CHAT_VISION_ENABLED=false），无法查看图片")
    bot = context.bot
    if bot is None:
        return ToolResult("当前无法访问消息平台，无法读取历史图片")
    chat_ref = _chat_ref_from_chat_id(chat_id)
    if chat_ref is None:
        return ToolResult("无法确定当前会话，不能读取历史图片")

    segments: list[Any] = []
    try:
        row = await asyncio.to_thread(
            get_message_by_id,
            config.db_path,
            chat_id,
            message_id,
            include_segments=True,
        )
        if row is not None:
            segments = list(row.get("segments") or [])
    except Exception as exc:  # noqa: BLE001 - 归档读取失败仍可回源平台
        logger.warning(
            "读取归档消息图片失败 message_id={}: {}: {}",
            message_id,
            type(exc).__name__,
            exc,
        )

    if not any(is_image_segment(segment) for segment in segments):
        try:
            from plugins.protocol.media import fetch_message_segments

            segments = await fetch_message_segments(
                bot, chat_ref, message_id
            )
        except Exception as exc:  # noqa: BLE001 - 平台历史可能已失效
            logger.warning(
                "回源读取消息图片失败 message_id={}: {}: {}",
                message_id,
                type(exc).__name__,
                exc,
            )

    images = [
        segment for segment in segments if is_image_segment(segment)
    ]
    if not images:
        return ToolResult(
            f"消息 #{message_id} 中没有找到图片（可能是不含图片的消息，或平台历史已失效）"
        )
    if image_index >= len(images):
        return ToolResult(
            f"消息 #{message_id} 共有 {len(images)} 张图片，"
            f"image_index 需在 0~{len(images) - 1} 之间"
        )

    max_bytes = getattr(chat_config, "vision_max_image_bytes", 0) or 5 * 1024 * 1024
    timeout = getattr(chat_config, "vision_timeout_seconds", 0) or 15.0
    try:
        from plugins.chat.history_images import load_message_image_data_urls

        data_urls = await load_message_image_data_urls(
            bot,
            chat=chat_ref,
            message_seq=message_id,
            segments=segments,
            image_index=image_index,
            max_images=1,
            max_bytes=max_bytes,
            timeout=timeout,
        )
    except Exception as exc:  # noqa: BLE001 - 不向模型暴露内部异常细节
        logger.warning(
            "读取历史图片失败 message_id={} index={}: {}: {}",
            message_id,
            image_index,
            type(exc).__name__,
            exc,
        )
        data_urls = []
    if not data_urls:
        return ToolResult(
            f"消息 #{message_id} 的第 {image_index + 1} 张图片下载失败（链接可能已失效，可请用户重发）"
        )
    return ToolResult(
        text=(
            f"已读取消息 #{message_id} 的第 {image_index + 1}/{len(images)} 张图片"
            f"（image_index={image_index}），图片内容已随下一条消息提供。"
        ),
        model_images=data_urls,
    )


def register_archive_tools(registry: ToolRegistry) -> None:
    """向对话工具注册表注册当前会话的消息归档只读工具。"""
    registry.register(
        "chat_read_messages",
        (
            "读取当前会话在指定日期（默认今天）的归档聊天记录，按时间顺序返回"
            "时间、发送者、消息 ID 和内容。用户要求总结今天/昨天/某天的发言、"
            "查看某天群里聊了什么时调用。只读，只能读取当前会话。"
        ),
        {
            "type": "object",
            "properties": {
                "date": {
                    "type": "string",
                    "description": "要读取的日期：today（今天，默认）、yesterday（昨天）或 YYYY-MM-DD",
                },
                "user": {
                    "type": "string",
                    "description": "可选，只读取指定发言人的消息：昵称或 QQ 号",
                },
                "limit": {
                    "type": "integer",
                    "description": (
                        "最多返回的消息条数；默认和上限均为 MESSAGE_ARCHIVE_MAX_RESULTS"
                        "（未配置时默认 5）"
                    ),
                },
            },
        },
        _read_messages_handler,
    )
    registry.register(
        "chat_search_messages",
        (
            "在当前会话的归档聊天记录中按关键词搜索历史消息，返回时间、发送者、"
            "消息 ID 与匹配片段。用户想找以前谁说过某句话或某话题时调用。"
            "只读，只能搜索当前会话。"
        ),
        {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "搜索关键词（支持空格分隔多个词）",
                },
                "limit": {
                    "type": "integer",
                    "description": (
                        "最多返回条数；默认和上限均为 MESSAGE_ARCHIVE_MAX_RESULTS"
                        "（未配置时默认 5）"
                    ),
                },
            },
            "required": ["query"],
        },
        _search_messages_handler,
    )
    registry.register(
        "chat_get_message",
        (
            "在当前会话的归档聊天记录中按平台消息 ID 精确查找单条消息，返回"
            "发送者昵称、QQ 号、时间、完整内容以及所含图片数量。用户询问某个 "
            "message_id / 消息 ID 是谁发的、内容是什么或想看某条历史消息里的图片时调用。"
            "只读，只能查询当前会话。"
        ),
        {
            "type": "object",
            "properties": {
                "message_id": {
                    "type": "string",
                    "description": "要查询的平台消息 ID（数字，也可以传字符串）",
                },
            },
            "required": ["message_id"],
        },
        _get_message_handler,
    )
    registry.register(
        "chat_get_message_image",
        (
            "读取当前会话某条历史消息中的图片，图片会作为多模态输入直接提供给你查看。"
            "先用 chat_read_messages / chat_search_messages / chat_get_message 找到"
            "含图片的消息 ID，再调用本工具；image_index 是图片在该消息内的序号"
            "（从 0 开始，默认 0）。用户让你看历史记录里的某张图时调用。"
            "只读，只能读取当前会话；需要启用图片理解（CHAT_VISION_ENABLED）。"
        ),
        {
            "type": "object",
            "properties": {
                "message_id": {
                    "type": "string",
                    "description": "包含图片的消息 ID（数字，也可以传字符串）",
                },
                "image_index": {
                    "type": "integer",
                    "description": "可选，该消息中第几张图片，从 0 开始，默认 0",
                },
            },
            "required": ["message_id"],
        },
        _get_message_image_handler,
    )
