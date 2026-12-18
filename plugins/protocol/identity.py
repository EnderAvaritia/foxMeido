"""
identity.py - 事件身份归一化

把 OneBot V11 / Milky 等适配器的事件字段收敛成稳定的小接口，
插件不再直接依赖 event.user_id / event.sender.nickname / event.group_id。

统一接收入口：
- ``receive(event)`` 把消息事件一次性归一化为 ``Received`` DTO；
  非消息事件（notice / request / meta）返回 ``None``，不抛异常。
- 原有的 ``user_id`` / ``group_id`` / ``nickname`` / ``plaintext`` /
  ``chat_ref`` / ``message_ref`` 帮助函数保留，供 ``receive`` 和旧代码复用。

支持的事件形态：
- OneBot V11: event.user_id / event.group_id / event.message_id / event.sender
- Milky:      event.data.sender_id / event.data.peer_id /
              event.data.message_seq / event.data.message_scene / event.data.sender
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

Scene = Literal["group", "private"]


@dataclass(frozen=True)
class ChatRef:
    """聊天目标：群聊或私聊。"""

    scene: Scene
    peer_id: int
    """群聊时为群号，私聊时为用户 QQ 号。"""


@dataclass(frozen=True)
class MessageRef:
    """可回传给同一协议端的消息引用。"""

    chat: ChatRef
    seq: int
    """OneBot V11 为 message_id，Milky 为 message_seq。"""


@dataclass(frozen=True)
class Received:
    """一条消息事件的协议中立视图。"""

    adapter: str
    self_id: str
    user_id: int
    group_id: int | None
    nickname: str
    text: str
    chat: ChatRef
    message: MessageRef | None
    raw: Any

    @property
    def is_group(self) -> bool:
        return self.chat.scene == "group"


def _milky_data(event: Any) -> Any | None:
    """识别 Milky 的 IncomingMessage 数据。"""

    data = getattr(event, "data", None)
    if data is not None and hasattr(data, "message_scene") and hasattr(data, "sender_id"):
        return data
    return None


def user_id(event: Any) -> int:
    """提取发送者 QQ 号。"""

    data = _milky_data(event)
    if data is not None:
        return int(data.sender_id)

    value = getattr(event, "user_id", None)
    if value is None:
        getter = getattr(event, "get_user_id", None)
        if callable(getter):
            value = getter()
    if value is None:
        raise ValueError(f"无法从事件中提取 user_id: {type(event).__name__}")
    return int(value)


def group_id(event: Any) -> int | None:
    """提取群号；私聊返回 None。"""

    data = _milky_data(event)
    if data is not None:
        if data.message_scene == "group":
            return int(data.peer_id)
        return None

    value = getattr(event, "group_id", None)
    if value is None:
        return None
    return int(value)


def nickname(event: Any) -> str:
    """提取发送者昵称；取不到时回退到 QQ 号。"""

    data = _milky_data(event)
    sender = None
    if data is not None:
        sender = getattr(data, "sender", None)
    else:
        sender = getattr(event, "sender", None)

    if sender is not None:
        name = getattr(sender, "nickname", "") or getattr(sender, "card", "")
        if name:
            return str(name)

    return str(user_id(event))


def _segment_type_and_data(segment: Any) -> tuple[str, dict[str, Any]]:
    """读取消息段的类型与数据，兼容对象与 dict 两种形态。"""

    if isinstance(segment, dict):
        seg_type = str(segment.get("type") or "")
        data = segment.get("data")
        return seg_type, data if isinstance(data, dict) else {}
    seg_type = str(getattr(segment, "type", "") or "")
    data = getattr(segment, "data", None)
    return seg_type, data if isinstance(data, dict) else {}


def _markdown_plaintext(event: Any) -> str | None:
    """提取包含 Markdown 消息段的文本；不含 Markdown 时返回 None。

    Milky 的 Markdown 段不属于 text 段，``get_plaintext()`` / 
    ``extract_plain_text()`` 会丢弃它。这里把 text 与 markdown 段按原顺序
    拼接，避免 AI 对话、引用摘要和消息归档看不到富文本内容。
    """

    message = None
    getter = getattr(event, "get_message", None)
    if callable(getter):
        try:
            message = getter()
        except (ValueError, TypeError, AttributeError, KeyError):
            message = None
    if message is None:
        message = getattr(event, "message", None)
    if message is None or isinstance(message, (str, bytes)):
        return None

    try:
        segments = list(message)
    except TypeError:
        return None

    parts: list[str] = []
    found_markdown = False
    for segment in segments:
        seg_type, data = _segment_type_and_data(segment)
        if seg_type == "markdown":
            content = data.get("content")
            if content is None:
                content = data.get("text")
            if isinstance(content, str):
                found_markdown = True
                parts.append(content)
        elif seg_type == "text":
            text = data.get("text")
            if isinstance(text, str):
                parts.append(text)
    if not found_markdown:
        return None
    return "".join(parts).strip()


def plaintext(event: Any) -> str:
    """提取消息纯文本，兼容各适配器的 MessageEvent。"""

    markdown_text = _markdown_plaintext(event)
    if markdown_text is not None:
        return markdown_text

    getter = getattr(event, "get_plaintext", None)
    if callable(getter):
        try:
            value = getter()
            if value is not None:
                return str(value)
        except (ValueError, TypeError, AttributeError, KeyError):
            pass

    getter = getattr(event, "get_message", None)
    if callable(getter):
        try:
            message = getter()
            extractor = getattr(message, "extract_plain_text", None)
            if callable(extractor):
                return extractor()
        except (ValueError, TypeError, AttributeError, KeyError):
            pass

    message = getattr(event, "message", None)
    if message is None:
        return ""
    extractor = getattr(message, "extract_plain_text", None)
    if callable(extractor):
        try:
            return extractor()
        except (ValueError, TypeError, AttributeError, KeyError):
            return ""
    return str(message)


def chat_ref(event: Any) -> ChatRef:
    """把事件归一化为 ChatRef。"""

    data = _milky_data(event)
    if data is not None:
        scene: Scene = "group" if data.message_scene == "group" else "private"
        return ChatRef(scene=scene, peer_id=int(data.peer_id))

    gid = getattr(event, "group_id", None)
    if gid is not None:
        return ChatRef(scene="group", peer_id=int(gid))
    return ChatRef(scene="private", peer_id=user_id(event))


def message_ref(event: Any) -> MessageRef | None:
    """把事件归一化为 MessageRef；不是消息事件时返回 None。"""

    data = _milky_data(event)
    if data is not None:
        return MessageRef(chat=chat_ref(event), seq=int(data.message_seq))

    value = getattr(event, "message_id", None)
    if value is None:
        value = getattr(event, "id", None)
    if value is None:
        return None

    try:
        seq = int(value)
    except (TypeError, ValueError):
        return None
    return MessageRef(chat=chat_ref(event), seq=seq)


def is_group_event(event: Any) -> bool:
    """是否群聊事件。"""

    return chat_ref(event).scene == "group"


def _is_message_event(event: Any) -> bool:
    """判断事件是否为消息事件；notice / request / meta 事件返回 False。"""
    get_type = getattr(event, "get_type", None)
    if callable(get_type):
        try:
            event_type = get_type()
        except (ValueError, TypeError, AttributeError):
            event_type = ""
        if isinstance(event_type, str) and event_type:
            return event_type == "message"

    post_type = getattr(event, "post_type", None)
    if isinstance(post_type, str) and post_type:
        return post_type == "message"

    # 测试或简化事件对象没有 get_type/post_type 时的兜底判断
    return _milky_data(event) is not None or getattr(event, "user_id", None) is not None


def receive(event: Any) -> Received | None:
    """把消息事件归一化为 ``Received``；非消息事件返回 ``None``。

    只做一次识别和取值，避免插件在多个帮助函数间重复解析事件。
    复用上面已有的帮助函数，保证解析逻辑只有一份。
    """

    if not _is_message_event(event):
        return None

    if _milky_data(event) is not None:
        adapter = "Milky"
    elif (
        getattr(event, "user_id", None) is not None
        or callable(getattr(event, "get_user_id", None))
    ):
        adapter = "OneBot V11"
    else:
        return None

    try:
        return Received(
            adapter=adapter,
            self_id=str(getattr(event, "self_id", "") or ""),
            user_id=user_id(event),
            group_id=group_id(event),
            nickname=nickname(event),
            text=plaintext(event),
            chat=chat_ref(event),
            message=message_ref(event),
            raw=event,
        )
    except (ValueError, TypeError, AttributeError, KeyError):
        return None
