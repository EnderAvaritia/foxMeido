from nonebot import on_startswith

from plugins.message_reaction import reaction_cleanup
from plugins.protocol import plaintext, send
from plugins.steam_publisher import build_publisher_message, extract_publisher

steamPublishersAuto = on_startswith(
    ("https://store.steampowered.com/publisher/"),
    ignorecase=False,
    priority=20,
    block=True,
)


@steamPublishersAuto.handle()
async def handle_function(bot, event):
    cleanup = await reaction_cleanup(bot, event)
    try:
        publisher = extract_publisher(plaintext(event))
        if not publisher:
            await send("你确定这是发行商的页面？", matcher=steamPublishersAuto)
            return
        result = await build_publisher_message(publisher)
        await send(result, matcher=steamPublishersAuto)
    finally:
        if cleanup:
            await cleanup()
