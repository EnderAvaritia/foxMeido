"""wish.py - 将游戏登记到 Steam 愿望单。"""

from __future__ import annotations

import asyncio
import datetime

import requests
from nonebot import on_command
from nonebot.adapters import Message
from nonebot.params import CommandArg

from plugins import config as cfg
from plugins.db import get_backend
from plugins.env_utils import get_proxies
from plugins.message_reaction import reaction_cleanup
from plugins.protocol import receive, send
from plugins.steam_utils import extract_steam_id, get_game_info

backend = get_backend()

wish = on_command("wish", aliases={"wish"}, priority=10, block=True)


def add_to_wishlist(appid: str | int, cookie: str) -> bool:
    """将指定 appid 的游戏加入 Steam 愿望单。"""
    url = "https://store.steampowered.com/api/addtowishlist"
    payload = {"appid": str(appid)}
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:146.0) "
            "Gecko/20100101 Firefox/146.0"
        ),
        "Accept-Encoding": "gzip, deflate, br, zstd",
        "Accept-Language": "en-US,en;q=0.5",
        "X-Requested-With": "XMLHttpRequest",
        "Origin": "https://store.steampowered.com",
        "Sec-GPC": "1",
        "Referer": "https://store.steampowered.com/",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-origin",
        "Cookie": cookie.strip(),
    }

    proxies = get_proxies()
    try:
        response = requests.post(
            url,
            data=payload,
            headers=headers,
            proxies=proxies,
            timeout=10,
            verify=not bool(proxies),
        )
    except requests.exceptions.RequestException:
        return False
    try:
        data = response.json()
    except ValueError:
        return False
    return bool(data.get("success", False))


@wish.handle()
async def handle_function(bot, event, args: Message = CommandArg()):
    cleanup = await reaction_cleanup(bot, event)
    try:
        received = receive(event)
        if received is None:
            return
        user_id = str(received.user_id)
        nickname = received.nickname
        arg_text = args.extract_plain_text().strip()

        game_id = extract_steam_id(arg_text)
        if not game_id and arg_text.isdigit():
            game_id = arg_text
        if not game_id:
            await send(
                f'你确定"{arg_text}"是商品的id？', matcher=wish, finish=True
            )
            return

        game_info = await asyncio.to_thread(get_game_info, game_id)
        if "error" in game_info:
            await send(f"游戏{game_id}数据获取出错，请反馈", matcher=wish, finish=True)
            return

        if cfg.STEAM_COOKIE:
            await asyncio.to_thread(add_to_wishlist, game_id, cfg.STEAM_COOKIE)

        account_record = await asyncio.to_thread(
            backend.get_record, "account", [("account", "eq", user_id)]
        )
        if "id" not in account_record:
            await send(
                f"请id为{user_id}的\n{nickname}先使用bind指令进行登记",
                matcher=wish,
                finish=True,
            )
            return

        wishlist_record = await asyncio.to_thread(
            backend.get_record,
            "wishlist",
            [("gameId", "eq", game_id), ("userId", "eq", user_id)],
        )

        if "id" in wishlist_record:
            update_payload = {
                "gameId": game_id,
                "gameName": game_info["game_name"],
                "releaseDate": game_info.get("release_date", ""),
            }
            updated = await asyncio.to_thread(
                backend.update_record, "wishlist", wishlist_record["id"], update_payload
            )
            if "error" not in updated and wishlist_record["id"] == updated.get("id"):
                await send(
                    f'id为{game_id}的游戏\n《{game_info["game_name"]}》\n'
                    f'已经在{wishlist_record.get("submitTime", "未知时间")}被你许过愿了',
                    matcher=wish,
                    finish=True,
                )
                return
            await send("更新愿望单记录失败，请稍后重试", matcher=wish, finish=True)
            return

        day_time = datetime.date.today().strftime("%Y-%m-%d")
        link = f"https://store.steampowered.com/app/{game_id}"
        create_payload = {
            "gameId": game_id,
            "gameName": game_info["game_name"],
            "userId": account_record["account"],
            "userName": account_record["nickname"],
            "steamId": account_record["steamId"],
            "Link": link,
            "submitTime": day_time,
            "publisher": game_info.get("publisher", ""),
            "releaseDate": game_info.get("release_date", ""),
        }
        record_result = await asyncio.to_thread(
            backend.create_record, "wishlist", create_payload
        )
        if "id" not in record_result:
            await send("登记阶段出现未知错误，请反馈", matcher=wish, finish=True)
            return
        await send(
            f'id为{user_id}的用户{nickname}\n'
            f'对id为{game_id}的游戏《{game_info["game_name"]}》\n'
            f'成功登记为第{record_result["id"]}个许愿\n'
            f'预计发行日期为：{game_info.get("release_date", "未知")}',
            matcher=wish,
            finish=True,
        )
    finally:
        if cleanup:
            await cleanup()
