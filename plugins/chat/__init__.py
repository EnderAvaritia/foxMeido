"""
chat - 群聊 @ 兜底 AI 对话

当群友通过 @机器人 或机器人昵称唤醒、且消息没有被任何插件响应时，
进入 AI 对话流程。matcher 优先级设为 99（所有命令插件为 1~20 且 block=True），
因此只有前面的插件都没有拦截时才轮到本插件。

默认关闭（CHAT_ENABLED=false）；@ 唤醒与昵称唤醒也各有独立开关，
默认都关闭，需显式开启 CHAT_WAKE_AT_ENABLED / CHAT_WAKE_NAME_ENABLED。
配置见 plugins/chat/config.py / .env.example。

模块结构：
    config.py  配置读取
    gate.py    触发条件判断
    store.py   会话历史存储（独立 SQLite）
    llm.py     OpenAI-compatible 调用与回复生成
    __init__.py NoneBot matcher 与事件处理
"""

from __future__ import annotations

import asyncio
import threading

from nonebot import on_message
from nonebot.adapters import Event
from nonebot.log import logger

from plugins.protocol import image, receive, send, text

from .config import get_chat_config
from .gate import clean_question, eligible_for_chat
from .llm import generate_reply

# 同一会话（群）串行处理，避免并发请求打乱上下文
_chat_locks: dict[str, asyncio.Lock] = {}
_chat_locks_guard = threading.Lock()
_warned_not_ready = False


def _get_lock(key: str) -> asyncio.Lock:
    """按会话维度取得 asyncio.Lock（惰性创建）。"""
    with _chat_locks_guard:
        lock = _chat_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            _chat_locks[key] = lock
        return lock


async def _chat_rule(event: Event) -> bool:
    """仅当功能开启且为群聊 @机器人 消息时匹配。"""
    return eligible_for_chat(event, get_chat_config())


chat_fallback = on_message(rule=_chat_rule, priority=99, block=False)


@chat_fallback.handle()
async def handle_chat(event: Event) -> None:
    global _warned_not_ready

    config = get_chat_config()
    received = receive(event)
    if received is None:
        return

    question = clean_question(received.text)
    if not question:
        return

    if not config.ready:
        if not _warned_not_ready:
            _warned_not_ready = True
            logger.warning("CHAT_ENABLED=true 但 AI 对话配置不完整，已跳过")
        return

    session = f"group-{received.group_id}"
    reply_text = "❌ AI 回复失败，请稍后重试。"
    images: list[bytes] = []
    try:
        async with _get_lock(session):
            result = await generate_reply(
                config,
                session,
                received.nickname,
                question,
                user_key=str(received.user_id),
            )
        reply_text = result.text
        images = result.images
    except Exception as exc:  # noqa: BLE001 - 兜底避免 handler 崩溃导致无回音
        logger.error("AI 对话调用失败: {}: {}", type(exc).__name__, exc)

    message = text("")
    if reply_text:
        message += text(reply_text)
    for index, data in enumerate(images):
        if reply_text or index > 0:
            message += text("\n")
        message += image(raw=data)
    await send(message, matcher=chat_fallback, finish=True)
