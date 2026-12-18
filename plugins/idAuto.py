"""idAuto.py - 自动识别 Steam 商店链接并发送游戏详情。"""

from __future__ import annotations

from nonebot import on_startswith

from plugins.message_reaction import reaction_cleanup
from plugins.protocol import plaintext, send
from plugins.steam_store import send_game_detail
from plugins.steam_utils import extract_appids

steamGoods = on_startswith(
    ("https://store.steampowered.com/app/"),
    ignorecase=False,
    priority=20,
    block=True,
)


@steamGoods.handle()
async def handle_function(bot, event):
    cleanup = await reaction_cleanup(bot, event)
    try:
        appids = extract_appids(plaintext(event))
        if not appids:
            await send("你确定这是 Steam 商店游戏链接？", matcher=steamGoods)
            return
        for appid in appids:
            await send_game_detail(appid, steamGoods)
    finally:
        if cleanup:
            await cleanup()
