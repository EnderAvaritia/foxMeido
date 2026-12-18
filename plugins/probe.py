"""probe.py - 检测 records 表中未提交评测的链接是否已出现评测。"""

from __future__ import annotations

import asyncio
import datetime
import re

import requests
from nonebot import on_command

from plugins import config as cfg
from plugins.db import get_backend
from plugins.error_logger import log_error
from plugins.message_reaction import reaction_cleanup
from plugins.net_utils import is_safe_public_url
from plugins.protocol import send
from plugins.env_utils import get_proxies

backend = get_backend()

probe = on_command("probe", aliases={"probe"}, priority=10, block=True)


def check_link_valid(link: str) -> tuple[bool, str]:
    """检查链接是否有效，标题是否包含「评测」或「Review」。"""
    if not is_safe_public_url(link):
        return False, "链接不是可访问的公网地址"
    try:
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            )
        }
        response = requests.get(
            link,
            headers=headers,
            timeout=10,
            proxies=get_proxies(),
            verify=cfg.VERIFY_SSL,
        )
        response.raise_for_status()
        title_match = re.search(
            r"<title[^>]*>(.*?)</title>", response.text, re.IGNORECASE | re.DOTALL
        )
        if title_match:
            title = title_match.group(1).strip()
            if "评测" in title or "Review" in title:
                return True, title
            return False, title
        return False, "未找到标题标签"
    except Exception as exc:  # noqa: BLE001 - 单条链接检测失败不影响其他记录
        log_error("probe.check_link_valid", f"检测链接失败 {link}: {exc}", exc_info=False)
        return False, str(exc)


def format_output(completed_records: list) -> str:
    """格式化输出结果。"""
    if not completed_records:
        return "本次检测没有发现新的完成记录"
    user_records: dict[str, list] = {}
    for record in completed_records:
        name = record.get("userName", "未知用户")
        user_records.setdefault(name, [])
        user_records[name].append(record)
    lines: list[str] = []
    for user_name, records in user_records.items():
        lines.append(f"{user_name}完成了：")
        for record in records:
            lines.append(record.get("gameName", "未知游戏"))
            lines.append(record.get("Link", "未知链接"))
        lines.append("")
    return "\r\n".join(lines)


@probe.handle()
async def handle_function(bot, event):
    cleanup = await reaction_cleanup(bot, event)
    try:
        await send("开始检测record表中的link有效性...", matcher=probe)

        records_data = await asyncio.to_thread(
            backend.get_records,
            "records",
            [("submitTime", "eq", None)],
            sort="userId",
        )

        if "error" in records_data:
            await send(f"获取记录失败: {records_data['error']}", matcher=probe, finish=True)
            return
        if "list" not in records_data or not records_data["list"]:
            await send("没有找到submitTime为null的记录", matcher=probe, finish=True)
            return

        records = records_data["list"]
        total_rows = records_data.get("pageInfo", {}).get("totalRows", len(records))
        await send(
            f"找到 {total_rows} 条需要检测的记录（本次处理 {len(records)} 条）",
            matcher=probe,
        )

        completed_records = []
        checked_count = 0
        success_count = 0

        for record in records:
            checked_count += 1
            link = record.get("Link")
            if not link:
                continue

            is_valid, _ = await asyncio.to_thread(check_link_valid, link)
            if is_valid:
                today = datetime.date.today().strftime("%Y-%m-%d")
                result = await asyncio.to_thread(
                    backend.update_record, "records", record["id"], {"submitTime": today}
                )
                if "error" not in result:
                    success_count += 1
                    completed_records.append(record)
            await asyncio.sleep(1)

        output = format_output(completed_records)
        stats = (
            f"\r\n\r\n检测完成！\r\n共检测 {checked_count} 条记录\r\n"
            f"成功更新 {success_count} 条记录"
        )
        await send(output + stats, matcher=probe, finish=True)
    finally:
        if cleanup:
            await cleanup()
