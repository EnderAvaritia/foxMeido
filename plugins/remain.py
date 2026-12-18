"""remain.py - 剩余游戏份数登记与查询。"""

from __future__ import annotations

import asyncio
import re

from nonebot import on_command
from nonebot.adapters import Message
from nonebot.params import CommandArg

from plugins.db import get_backend
from plugins.message_reaction import reaction_cleanup
from plugins.protocol import send
from plugins.steam_utils import extract_steam_id, get_game_info

backend = get_backend()

remain = on_command("remain", aliases={"remain"}, priority=10, block=True)


@remain.handle()
async def handle_function(bot, event, args: Message = CommandArg()):
    cleanup = await reaction_cleanup(bot, event)
    try:
        arg_text = args.extract_plain_text().strip()

        if not arg_text:
            try:
                data = await asyncio.to_thread(
                    backend.get_records,
                    "remain",
                    [("canBeClaimed", "gt", 0)],
                    sort="created_at",
                )
                if "error" in data:
                    await send(f"查询出错: {data['error']}", matcher=remain, finish=True)
                    return
                games = data.get("list", [])
                if not games:
                    await send("当前没有可领取的游戏", matcher=remain, finish=True)
                    return
                lines = []
                for game in games:
                    count = int(game.get("canBeClaimed", 0))
                    lines.append(f"《{game.get('gameName', '未知游戏')}》剩余{count}个")
                await send("\r\n".join(lines), matcher=remain, finish=True)
                return
            except Exception as exc:  # noqa: BLE001 - 面向用户的查询错误
                await send(
                    f"查询可领取游戏时出错: {exc}", matcher=remain, finish=True
                )
                return

        parts = arg_text.split()
        game_id = extract_steam_id(parts[0])
        if not game_id and re.match(r"^\d+$", parts[0]):
            game_id = parts[0]
        if not game_id:
            await send(
                "未检测到有效的游戏ID，请提供Steam游戏ID或Steam商店链接",
                matcher=remain,
                finish=True,
            )
            return

        existing = await asyncio.to_thread(
            backend.get_record, "remain", [("gameId", "eq", game_id)]
        )

        if len(parts) == 1:
            if "id" in existing:
                remaining = existing["totalCount"] - existing["getedCount"]
                await send(
                    f"游戏《{existing['gameName']}》(ID: {game_id}) 当前领取情况：\n"
                    f"总份数: {existing['totalCount']}\n"
                    f"已领取份数: {existing['getedCount']}\n"
                    f"剩余可领取: {remaining}\n"
                    f"记录ID: {existing['id']}",
                    matcher=remain,
                    finish=True,
                )
                return
            info = await asyncio.to_thread(get_game_info, game_id)
            name = info.get("game_name") or f"ID: {game_id}"
            await send(
                f"游戏《{name}》(ID: {game_id}) 尚未登记剩余份数",
                matcher=remain,
                finish=True,
            )
            return

        try:
            count = int(parts[1])
            if count <= 0:
                await send("份数必须大于0", matcher=remain, finish=True)
                return
        except ValueError:
            await send("份数必须是整数", matcher=remain, finish=True)
            return

        info = await asyncio.to_thread(get_game_info, game_id)
        if "error" in info:
            await send(
                f"游戏{game_id}数据获取出错：{info['error']}",
                matcher=remain,
                finish=True,
            )
            return
        if not info.get("game_name"):
            await send(
                f"无法获取游戏{game_id}的名称，请检查游戏ID是否正确",
                matcher=remain,
                finish=True,
            )
            return

        if "id" in existing:
            new_total = count
            payload = {
                "gameId": game_id,
                "gameName": info["game_name"],
                "totalCount": new_total,
                "getedCount": existing["getedCount"],
                "canBeClaimed": new_total - existing["getedCount"],
            }
            result = await asyncio.to_thread(
                backend.update_record, "remain", existing["id"], payload
            )
            if "id" in result:
                await send(
                    f"游戏《{info['game_name']}》(ID: {game_id}) 的剩余份数已更新\n"
                    f"原总份数: {existing['totalCount']}\n"
                    f"现总份数: {new_total}\n"
                    f"已领取份数: {existing['getedCount']}\n"
                    f"剩余可领取: {new_total - existing['getedCount']}",
                    matcher=remain,
                    finish=True,
                )
            else:
                await send("更新记录失败，请检查网络或配置", matcher=remain, finish=True)
            return

        payload = {
            "gameId": game_id,
            "gameName": info["game_name"],
            "totalCount": count,
            "getedCount": 0,
            "canBeClaimed": count,
        }
        result = await asyncio.to_thread(backend.create_record, "remain", payload)
        if "id" in result:
            await send(
                f"游戏《{info['game_name']}》(ID: {game_id}) 已成功登记\n"
                f"总份数: {count}\n"
                f"已领取份数: 0\n"
                f"剩余可领取: {count}\n"
                f"记录ID: {result['id']}",
                matcher=remain,
                finish=True,
            )
        else:
            await send("创建记录失败，请检查网络或配置", matcher=remain, finish=True)
    finally:
        if cleanup:
            await cleanup()
