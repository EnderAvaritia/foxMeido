"""message_archive - 消息归档与 FTS5 搜索（默认关闭）。

配置（.env）：
    MESSAGE_ARCHIVE_ENABLED      是否归档收到的消息（默认 false）
    MESSAGE_ARCHIVE_DB_PATH      归档 SQLite 路径（默认 data/db/message_archive.db）
    MESSAGE_ARCHIVE_MAX_RESULTS  搜索/最近消息返回条数（默认 5，最大 20）

命令：
    archive [关键字]             搜索归档；不带关键字时显示最近消息
"""

from __future__ import annotations

import asyncio
import os
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from nonebot import on_command, on_message
from nonebot.adapters import Event, Message
from nonebot.log import logger
from nonebot.params import CommandArg

from plugins.env_utils import _env_bool, _env_int, _read_dotenv
from plugins.message_reaction import reaction_cleanup
from plugins.protocol import receive, send

from .store import append_message, list_recent_messages, search_messages

_PROJECT_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)
_MAX_CONTENT_CHARS = 4000


@dataclass(frozen=True)
class ArchiveConfig:
    enabled: bool
    db_path: str
    max_results: int


def get_archive_config() -> ArchiveConfig:
    db_path = _read_dotenv("MESSAGE_ARCHIVE_DB_PATH") or os.path.join(
        "data", "db", "message_archive.db"
    )
    if not os.path.isabs(db_path):
        db_path = os.path.join(_PROJECT_ROOT, db_path)
    return ArchiveConfig(
        enabled=_env_bool("MESSAGE_ARCHIVE_ENABLED", "false"),
        db_path=db_path,
        max_results=_env_int("MESSAGE_ARCHIVE_MAX_RESULTS", 5, minimum=1, maximum=20),
    )


def _chat_id(received: Any) -> str:
    return f"{received.chat.scene}:{received.chat.peer_id}"


def format_archive_rows(rows: list[dict[str, Any]]) -> str:
    """格式化归档搜索/最近消息结果。"""
    lines: list[str] = []
    for row in rows:
        created_at = row.get("created_at")
        try:
            time_text = datetime.fromtimestamp(float(created_at)).strftime(
                "%Y-%m-%d %H:%M"
            )
        except (TypeError, ValueError, OSError):
            time_text = "未知时间"
        nickname = str(row.get("nickname") or row.get("user_id") or "未知")
        snippet = " ".join(str(row.get("snippet") or row.get("content") or "").split())
        if len(snippet) > 200:
            snippet = snippet[:200] + "…"
        lines.append(f"[{time_text}] {nickname}: {snippet}")
    return "\n".join(lines)


async def _archive_rule(_event: Event) -> bool:
    return get_archive_config().enabled


archive_recorder = on_message(rule=_archive_rule, priority=0, block=False)


@archive_recorder.handle()
async def handle_record(event: Event) -> None:
    config = get_archive_config()
    if not config.enabled:
        return
    received = receive(event)
    if received is None:
        return
    content = (received.text or "").strip()
    if not content:
        return
    content = content[:_MAX_CONTENT_CHARS]
    message_id = received.message.seq if received.message is not None else None
    try:
        await asyncio.to_thread(
            append_message,
            config.db_path,
            chat_id=_chat_id(received),
            chat_type=received.chat.scene,
            peer_id=received.chat.peer_id,
            message_id=message_id,
            user_id=received.user_id,
            nickname=received.nickname,
            content=content,
        )
    except Exception as exc:  # noqa: BLE001 - 归档失败不能影响正常消息处理
        logger.warning("消息归档写入失败: {}: {}", type(exc).__name__, exc)


archive_cmd = on_command(
    "archive",
    aliases={"消息归档", "搜索记录"},
    priority=10,
    block=True,
)


@archive_cmd.handle()
async def handle_archive(bot, event, args: Message = CommandArg()):
    cleanup = await reaction_cleanup(bot, event)
    try:
        config = get_archive_config()
        if not config.enabled:
            await send(
                "消息归档功能未启用，请在 .env 中设置 MESSAGE_ARCHIVE_ENABLED=true",
                matcher=archive_cmd,
                finish=True,
            )

        received = receive(event)
        if received is None:
            return
        chat_id = _chat_id(received)
        query = args.extract_plain_text().strip()
        if query:
            rows = await asyncio.to_thread(
                search_messages, config.db_path, chat_id, query, config.max_results
            )
            if not rows:
                await send(
                    f"未找到包含「{query}」的归档消息",
                    matcher=archive_cmd,
                    finish=True,
                )
            await send(
                f"🔎 归档搜索：{query}\n{format_archive_rows(rows)}",
                matcher=archive_cmd,
                finish=True,
            )
        else:
            rows = await asyncio.to_thread(
                list_recent_messages, config.db_path, chat_id, config.max_results
            )
            if not rows:
                await send("当前会话还没有归档消息", matcher=archive_cmd, finish=True)
            await send(
                f"🗂 最近归档消息：\n{format_archive_rows(rows)}",
                matcher=archive_cmd,
                finish=True,
            )
    finally:
        if cleanup:
            await cleanup()
