"""unfinished.py - 输出 records 表中未完成评测的记录。"""

from __future__ import annotations

import asyncio

from nonebot import on_command

from plugins.db import get_backend
from plugins.message_reaction import reaction_cleanup
from plugins.protocol import send

backend = get_backend()

unfinished = on_command("unfinished", aliases={"unfinished"}, priority=10, block=True)


def format_unfinished_output(records_data: dict) -> str:
    """格式化未完成记录的输出。"""
    if "error" in records_data:
        return f"获取记录失败: {records_data['error']}"
    if "list" not in records_data or not records_data["list"]:
        return "没有找到未完成的记录"

    records = records_data["list"]
    user_records: dict[str, list[dict]] = {}
    for record in records:
        name = record.get("userName", "未知用户")
        user_records.setdefault(name, [])
        user_records[name].append(record)

    lines: list[str] = []
    for user_name, games in user_records.items():
        lines.append(f"用户{user_name}未完成：")
        for game in games:
            lines.append(
                f"{game.get('gameName', '未知游戏')}：{game.get('getTime', '未知时间')}"
            )
        lines.append("")

    total = records_data.get("pageInfo", {}).get("totalRows", len(records))
    lines.append(f"共找到 {total} 条未完成记录")
    return "\r\n".join(lines)


@unfinished.handle()
async def handle_function(bot, event):
    cleanup = await reaction_cleanup(bot, event)
    try:
        await send("正在查询未完成的记录...", matcher=unfinished)
        records_data = await asyncio.to_thread(
            backend.get_records,
            "records",
            [("submitTime", "eq", None)],
            sort="userId",
        )
        await send(
            format_unfinished_output(records_data), matcher=unfinished, finish=True
        )
    finally:
        if cleanup:
            await cleanup()
