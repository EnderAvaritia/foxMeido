"""
gate.py - AI 对话触发条件判断

仅在群聊 @机器人 且存在文本时放行；是否启用、群号白名单等由 ChatConfig 决定。
"""

from __future__ import annotations

from typing import Any

from plugins.protocol import receive

from .config import ChatConfig


def clean_question(raw: str) -> str:
    """清理用户问题文本（去掉首尾空白）。"""
    return (raw or "").strip()


def eligible_for_chat(event: Any, config: ChatConfig) -> bool:
    """判断事件是否应进入 AI 对话：群聊 + @机器人 + 有文本 + 已启用且在允许名单内。"""
    if not config.enabled:
        return False

    received = receive(event)
    if received is None or not received.is_group:
        return False

    is_tome = getattr(event, "is_tome", None)
    if not callable(is_tome) or not is_tome():
        return False

    if config.allow_groups and received.group_id not in config.allow_groups:
        return False

    return bool(clean_question(received.text))
