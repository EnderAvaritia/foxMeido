"""
gate.py - AI 对话触发条件判断

仅群聊生效；必须显式启用以下至少一种唤醒方式（默认都关闭）：
    CHAT_WAKE_AT_ENABLED    消息 @机器人
    CHAT_WAKE_NAME_ENABLED  消息以 NICKNAME 中的昵称开头
    CHAT_WAKE_REPLY_ENABLED 引用回复机器人消息

引用回复机器人消息时，结合已发送消息来源区分「插件回复」与「AI 回复」：
    - 引用插件回复（Steam 卡片、命令结果等）时不把随引用自动附带的 @ 当作唤醒，
      仅显式昵称等意图仍可唤醒（CHAT_WAKE_REPLY_TARGETS=all 恢复旧行为）；
    - 引用 AI 回复时按 CHAT_WAKE_REPLY_ENABLED 决定是否唤醒；
    - 来源未知（进程重启后查不到登记）按 CHAT_REPLY_WAKE_UNKNOWN 处理，默认保持旧行为。
"""

from __future__ import annotations

import re
from typing import Any

from plugins import bot_messages
from plugins.protocol import receive
from plugins.protocol.media import (
    event_segments,
    image_segments,
    reply_message_id,
    reply_segments,
)

from .config import ChatConfig
from .context import extract_image_urls
from .files import incoming_file_segments


def clean_question(raw: str) -> str:
    """清理用户问题文本（去掉首尾空白）。"""
    return (raw or "").strip()


def _segments(event: Any) -> list[Any]:
    """获取适配器处理前的原始消息段。"""
    original = getattr(event, "original_message", None)
    if original is None:
        original = getattr(event, "message", None)
    if original is None:
        return []
    try:
        return list(original)
    except TypeError:
        return []


def _seg_type(segment: Any) -> str:
    if isinstance(segment, dict):
        return str(segment.get("type", "") or "")
    return str(getattr(segment, "type", "") or "")


def _seg_data(segment: Any) -> dict[str, Any]:
    if isinstance(segment, dict):
        data = segment.get("data")
    else:
        data = getattr(segment, "data", None)
    return data if isinstance(data, dict) else {}


def _is_at_bot_segment(segment: Any, self_id: str) -> bool:
    if not self_id:
        return False
    seg_type = _seg_type(segment)
    data = _seg_data(segment)
    if seg_type == "at":
        return str(data.get("qq", "")) == self_id
    if seg_type == "mention":
        return str(data.get("user_id", "")) == self_id
    return False


def _has_at_bot(event: Any) -> bool:
    """判断原始消息开头或结尾是否 @机器人（与适配器 to_me 规则一致）。"""
    self_id = str(getattr(event, "self_id", "") or "")
    segments = _segments(event)
    if not self_id or not segments:
        return False

    start = 1 if _seg_type(segments[0]) == "reply" else 0
    candidates: list[Any] = []
    if start < len(segments):
        candidates.append(segments[start])

    end = len(segments) - 1
    while (
        end >= start
        and _seg_type(segments[end]) == "text"
        and not str(_seg_data(segments[end]).get("text", "")).strip()
    ):
        end -= 1
    if end >= start:
        candidates.append(segments[end])

    return any(_is_at_bot_segment(segment, self_id) for segment in candidates)


def _configured_nicknames() -> set[str]:
    """读取 NoneBot 配置中的 NICKNAME。"""
    try:
        from nonebot import get_driver

        nicknames = get_driver().config.nickname
        return {str(name) for name in nicknames if str(name)}
    except Exception:  # noqa: BLE001 - 未初始化 NoneBot 时视为未配置
        return set()


def _reply_sender_id(event: Any) -> str:
    """提取被引用消息的发送者 QQ 号（兼容适配器 Reply 对象与原始段）。"""
    reply = getattr(event, "reply", None)
    if reply is not None:
        sender = (
            reply.get("sender")
            if isinstance(reply, dict)
            else getattr(reply, "sender", None)
        )
        if isinstance(sender, dict):
            value = sender.get("user_id")
            if value is not None:
                return str(value)
        elif sender is not None:
            value = getattr(sender, "user_id", None)
            if value is not None:
                return str(value)
        if isinstance(reply, dict):
            for key in ("sender_id", "user_id"):
                value = reply.get(key)
                if value is not None:
                    return str(value)
        else:
            for attr in ("sender_id", "user_id"):
                value = getattr(reply, attr, None)
                if value is not None:
                    return str(value)

    for segment in _segments(event):
        if _seg_type(segment) != "reply":
            continue
        data = _seg_data(segment)
        value = data.get("sender_id")
        if value is None:
            value = data.get("user_id")
        if value is not None:
            return str(value)
        sender = data.get("sender")
        if isinstance(sender, dict):
            value = sender.get("user_id")
            if value is None:
                value = sender.get("sender_id")
            if value is not None:
                return str(value)
    return ""


def _is_reply_to_bot(event: Any) -> bool:
    """判断当前消息是否引用回复了机器人自己发送的消息。"""
    self_id = str(getattr(event, "self_id", "") or "")
    if not self_id:
        return False
    return _reply_sender_id(event) == self_id


def _reply_source(event: Any, received: Any) -> str | None:
    """查询被引用机器人消息的来源（plugin / chat）；未知返回 None。"""
    message_id = reply_message_id(event)
    if message_id is None:
        return None
    chat_key = f"{received.chat.scene}:{received.chat.peer_id}"
    return bot_messages.lookup_source(chat_key, message_id)


def _starts_with_nickname(event: Any, nicknames: set[str]) -> bool:
    """判断原始消息是否以配置的机器人昵称开头。"""
    if not nicknames:
        return False
    segments = _segments(event)
    if not segments:
        return False

    index = 1 if _seg_type(segments[0]) == "reply" else 0
    self_id = str(getattr(event, "self_id", "") or "")
    skipped = 0
    while (
        index < len(segments)
        and skipped < 2
        and _is_at_bot_segment(segments[index], self_id)
    ):
        index += 1
        skipped += 1
    if index >= len(segments) or _seg_type(segments[index]) != "text":
        return False

    text = str(_seg_data(segments[index]).get("text", "") or "").lstrip()
    pattern = "|".join(re.escape(name) for name in nicknames)
    return re.match(rf"^({pattern})([\s,，]*|$)", text, re.IGNORECASE) is not None


def eligible_for_chat(event: Any, config: ChatConfig) -> bool:
    """判断事件是否应进入 AI 对话：群聊 + 已启用的唤醒方式 + 有文本。"""
    if not config.enabled:
        return False
    if not (
        config.wake_at_enabled
        or config.wake_name_enabled
        or config.wake_reply_enabled
    ):
        return False

    received = receive(event)
    if received is None or not received.is_group:
        return False

    is_tome = getattr(event, "is_tome", None)
    segments = _segments(event)
    is_reply_to_bot = _is_reply_to_bot(event)
    reply_source = _reply_source(event, received) if is_reply_to_bot else None
    plugin_reply = is_reply_to_bot and reply_source == bot_messages.SOURCE_PLUGIN
    unknown_reply = is_reply_to_bot and reply_source is None
    ignore_plugin_reply = (
        plugin_reply and config.wake_reply_targets != "all"
    ) or (unknown_reply and config.reply_wake_unknown == "ignore")

    # 优先使用原始消息段判断 @；只有适配器未保留原始消息段时才回退 is_tome。
    at_wake = config.wake_at_enabled and (
        _has_at_bot(event)
        or (
            not segments
            and callable(is_tome)
            and bool(is_tome())
        )
    )
    # 引用插件回复时，QQ/NapCat 会随引用自动附带 @bot 段，不视为显式唤醒。
    if ignore_plugin_reply:
        at_wake = False
    # 昵称唤醒不依赖适配器的 to_me（部分适配器不会为昵称开头设置 to_me）。
    name_wake = config.wake_name_enabled and _starts_with_nickname(
        event, _configured_nicknames()
    )
    reply_wake = (
        config.wake_reply_enabled
        and is_reply_to_bot
        and not ignore_plugin_reply
    )
    if not (at_wake or name_wake or reply_wake):
        return False

    if config.allow_groups and received.group_id not in config.allow_groups:
        return False

    if clean_question(received.text):
        return True
    # 纯图片消息（如 @机器人 + 图片或引用图片）在启用图片理解时也应触发
    has_image = bool(
        extract_image_urls(event)
        or image_segments(event_segments(event))
        or image_segments(reply_segments(event))
    )
    if has_image and config.vision_enabled:
        return True
    # 纯文件消息（如 @机器人 + 文件或引用文件）在启用文件读取时也应触发
    if config.file_read_enabled and incoming_file_segments(event):
        return True
    return False
