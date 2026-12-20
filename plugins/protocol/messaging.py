"""
messaging.py - 协议中立消息构建与导出

用 Alconna 的 UniMessage 作为协议中立的消息表示，在 matcher 边界
导出为当前适配器的 Message。插件只用 str | UniMessage | RichText。

注意：本模块只负责「构建 / 导出」消息，发送入口统一在 ``notify.send``。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Union

from nonebot.internal.matcher import current_bot
from nonebot_plugin_alconna import UniMessage

@dataclass(frozen=True)
class RichText:
    """协议中立的富文本（Markdown）消息。"""

    content: str


@dataclass(frozen=True)
class FileAttachment:
    """协议中立的出站文件附件（文件名 + 原始字节）。"""

    name: str
    data: bytes


MessageLike = Union[str, UniMessage, RichText]


def text(content: str) -> UniMessage:
    """构建纯文本消息。"""

    return UniMessage.text(content)


def markdown(content: str) -> RichText:
    """构建 Markdown 富文本消息；不支持原生富文本的协议自动降级为纯文本。"""

    return RichText(str(content))


def image(
    raw: bytes | None = None,
    *,
    url: str | None = None,
    path: str | Path | None = None,
) -> UniMessage:
    """构建图片消息；raw / url / path 三选一。"""

    initializers = sum(item is not None for item in (raw, url, path))
    if initializers != 1:
        raise ValueError("image() 需要且只能指定 raw / url / path 之一")
    return UniMessage.image(raw=raw, url=url, path=path)


def plaintext_of(message: MessageLike) -> str:
    """提取消息的纯文本，用于发图失败后的降级发送。"""

    if isinstance(message, RichText):
        return message.content
    if isinstance(message, UniMessage):
        return message.extract_plain_text()
    return str(message)


async def export(
    message: MessageLike,
    bot: Any | None = None,
    *,
    adapter: str | None = None,
) -> Any:
    """把协议中立消息导出为适配器 Message。"""

    if isinstance(message, RichText):
        target = adapter
        if target is None and bot is not None:
            get_name = getattr(getattr(bot, "adapter", None), "get_name", None)
            if callable(get_name):
                target = get_name()
        if target == "Milky":
            from nonebot.adapters.milky.message import Message as MilkyMessage
            from nonebot.adapters.milky.message import MessageSegment

            return MilkyMessage([MessageSegment("markdown", {"content": message.content})])
        return message.content
    if not isinstance(message, UniMessage):
        return message
    if bot is None and adapter is None:
        bot = current_bot.get()
    return await message.export(bot=bot, adapter=adapter)
