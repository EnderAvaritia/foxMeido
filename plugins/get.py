"""get.py - 登记游戏领取记录。"""

from __future__ import annotations

import asyncio
import datetime

from nonebot import on_command
from nonebot.adapters import Message
from nonebot.params import CommandArg

from plugins import config as cfg
from plugins.db import get_backend
from plugins.message_reaction import reaction_cleanup
from plugins.protocol import receive, send
from plugins.steam_utils import extract_steam_id, get_game_info

backend = get_backend()

get = on_command("get", aliases={"get"}, priority=10, block=True)


@get.handle()
async def handle_function(bot, event, args: Message = CommandArg()):
    cleanup = await reaction_cleanup(bot, event)
    try:
        args_str = args.extract_plain_text().strip()
        params = args_str.split()
        received = receive(event)
        if received is None:
            return

        if len(params) == 2:
            good_id_str = params[0]
            try:
                user_id = int(params[1])
            except ValueError:
                await send(
                    f"用户ID格式错误：{params[1]}", matcher=get, finish=True
                )
                return
        elif len(params) == 1:
            good_id_str = params[0]
            user_id = received.user_id
        else:
            await send(
                "参数错误！用法：\n1. get <商品ID> - 为自己登记\n"
                "2. get <商品ID> <用户ID> - 为指定用户登记",
                matcher=get,
                finish=True,
            )
            return

        good_id = extract_steam_id(good_id_str)
        if not good_id:
            await send(f'你确定"{good_id_str}"是商品的id？', matcher=get, finish=True)
            return

        game_info = await asyncio.to_thread(get_game_info, good_id)
        if "error" in game_info:
            await send(f"游戏{good_id}数据获取出错，请反馈", matcher=get, finish=True)
            return

        remain_record = None
        if cfg.CHECK_REMAIN:
            remain_record = await asyncio.to_thread(
                backend.get_record, "remain", [("gameId", "eq", good_id)]
            )
            if "id" not in remain_record:
                await send(
                    f'id为{good_id}的游戏\n《{game_info["game_name"]}》尚未收录\n请联系厂商',
                    matcher=get,
                    finish=True,
                )
                return
            if remain_record["getedCount"] >= remain_record["totalCount"]:
                await send(
                    f'id为{good_id}的游戏\n《{game_info["game_name"]}》已领取完毕\n无剩余',
                    matcher=get,
                    finish=True,
                )
                return

        account_record = await asyncio.to_thread(
            backend.get_record, "account", [("account", "eq", user_id)]
        )
        if "id" not in account_record:
            await send(
                f"用户ID {user_id} 尚未绑定，请先使用bind指令进行登记",
                matcher=get,
                finish=True,
            )
            return

        existing_record = await asyncio.to_thread(
            backend.get_record,
            "records",
            [("gameId", "eq", good_id), ("userId", "eq", user_id)],
        )
        if "id" in existing_record:
            await send(
                f'用户ID {user_id} (昵称: {account_record["nickname"]})\n'
                f'已经登记过游戏ID {good_id}《{game_info["game_name"]}》\n'
                f'登记ID: {existing_record["id"]}',
                matcher=get,
                finish=True,
            )
            return

        day_time = datetime.date.today().strftime("%Y-%m-%d")
        link = (
            f'https://steamcommunity.com/profiles/'
            f'{account_record["steamId"]}/recommended/{good_id}'
        )
        record_payload = {
            "gameId": good_id,
            "gameName": game_info["game_name"],
            "userId": account_record["account"],
            "userName": account_record["nickname"],
            "steamId": account_record["steamId"],
            "Link": link,
            "getTime": day_time,
            "publisher": game_info.get("publisher", ""),
        }
        record_result = await asyncio.to_thread(
            backend.create_record, "records", record_payload
        )
        if "id" not in record_result:
            await send("登记阶段出现未知错误，请反馈", matcher=get, finish=True)
            return

        if cfg.CHECK_REMAIN and remain_record is not None:
            remaining = (
                remain_record["totalCount"] - remain_record["getedCount"] - 1
            )
            remain_payload = {
                "gameId": good_id,
                "gameName": game_info["game_name"],
                "totalCount": remain_record["totalCount"],
                "getedCount": remain_record["getedCount"] + 1,
                "canBeClaimed": remaining,
            }
            remain_result = await asyncio.to_thread(
                backend.update_record, "remain", remain_record["id"], remain_payload
            )
            if "id" in remain_result:
                await send(
                    f'用户ID {user_id} (昵称: {account_record["nickname"]})\n'
                    f'对游戏ID {good_id}《{game_info["game_name"]}》\n'
                    f'成功登记为第{record_result["id"]}个结果\n'
                    f"游戏剩余{remaining}个",
                    matcher=get,
                    finish=True,
                )
                return
            await send("更新剩余份数失败，请反馈", matcher=get, finish=True)
            return

        await send(
            f'用户ID {user_id} (昵称: {account_record["nickname"]})\n'
            f'对游戏ID {good_id}《{game_info["game_name"]}》\n'
            f'成功登记为第{record_result["id"]}个结果',
            matcher=get,
            finish=True,
        )
    finally:
        if cleanup:
            await cleanup()
