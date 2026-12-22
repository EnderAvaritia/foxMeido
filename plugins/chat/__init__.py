"""
chat - 群聊 @ 兜底 AI 对话

当群友通过 @机器人、机器人昵称或引用回复机器人消息唤醒，且消息没有被
任何插件响应时，进入 AI 对话流程。matcher 优先级设为 99（所有命令插件为
1~20 且 block=True），因此只有前面的插件都没有拦截时才轮到本插件。

默认关闭（CHAT_ENABLED=false）；@ / 昵称 / 回复唤醒各有独立开关，默认都
关闭，需显式开启 CHAT_WAKE_AT_ENABLED / CHAT_WAKE_NAME_ENABLED /
CHAT_WAKE_REPLY_ENABLED。配置见 plugins/chat/config.py / .env.example。

模块结构：
    config.py  配置读取
    gate.py    触发条件判断
    context.py 引用消息 / 图片上下文提取
    history_images.py 历史消息图片恢复（引用/近期追问/归档）
    limits.py  冷却 / 会话锁 / 并发限制
    tools.py   工具注册表
    store.py   会话历史存储（独立 SQLite）
    llm.py     OpenAI-compatible 调用与回复生成
    markdown_image.py Markdown 转 PNG 图片（Playwright）
    __init__.py NoneBot matcher 与事件处理
"""

from __future__ import annotations

import math

from nonebot import on_message
from nonebot.adapters import Event
from nonebot.log import logger

from plugins.bot_messages import SOURCE_CHAT
from plugins.message_reaction import reaction_cleanup
from plugins.protocol import (
    FileAttachment,
    SendError,
    image,
    markdown,
    receive,
    send,
    send_file,
    text,
)
from plugins.protocol.media import (
    event_segments,
    image_segments,
    reply_message_id,
    reply_segments,
)

from .config import get_chat_config
from .context import (
    extract_current_image_urls,
    extract_image_urls,
    extract_quoted_text,
    extract_text_urls,
    image_bytes_to_data_urls,
    load_image_data_urls,
    load_image_link_bytes,
)
from .files import (
    incoming_file_segments,
    load_incoming_files,
    load_recent_file_contexts,
)
from .gate import clean_question, eligible_for_chat
from .history_images import (
    load_recent_image_data_urls,
    load_reply_image_data_urls,
)
from .limits import CooldownLimiter, LoopSemaphorePool, SessionLockPool
from .llm import generate_reply
from .markdown_image import needs_markdown_render, render_markdown_image

_chat_cooldowns = CooldownLimiter()
_chat_session_locks = SessionLockPool()
_chat_semaphores = LoopSemaphorePool()
_warned_not_ready = False


async def _chat_rule(event: Event) -> bool:
    """仅当功能开启且为群聊唤醒消息时匹配。"""
    return eligible_for_chat(event, get_chat_config())


chat_fallback = on_message(rule=_chat_rule, priority=99, block=False)


async def _send_generated_files(
    files: list[FileAttachment], chat_ref, bot
) -> bool:
    """依次上传 AI 生成的文件；任一失败时记录日志并返回 False。"""
    all_sent = True
    for attachment in files:
        try:
            sent = await send_file(attachment, target=chat_ref, bot=bot)
        except Exception as exc:  # noqa: BLE001 - 文件发送失败不影响后续文件
            logger.warning(
                "发送生成文件失败 name={}: {}: {}",
                attachment.name,
                type(exc).__name__,
                exc,
            )
            all_sent = False
            continue
        if not sent:
            logger.warning("发送生成文件失败 name={}: 无可用 Bot", attachment.name)
            all_sent = False
    return all_sent


@chat_fallback.handle()
async def handle_chat(bot, event: Event) -> None:
    global _warned_not_ready

    received = receive(event)
    if received is None:
        return

    cleanup = await reaction_cleanup(bot, event)
    try:
        config = get_chat_config()
        question = clean_question(received.text)
        own_image_urls = extract_current_image_urls(event)
        image_urls = extract_image_urls(event)
        incoming_files = (
            incoming_file_segments(event) if config.file_read_enabled else []
        )
        if not question:
            has_image = bool(
                image_urls
                or image_segments(event_segments(event))
                or image_segments(reply_segments(event))
            )
            has_file = bool(incoming_files)
            if not (has_image or has_file):
                return
            if has_image and has_file:
                question = "请阅读这条消息中的图片和文件"
            elif has_file:
                # 纯文件唤醒时给模型一个默认问题
                question = (
                    "请阅读这个文件"
                    if len(incoming_files) <= 1
                    else "请阅读这些文件"
                )
            else:
                # 纯图片唤醒时给模型一个默认问题
                image_count = len(own_image_urls) or len(image_urls)
                question = "请看这张图片" if image_count <= 1 else "请看这些图片"

        if not config.ready:
            if not _warned_not_ready:
                _warned_not_ready = True
                logger.warning("CHAT_ENABLED=true 但 AI 对话配置不完整，已跳过")
            return

        if len(question) > config.max_input:
            await send(
                f"问题太长，请控制在 {config.max_input} 个字符以内。",
                matcher=chat_fallback,
                finish=True,
                source=SOURCE_CHAT,
            )
            return

        remaining = _chat_cooldowns.check(
            str(received.user_id), config.user_cooldown_seconds
        )
        if remaining > 0:
            await send(
                f"⏳ 发言太快，请 {math.ceil(remaining)} 秒后再试。",
                matcher=chat_fallback,
                finish=True,
                source=SOURCE_CHAT,
            )
            return

        session = f"group-{received.group_id}"
        quoted_text = extract_quoted_text(event)
        reply_seq = reply_message_id(event)
        chat_ref = received.chat
        chat_id = f"{chat_ref.scene}:{chat_ref.peer_id}"
        if image_urls and not config.vision_enabled:
            quoted_text = (
                f"{quoted_text}\n\n[用户发送了 {len(image_urls)} 张图片，但当前未启用图片理解]"
                if quoted_text
                else f"[用户发送了 {len(image_urls)} 张图片，但当前未启用图片理解]"
            )
        linked_images: list[tuple[bytes, str]] = []
        if config.image_link_enabled:
            link_urls = extract_text_urls(
                question, limit=config.image_link_max_images
            )
            if link_urls:
                try:
                    linked_images = await load_image_link_bytes(
                        link_urls,
                        max_images=config.image_link_max_images,
                        max_bytes=config.image_link_max_bytes,
                        timeout=config.image_link_timeout_seconds,
                    )
                except Exception as exc:  # noqa: BLE001 - 图片链接失败不影响对话
                    logger.warning(
                        "下载图片链接失败: {}: {}", type(exc).__name__, exc
                    )
        linked_image_bytes = [content for content, _ in linked_images]
        reply_text = "❌ AI 回复失败，请稍后重试。"
        images: list[bytes] = list(linked_image_bytes)
        generated_files: list[FileAttachment] = []
        try:
            semaphore = _chat_semaphores.get(config.max_concurrent)
            async with semaphore:
                async with _chat_session_locks.hold(session):
                    image_data_urls: list[str] = []
                    if config.vision_enabled:
                        if own_image_urls:
                            image_data_urls = await load_image_data_urls(
                                own_image_urls,
                                max_images=config.vision_max_images,
                                max_bytes=config.vision_max_image_bytes,
                                timeout=config.vision_timeout_seconds,
                            )
                        if (
                            reply_seq is not None
                            and len(image_data_urls) < config.vision_max_images
                        ):
                            try:
                                reply_images = await load_reply_image_data_urls(
                                    bot,
                                    event,
                                    chat=chat_ref,
                                    chat_id=chat_id,
                                    message_seq=reply_seq,
                                    max_images=config.vision_max_images
                                    - len(image_data_urls),
                                    max_bytes=config.vision_max_image_bytes,
                                    timeout=config.vision_timeout_seconds,
                                )
                            except Exception as exc:  # noqa: BLE001 - 引用图片失败不影响对话
                                logger.warning(
                                    "读取引用消息图片失败: {}: {}",
                                    type(exc).__name__,
                                    exc,
                                )
                                reply_images = []
                            if reply_images:
                                image_data_urls.extend(reply_images)
                                if "图片" not in quoted_text:
                                    note = f"[引用消息包含图片 {len(reply_images)} 张]"
                                    quoted_text = (
                                        f"{quoted_text}\n{note}"
                                        if quoted_text
                                        else note
                                    )
                        if (
                            reply_seq is None
                            and not image_data_urls
                            and not own_image_urls
                        ):
                            try:
                                recent_images, recent_seq = (
                                    await load_recent_image_data_urls(
                                        bot,
                                        chat=chat_ref,
                                        chat_id=chat_id,
                                        user_id=received.user_id,
                                        question=question,
                                        max_images=config.vision_max_images,
                                        max_bytes=config.vision_max_image_bytes,
                                        timeout=config.vision_timeout_seconds,
                                    )
                                )
                            except Exception as exc:  # noqa: BLE001 - 近期图片恢复失败不影响对话
                                logger.warning(
                                    "恢复近期图片失败: {}: {}",
                                    type(exc).__name__,
                                    exc,
                                )
                                recent_images, recent_seq = [], None
                            if recent_images:
                                image_data_urls.extend(recent_images)
                                note = (
                                    f"[附带图片来自用户刚才发送的历史消息 #{recent_seq}]"
                                    if recent_seq is not None
                                    else "[附带图片来自用户刚才发送的历史消息]"
                                )
                                quoted_text = (
                                    f"{quoted_text}\n{note}"
                                    if quoted_text
                                    else note
                                )
                    if config.vision_enabled and linked_images:
                        remaining = max(
                            0, config.vision_max_images - len(image_data_urls)
                        )
                        if remaining > 0:
                            image_data_urls.extend(
                                image_bytes_to_data_urls(
                                    linked_images[:remaining]
                                )
                            )
                    file_context = ""
                    file_summary = ""
                    if config.file_read_enabled and incoming_files:
                        try:
                            file_context, file_summary = (
                                await load_incoming_files(
                                    bot,
                                    event,
                                    chat_ref,
                                    max_files=config.file_max_files,
                                    max_bytes=config.file_max_bytes,
                                    max_chars=config.file_max_chars,
                                    timeout=config.file_timeout_seconds,
                                )
                            )
                        except Exception as exc:  # noqa: BLE001 - 文件读取失败不影响对话
                            logger.warning(
                                "读取用户文件失败: {}: {}",
                                type(exc).__name__,
                                exc,
                            )
                    elif config.file_read_enabled:
                        try:
                            file_context, file_summary = (
                                await load_recent_file_contexts(
                                    bot,
                                    chat=chat_ref,
                                    chat_id=chat_id,
                                    user_id=received.user_id,
                                    question=question,
                                    max_files=config.file_max_files,
                                    max_bytes=config.file_max_bytes,
                                    max_chars=config.file_max_chars,
                                    timeout=config.file_timeout_seconds,
                                )
                            )
                        except Exception as exc:  # noqa: BLE001 - 近期文件恢复失败不影响对话
                            logger.warning(
                                "恢复近期文件失败: {}: {}",
                                type(exc).__name__,
                                exc,
                            )
                    result = await generate_reply(
                        config,
                        session,
                        received.nickname,
                        question,
                        user_key=str(received.user_id),
                        quoted_text=quoted_text,
                        file_context=file_context,
                        file_summary=file_summary,
                        image_data_urls=image_data_urls,
                        bot=bot,
                    )
            reply_text = result.text
            images = linked_image_bytes + result.images
            generated_files = list(getattr(result, "files", []) or [])
        except Exception as exc:  # noqa: BLE001 - 兜底避免 handler 崩溃导致无回音
            logger.error("AI 对话调用失败: {}: {}", type(exc).__name__, exc)

        if (
            config.markdown_image_enabled
            and reply_text
            and not images
            and needs_markdown_render(
                reply_text, min_chars=config.markdown_image_min_chars
            )
        ):
            rendered = await render_markdown_image(reply_text)
            if rendered:
                await send(
                    image(raw=rendered),
                    matcher=chat_fallback,
                    finish=not generated_files,
                    source=SOURCE_CHAT,
                )
                if generated_files:
                    ok = await _send_generated_files(
                        generated_files, chat_ref, bot
                    )
                    if not ok:
                        await send(
                            text("文件发送失败，请稍后重试。"),
                            matcher=chat_fallback,
                            source=SOURCE_CHAT,
                        )
                return

        if config.markdown_enabled and reply_text and not images:
            try:
                await send(
                    markdown(reply_text),
                    matcher=chat_fallback,
                    finish=not generated_files,
                    source=SOURCE_CHAT,
                )
            except SendError:
                await send(
                    text(reply_text),
                    matcher=chat_fallback,
                    finish=not generated_files,
                    source=SOURCE_CHAT,
                )
            if generated_files:
                ok = await _send_generated_files(generated_files, chat_ref, bot)
                if not ok:
                    await send(
                        text("文件发送失败，请稍后重试。"),
                        matcher=chat_fallback,
                        source=SOURCE_CHAT,
                    )
            return

        message = text("")
        if reply_text:
            message += text(reply_text)
        for index, data in enumerate(images):
            if reply_text or index > 0:
                message += text("\n")
            message += image(raw=data)
        await send(
            message,
            matcher=chat_fallback,
            finish=not generated_files,
            source=SOURCE_CHAT,
        )
        if generated_files:
            ok = await _send_generated_files(generated_files, chat_ref, bot)
            if not ok:
                await send(
                    text("文件发送失败，请稍后重试。"),
                    matcher=chat_fallback,
                    source=SOURCE_CHAT,
                )
    finally:
        if cleanup:
            await cleanup()
