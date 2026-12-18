"""
paint - AI 生图命令

用法：
    /paint <提示词>    生成图片并发送（别名：画图 / 绘画）

配置见 plugins/paint/config.py 与 .env.example，默认关闭（PAINT_ENABLED=false）。
"""

from __future__ import annotations

from nonebot import on_command
from nonebot.adapters import Message
from nonebot.log import logger
from nonebot.params import CommandArg

from plugins.message_reaction import reaction_cleanup
from plugins.protocol import image, receive, send
from plugins.protocol import text as text_message

from .config import get_paint_config
from .service import PaintError, generate_for_user

paint_cmd = on_command("paint", aliases={"画图", "绘画"}, priority=10, block=True)


@paint_cmd.handle()
async def handle_paint(bot, event, args: Message = CommandArg()):
    cleanup = await reaction_cleanup(bot, event)
    try:
        config = get_paint_config()
        raw = args.extract_plain_text().strip()

        if not config.enabled:
            await send(
                text_message("AI 生图功能未启用（可在 .env 中设置 PAINT_ENABLED=true）"),
                matcher=paint_cmd,
                finish=True,
            )
        if not config.ready:
            await send(
                text_message("AI 生图配置不完整：请设置 PAINT_API_KEY / PAINT_MODEL"),
                matcher=paint_cmd,
                finish=True,
            )
        if not raw:
            await send(
                text_message("用法：paint <提示词>，例：paint 一只在雨中的橘猫"),
                matcher=paint_cmd,
                finish=True,
            )

        received = receive(event)
        user_key = str(received.user_id) if received is not None else "unknown"

        await send(text_message("🎨 正在生成图片，请稍候…"), matcher=paint_cmd)
        try:
            data = await generate_for_user(config, user_key, raw)
        except PaintError as exc:
            await send(text_message(f"❌ {exc}"), matcher=paint_cmd, finish=True)
        except Exception as exc:  # noqa: BLE001 - 兜底避免 handler 崩溃导致无回音
            logger.error("生图失败: {}: {}", type(exc).__name__, exc)
            await send(text_message("❌ 图片生成失败，请稍后重试。"), matcher=paint_cmd, finish=True)

        await send(image(raw=data), matcher=paint_cmd, finish=True)
    finally:
        if cleanup:
            await cleanup()
