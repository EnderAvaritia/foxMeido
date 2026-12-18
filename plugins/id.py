"""id.py - Steam 游戏详情命令。"""

from __future__ import annotations

from nonebot import on_command
from nonebot.adapters import Message
from nonebot.params import CommandArg

from plugins.message_reaction import reaction_cleanup
from plugins.protocol import send
from plugins.steam_store import resolve_appid, send_game_detail
from plugins.steam_utils import normalize_appid_text

steamGoods = on_command(
    "steamGoods",
    aliases={"steam", "查商店", "id"},
    priority=10,
    block=True,
)


@steamGoods.handle()
async def handle_function(bot, event, args: Message = CommandArg()):
    cleanup = await reaction_cleanup(bot, event)
    try:
        tokens = normalize_appid_text(args.extract_plain_text()).split()
        for token in tokens:
            appid = resolve_appid(token)
            if appid is None:
                await send(f'你确定"{token}"是商品的id？', matcher=steamGoods)
                continue
            await send_game_detail(appid, steamGoods)
    finally:
        if cleanup:
            await cleanup()
