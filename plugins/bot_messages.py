"""bot_messages.py - 记录机器人已发送消息的来源。

用于判断引用回复的机器人消息来自插件（命令 / 自动触发）还是 AI 对话：
    plugin  命令插件、Steam 链接自动回复等
    chat    AI 对话回复

仅保存在进程内存（按会话限制条数与 TTL），重启后查不到来源；
调用方在未知来源时按旧行为处理。
"""

from __future__ import annotations

import threading
import time
from collections import OrderedDict
from typing import Any

SOURCE_PLUGIN = "plugin"
SOURCE_CHAT = "chat"

DEFAULT_TTL_SECONDS = 24 * 60 * 60
DEFAULT_MAX_PER_CHAT = 500

_lock = threading.Lock()
_records: OrderedDict[tuple[str, int], tuple[str, float]] = OrderedDict()


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def extract_message_id(result: Any) -> int | None:
    """从平台发送接口返回值提取消息 ID（OneBot message_id / Milky message_seq）。"""
    if result is None or isinstance(result, bool):
        return None
    if isinstance(result, dict):
        for key in ("message_id", "message_seq", "id"):
            value = _positive_int(result.get(key))
            if value is not None:
                return value
        return None
    for attr in ("message_id", "message_seq", "id"):
        value = _positive_int(getattr(result, attr, None))
        if value is not None:
            return value
    return None


def _prune_locked(now: float, ttl_seconds: float) -> None:
    cutoff = now - ttl_seconds
    expired = [key for key, (_, ts) in _records.items() if ts < cutoff]
    for key in expired:
        _records.pop(key, None)


def _trim_chat_locked(chat_id: str, max_per_chat: int) -> None:
    keys = [key for key in _records if key[0] == chat_id]
    overflow = len(keys) - max_per_chat
    for key in keys[: max(0, overflow)]:
        _records.pop(key, None)


def record_sent(
    chat_id: str,
    message_id: int | None,
    source: str,
    *,
    now: float | None = None,
    ttl_seconds: float = DEFAULT_TTL_SECONDS,
    max_per_chat: int = DEFAULT_MAX_PER_CHAT,
) -> bool:
    """登记一条机器人已发送消息的来源；无效参数返回 False。"""
    number = _positive_int(message_id)
    if not chat_id or number is None:
        return False
    current = time.time() if now is None else float(now)
    key = (str(chat_id), number)
    with _lock:
        _prune_locked(current, ttl_seconds)
        _records[key] = (str(source), current)
        _records.move_to_end(key)
        _trim_chat_locked(str(chat_id), max(1, int(max_per_chat)))
    return True


def lookup_source(
    chat_id: str,
    message_id: int | None,
    *,
    now: float | None = None,
    ttl_seconds: float = DEFAULT_TTL_SECONDS,
) -> str | None:
    """查询机器人已发送消息的来源；未知或已过期返回 None。"""
    number = _positive_int(message_id)
    if not chat_id or number is None:
        return None
    current = time.time() if now is None else float(now)
    with _lock:
        _prune_locked(current, ttl_seconds)
        entry = _records.get((str(chat_id), number))
        return entry[0] if entry is not None else None


def clear() -> None:
    """清空全部登记（主要供测试使用）。"""
    with _lock:
        _records.clear()
