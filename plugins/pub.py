from nonebot import on_command
from nonebot.adapters import Message
from nonebot.params import CommandArg
from nonebot.rule import to_me

from plugins.message_reaction import reaction_cleanup
from plugins.protocol import send
from plugins.steam_publisher import build_publisher_message, extract_publisher

steamPublishers = on_command(
    "steamPublishers",
    rule=to_me(),
    aliases={"pub"},
    priority=10,
    block=True,
)


@steamPublishers.handle()
async def handle_function(bot, event, args: Message = CommandArg()):
    cleanup = await reaction_cleanup(bot, event)
    try:
        publisher = extract_publisher(args.extract_plain_text())
        if not publisher:
            await send("你确定这是发行商的页面？", matcher=steamPublishers)
            return
        result = await build_publisher_message(publisher)
        await send(result, matcher=steamPublishers)
    finally:
        if cleanup:
            await cleanup()
