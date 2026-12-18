"""queryWishlist.py - 查询 wishlist 表中的许愿记录。"""

from __future__ import annotations

import asyncio

from nonebot import on_command
from nonebot.adapters import Message
from nonebot.params import CommandArg

from plugins.db import get_backend
from plugins.message_reaction import reaction_cleanup
from plugins.protocol import send
from plugins.steam_utils import extract_steam_id

backend = get_backend()

queryWishlist = on_command(
    "queryWishlist",
    aliases={"queryWish", "qwish"},
    priority=10,
    block=True,
)


def format_wishlist_response(data: dict) -> str:
    """格式化 wishlist 查询结果。"""
    if "error" in data:
        return f"查询失败: {data['error']}"
    if "list" not in data or not data["list"]:
        return "未找到相关许愿记录"

    game_name = data["list"][0].get("gameName", "未知游戏")
    lines = [f"《{game_name}》", ""]
    for idx, item in enumerate(data["list"], start=1):
        lines.append(
            f"{item.get('userName', '未知用户')}在"
            f"{item.get('submitTime', '未知时间')}第{idx}个请求"
        )
    total = data.get("pageInfo", {}).get("totalRows", 0)
    lines.append(f"\r\n共找到 {total} 条记录")
    return "\r\n".join(lines)


@queryWishlist.handle()
async def handle_function(bot, event, args: Message = CommandArg()):
    cleanup = await reaction_cleanup(bot, event)
    try:
        input_text = args.extract_plain_text().strip()
        if not input_text:
            await send(
                "请输入游戏ID，格式: queryWishlist [gameId]",
                matcher=queryWishlist,
                finish=True,
            )
            return

        game_id = extract_steam_id(input_text) or input_text
        records_data = await asyncio.to_thread(
            backend.get_records,
            "wishlist",
            [("gameId", "eq", game_id)],
            sort="submitTime",
        )
        await send(format_wishlist_response(records_data), matcher=queryWishlist, finish=True)
    finally:
        if cleanup:
            await cleanup()
