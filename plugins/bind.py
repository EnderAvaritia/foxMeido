"""bind.py - 绑定 Steam ID 到 QQ 账号。"""

from __future__ import annotations

import asyncio
import re

from nonebot import on_command

from plugins.db import get_backend
from plugins.message_reaction import reaction_cleanup
from plugins.protocol import receive, send

backend = get_backend()

bind = on_command("bind", aliases={"bind"}, priority=10, block=True)


@bind.handle()
async def handle_function(bot, event):
    cleanup = await reaction_cleanup(bot, event)
    try:
        msg = receive(event)
        if msg is None:
            return
        user_id = str(msg.user_id)
        sender_name = msg.nickname

        record = await asyncio.to_thread(
            backend.get_record, "account", [("account", "eq", user_id)]
        )

        steam_matches = re.findall(
            r"(?<=steamcommunity.com/profiles/)(\d+)|(\d{15,20})", msg.text
        )
        if not steam_matches:
            await send(
                "未检测到有效的Steam ID，需要的是那个16位左右的那个。",
                matcher=bind,
                finish=True,
            )
            return
        steam_id = tuple(item for item in steam_matches[0] if item)[0]

        payload = {
            "account": user_id,
            "steamId": steam_id,
            "nickname": sender_name,
        }
        if "id" not in record:
            result = await asyncio.to_thread(backend.create_record, "account", payload)
            if "error" in result:
                await send(f"登记失败：{result['error']}", matcher=bind, finish=True)
                return
            await send(
                f"{sender_name}用户的id：{user_id}\n{steam_id}\n"
                f"已被登记为第{result['id']}个结果",
                matcher=bind,
                finish=True,
            )
            return

        result = await asyncio.to_thread(
            backend.update_record, "account", record["id"], payload
        )
        if "error" not in result and record["id"] == result.get("id"):
            await send(
                f"{sender_name}用户的id：{user_id}\n{steam_id}已被更新",
                matcher=bind,
                finish=True,
            )
        else:
            await send("出现错误，请反馈", matcher=bind, finish=True)
    finally:
        if cleanup:
            await cleanup()
