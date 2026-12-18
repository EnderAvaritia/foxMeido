"""prase.py - 从消息中提取 Steam AppID 的辅助指令。"""

from __future__ import annotations

from nonebot import on_command
from nonebot.adapters import Message
from nonebot.params import CommandArg
from nonebot.rule import to_me

from plugins.message_reaction import reaction_cleanup
from plugins.protocol import send
from plugins.steam_utils import extract_steam_id, normalize_appid_text

prase = on_command("prase", rule=to_me())


@prase.handle()
async def handle_function(bot, event, message: Message = CommandArg()):
    cleanup = await reaction_cleanup(bot, event)
    try:
        appids: list[str] = []
        for word in normalize_appid_text(message.extract_plain_text()).split():
            appid = extract_steam_id(word)
            if appid and appid not in appids:
                appids.append(appid)
        if not appids:
            await send("未找到可识别的 Steam AppID 或商店链接", matcher=prase)
            return
        await send("\n".join(appids), matcher=prase)
    finally:
        if cleanup:
            await cleanup()
