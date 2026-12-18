"""unreported.py - 输出 records 表中未报告的项目。"""

from __future__ import annotations

import asyncio
import re

from nonebot import on_command
from nonebot.adapters import Message
from nonebot.params import CommandArg

from plugins import config as cfg
from plugins.db import get_backend
from plugins.message_reaction import reaction_cleanup
from plugins.protocol import send
from plugins.steam_utils import extract_steam_id

backend = get_backend()

unreported = on_command("unreported", aliases={"unreported"}, priority=10, block=True)


def format_unreported_output(records_data: dict) -> str:
    """格式化未报告记录的输出。"""
    if "error" in records_data:
        return f"获取记录失败: {records_data['error']}"
    if "list" not in records_data or not records_data["list"]:
        return "没有找到report为0的记录"

    records = records_data["list"]
    game_records: dict[str, list] = {}
    for record in records:
        name = record.get("gameName", "未知游戏")
        game_records.setdefault(name, [])
        game_records[name].append(record)

    lines: list[str] = []
    for game_name, recs in game_records.items():
        lines.append(f"{game_name}:")
        game_id = recs[0].get("gameId", "")
        lines.append(
            f"https://store.steampowered.com/app/{game_id}/?curator_clanid={cfg.CURATOR_ID}"
        )
        for record in recs:
            lines.append(record.get("userName", "未知用户"))
            lines.append(
                "未完成"
                if record.get("submitTime") is None
                else record.get("Link", "未知链接")
            )
        lines.append("")

    total = records_data.get("pageInfo", {}).get("totalRows", len(records))
    lines.append(f"共找到 {total} 条未报告记录")
    return "\r\n".join(lines)


@unreported.handle()
async def handle_function(bot, event, args: Message = CommandArg()):
    cleanup = await reaction_cleanup(bot, event)
    try:
        arg_text = args.extract_plain_text().strip()
        game_id = None

        if arg_text:
            game_id = extract_steam_id(arg_text)
            if not game_id and re.match(r"^\d+$", arg_text):
                game_id = arg_text
            if not game_id:
                await send(
                    "请输入有效的游戏ID或Steam商店链接",
                    matcher=unreported,
                    finish=True,
                )
                return

        if game_id:
            await send(
                f"正在查询游戏ID {game_id} 的未报告（report=0）记录...",
                matcher=unreported,
            )
        else:
            await send("正在查询所有未报告（report=0）的记录...", matcher=unreported)

        where: list[tuple[str, str, object]] = [("report", "eq", 0)]
        if game_id:
            where.append(("gameId", "eq", game_id))

        records_data = await asyncio.to_thread(
            backend.get_records, "records", where, sort="gameId"
        )
        await send(
            format_unreported_output(records_data), matcher=unreported, finish=True
        )
    finally:
        if cleanup:
            await cleanup()
