"""report.py - 将指定游戏的未报告记录标记为已报告。"""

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

report = on_command("report", aliases={"report"}, priority=10, block=True)


def batch_update_records(records: list) -> tuple[int, int, list[str]]:
    """批量更新多条记录的 report 字段。"""
    success = 0
    failed = 0
    details: list[str] = []
    for record in records:
        record_id = record.get("id")
        name = record.get("userName", "未知用户")
        game = record.get("gameName", "未知游戏")
        result = backend.update_record("records", record_id, {"report": 1})
        if "error" in result:
            failed += 1
            details.append(f"{name} - {game}: 更新失败 ({result['error']})")
        else:
            success += 1
            details.append(f"{name} - {game}: 已标记为已报告")
    return success, failed, details


@report.handle()
async def handle_function(bot, event, args: Message = CommandArg()):
    cleanup = await reaction_cleanup(bot, event)
    try:
        arg_text = args.extract_plain_text().strip()
        if not arg_text:
            await send(
                "请输入游戏ID或Steam链接，格式：report 游戏ID",
                matcher=report,
                finish=True,
            )
            return

        game_id = extract_steam_id(arg_text)
        if not game_id and arg_text.isdigit():
            game_id = arg_text
        if not game_id:
            await send(
                "无法识别游戏ID，请提供纯数字ID或Steam商店链接",
                matcher=report,
                finish=True,
            )
            return

        await send(f"正在查询游戏ID为 {game_id} 的未报告记录...", matcher=report)

        records_data = await asyncio.to_thread(
            backend.get_records,
            "records",
            [("gameId", "eq", game_id), ("report", "eq", 0)],
        )

        if "error" in records_data:
            await send(f"查询失败: {records_data['error']}", matcher=report, finish=True)
            return
        if "list" not in records_data or not records_data["list"]:
            await send(
                f"游戏ID {game_id} 没有找到未报告（report=0）的记录",
                matcher=report,
                finish=True,
            )
            return

        records = records_data["list"]
        game_name = records[0].get("gameName", f"ID: {game_id}")

        await send(f"找到 {len(records)} 条未报告记录，游戏：{game_name}", matcher=report)
        await send("开始更新report字段为1...", matcher=report)

        success, failed, details = await asyncio.to_thread(batch_update_records, records)
        lines = [
            f"游戏《{game_name}》(ID: {game_id}) 报告状态更新完成：",
            f"总记录数: {len(records)}",
            f"成功更新: {success}",
            f"更新失败: {failed}",
            "",
            "详细信息：",
        ]
        lines.extend(details)
        await send("\r\n".join(lines), matcher=report, finish=True)
    finally:
        if cleanup:
            await cleanup()
