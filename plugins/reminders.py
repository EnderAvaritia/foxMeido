"""reminders.py - 个人定时提醒（默认关闭）。

配置（.env）：
    REMINDER_ENABLED         是否启用提醒命令和定时投递（默认 false）
    REMINDER_DB_PATH         提醒 SQLite 路径（默认 data/db/reminders.db）
    REMINDER_MAX_PER_USER    单用户最多待发送提醒数（默认 20）
    REMINDER_TICK_SECONDS    定时检查间隔秒数（默认 30，范围 5-300）

命令：
    remind <时间> <内容>     创建提醒，例如：remind 10m 喝水
    reminders               查看自己的待发送提醒
    unremind <编号>         取消自己的提醒

时间格式：
    - 相对：30s / 10m / 2h / 1d（也支持 30秒 / 10分钟 / 2小时 / 1天）
    - 绝对：HH:MM（当天已过则顺延到明天）、YYYY-MM-DD HH:MM
"""

from __future__ import annotations

import asyncio
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from nonebot import on_command, require
from nonebot.adapters import Message
from nonebot.log import logger
from nonebot.params import CommandArg

from plugins.env_utils import _env_bool, _env_int, _read_dotenv
from plugins.message_reaction import reaction_cleanup
from plugins.protocol import ChatRef, SendError, receive, send, send_to_chat

require("nonebot_plugin_apscheduler")
from nonebot_plugin_apscheduler import scheduler  # noqa: E402

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_MAX_CONTENT_CHARS = 500
_MAX_DELAY_SECONDS = 365 * 24 * 3600
_MAX_ATTEMPTS = 5

_RELATIVE_RE = re.compile(r"^(\d+)\s*(s|m|h|d|秒|分钟|分|小时|天)$", re.IGNORECASE)


@dataclass(frozen=True)
class ReminderConfig:
    enabled: bool
    db_path: str
    max_per_user: int
    tick_seconds: int


def get_reminder_config() -> ReminderConfig:
    db_path = _read_dotenv("REMINDER_DB_PATH") or os.path.join(
        "data", "db", "reminders.db"
    )
    if not os.path.isabs(db_path):
        db_path = os.path.join(_PROJECT_ROOT, db_path)
    return ReminderConfig(
        enabled=_env_bool("REMINDER_ENABLED", "false"),
        db_path=db_path,
        max_per_user=_env_int("REMINDER_MAX_PER_USER", 20, minimum=1, maximum=200),
        tick_seconds=_env_int("REMINDER_TICK_SECONDS", 30, minimum=5, maximum=300),
    )


def _connect(db_path: str) -> sqlite3.Connection:
    parent = os.path.dirname(os.path.abspath(db_path))
    os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS reminders (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER NOT NULL,
            nickname TEXT NOT NULL DEFAULT '',
            chat_type TEXT NOT NULL,
            peer_id INTEGER NOT NULL,
            content TEXT NOT NULL,
            due_at REAL NOT NULL,
            created_at REAL NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 0,
            sent_at REAL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_reminders_due "
        "ON reminders(status, due_at)"
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_reminders_user "
        "ON reminders(user_id, status, due_at)"
    )
    return conn


def add_reminder(
    db_path: str,
    *,
    user_id: int,
    nickname: str,
    chat_type: str,
    peer_id: int,
    content: str,
    due_at: float,
    max_per_user: int = 20,
    now: float | None = None,
) -> int:
    """新增一条待发送提醒，返回提醒编号。超过数量上限抛出 ValueError。"""
    created_at = time.time() if now is None else float(now)
    conn = _connect(db_path)
    try:
        pending = conn.execute(
            "SELECT COUNT(*) FROM reminders WHERE user_id = ? AND status = 'pending'",
            (int(user_id),),
        ).fetchone()[0]
        if int(pending) >= max_per_user:
            raise ValueError(f"待发送提醒已达上限（{max_per_user} 条）")
        cur = conn.execute(
            """
            INSERT INTO reminders
                (user_id, nickname, chat_type, peer_id, content, due_at, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(user_id),
                nickname or "",
                chat_type,
                int(peer_id),
                content,
                float(due_at),
                created_at,
            ),
        )
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def list_reminders(db_path: str, user_id: int) -> list[dict[str, Any]]:
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT * FROM reminders WHERE user_id = ? AND status = 'pending' "
            "ORDER BY due_at ASC, id ASC",
            (int(user_id),),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def cancel_reminder(db_path: str, user_id: int, reminder_id: int) -> bool:
    conn = _connect(db_path)
    try:
        cur = conn.execute(
            "UPDATE reminders SET status = 'cancelled' "
            "WHERE id = ? AND user_id = ? AND status = 'pending'",
            (int(reminder_id), int(user_id)),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def due_reminders(
    db_path: str,
    now: float | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    current = time.time() if now is None else float(now)
    conn = _connect(db_path)
    try:
        rows = conn.execute(
            "SELECT * FROM reminders WHERE status = 'pending' AND due_at <= ? "
            "ORDER BY due_at ASC, id ASC LIMIT ?",
            (current, max(1, int(limit))),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def record_delivery(
    db_path: str,
    reminder_id: int,
    *,
    success: bool,
    attempts: int = 0,
    now: float | None = None,
) -> None:
    current = time.time() if now is None else float(now)
    conn = _connect(db_path)
    try:
        if success:
            conn.execute(
                "UPDATE reminders SET status = 'sent', sent_at = ?, attempts = ? "
                "WHERE id = ? AND status = 'pending'",
                (current, int(attempts) + 1, int(reminder_id)),
            )
        else:
            new_attempts = int(attempts) + 1
            new_status = "failed" if new_attempts >= _MAX_ATTEMPTS else "pending"
            conn.execute(
                "UPDATE reminders SET attempts = ?, status = ? "
                "WHERE id = ? AND status = 'pending'",
                (new_attempts, new_status, int(reminder_id)),
            )
        conn.commit()
    finally:
        conn.close()


def parse_due_time(raw: str, now: float | None = None) -> float:
    """解析相对/绝对时间，返回本地时区 epoch 秒；非法输入抛出 ValueError。"""
    text = raw.strip()
    if not text:
        raise ValueError("时间不能为空")
    current = time.time() if now is None else float(now)

    match = _RELATIVE_RE.match(text)
    if match:
        amount = int(match.group(1))
        unit = match.group(2).lower()
        multipliers = {
            "s": 1,
            "秒": 1,
            "m": 60,
            "分": 60,
            "分钟": 60,
            "h": 3600,
            "小时": 3600,
            "d": 86400,
            "天": 86400,
        }
        seconds = amount * multipliers[unit]
        if seconds <= 0:
            raise ValueError("相对时间必须大于 0")
        if seconds > _MAX_DELAY_SECONDS:
            raise ValueError("提醒时间不能超过 365 天")
        return current + seconds

    base = datetime.fromtimestamp(current)
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            target = datetime.strptime(text, fmt)
        except ValueError:
            continue
        due = target.timestamp()
        if due <= current:
            raise ValueError("提醒时间必须晚于当前时间")
        if due - current > _MAX_DELAY_SECONDS:
            raise ValueError("提醒时间不能超过 365 天")
        return due

    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            parsed = datetime.strptime(text, fmt)
        except ValueError:
            continue
        target = base.replace(
            hour=parsed.hour,
            minute=parsed.minute,
            second=parsed.second,
            microsecond=0,
        )
        if target <= base:
            target = target + timedelta(days=1)
        return target.timestamp()

    raise ValueError("时间格式不正确")


def format_due_at(timestamp: float) -> str:
    try:
        return datetime.fromtimestamp(float(timestamp)).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OSError):
        return "未知时间"


def format_reminder_list(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "你还没有待发送的提醒。"
    lines = ["⏰ 你的待发送提醒："]
    for row in rows:
        lines.append(
            f"#{row.get('id')}  [{format_due_at(row.get('due_at', 0))}] "
            f"{row.get('content', '')}"
        )
    return "\n".join(lines)


def parse_remind_args(raw: str, now: float | None = None) -> tuple[float, str]:
    text = raw.strip()
    parts = text.split(None, 1)
    if len(parts) < 2:
        raise ValueError("用法：remind <时间> <内容>，例如 remind 10m 喝水")
    due_at = parse_due_time(parts[0], now=now)
    content = parts[1].strip()
    if not content:
        raise ValueError("提醒内容不能为空")
    if len(content) > _MAX_CONTENT_CHARS:
        raise ValueError(f"提醒内容过长（最多 {_MAX_CONTENT_CHARS} 个字符）")
    return due_at, content


async def deliver_due_reminders(now: float | None = None) -> int:
    """发送所有已到期提醒，返回成功投递数量。"""
    config = get_reminder_config()
    if not config.enabled:
        return 0
    rows = await asyncio.to_thread(due_reminders, config.db_path, now)
    delivered = 0
    for row in rows:
        chat_type = "group" if row.get("chat_type") == "group" else "private"
        target = ChatRef(scene=chat_type, peer_id=int(row.get("peer_id", 0)))
        message = f"⏰ 提醒：{row.get('content', '')}"
        ok = False
        try:
            ok = await send_to_chat(target, message)
        except SendError as exc:
            logger.warning("提醒发送失败 id={}: {}", row.get("id"), exc)
        except Exception as exc:  # noqa: BLE001 - 单条失败不能中断其他提醒
            logger.warning(
                "提醒发送异常 id={}: {}: {}",
                row.get("id"),
                type(exc).__name__,
                exc,
            )
        await asyncio.to_thread(
            record_delivery,
            config.db_path,
            int(row["id"]),
            success=bool(ok),
            attempts=int(row.get("attempts") or 0),
            now=now,
        )
        if ok:
            delivered += 1
    return delivered


remind_cmd = on_command(
    "remind",
    aliases={"提醒", "reminder"},
    priority=10,
    block=True,
)
reminders_cmd = on_command(
    "reminders",
    aliases={"我的提醒", "提醒列表"},
    priority=10,
    block=True,
)
unremind_cmd = on_command(
    "unremind",
    aliases={"取消提醒", "删除提醒"},
    priority=10,
    block=True,
)


@remind_cmd.handle()
async def handle_remind(bot, event, args: Message = CommandArg()):
    cleanup = await reaction_cleanup(bot, event)
    try:
        config = get_reminder_config()
        if not config.enabled:
            await send(
                "提醒功能未启用，请在 .env 中设置 REMINDER_ENABLED=true",
                matcher=remind_cmd,
                finish=True,
            )
            return
        received = receive(event)
        if received is None:
            return
        try:
            due_at, content = parse_remind_args(args.extract_plain_text())
        except ValueError as exc:
            await send(str(exc), matcher=remind_cmd, finish=True)
            return
        try:
            reminder_id = await asyncio.to_thread(
                add_reminder,
                config.db_path,
                user_id=received.user_id,
                nickname=received.nickname,
                chat_type=received.chat.scene,
                peer_id=received.chat.peer_id,
                content=content,
                due_at=due_at,
                max_per_user=config.max_per_user,
            )
        except ValueError as exc:
            await send(str(exc), matcher=remind_cmd, finish=True)
            return
        await send(
            f"⏰ 已创建提醒 #{reminder_id}，将在 {format_due_at(due_at)} 提醒你：\n{content}",
            matcher=remind_cmd,
            finish=True,
        )
    finally:
        if cleanup:
            await cleanup()


@reminders_cmd.handle()
async def handle_reminders(bot, event):
    cleanup = await reaction_cleanup(bot, event)
    try:
        config = get_reminder_config()
        if not config.enabled:
            await send(
                "提醒功能未启用，请在 .env 中设置 REMINDER_ENABLED=true",
                matcher=reminders_cmd,
                finish=True,
            )
            return
        received = receive(event)
        if received is None:
            return
        rows = await asyncio.to_thread(
            list_reminders, config.db_path, received.user_id
        )
        await send(
            format_reminder_list(rows), matcher=reminders_cmd, finish=True
        )
    finally:
        if cleanup:
            await cleanup()


@unremind_cmd.handle()
async def handle_unremind(bot, event, args: Message = CommandArg()):
    cleanup = await reaction_cleanup(bot, event)
    try:
        config = get_reminder_config()
        if not config.enabled:
            await send(
                "提醒功能未启用，请在 .env 中设置 REMINDER_ENABLED=true",
                matcher=unremind_cmd,
                finish=True,
            )
            return
        received = receive(event)
        if received is None:
            return
        raw = args.extract_plain_text().strip().lstrip("#")
        if not raw.isdigit():
            await send(
                "用法：unremind <提醒编号>", matcher=unremind_cmd, finish=True
            )
            return
        cancelled = await asyncio.to_thread(
            cancel_reminder, config.db_path, received.user_id, int(raw)
        )
        if cancelled:
            await send(
                f"已取消提醒 #{raw}", matcher=unremind_cmd, finish=True
            )
        else:
            await send(
                f"未找到可取消的提醒 #{raw}", matcher=unremind_cmd, finish=True
            )
    finally:
        if cleanup:
            await cleanup()


_reminder_config = get_reminder_config()
if _reminder_config.enabled:
    scheduler.add_job(
        deliver_due_reminders,
        "interval",
        seconds=_reminder_config.tick_seconds,
        id="reminders_due",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=60,
    )
    logger.info(
        "提醒功能已启用，每 {} 秒检查到期提醒", _reminder_config.tick_seconds
    )
else:
    logger.info("提醒功能未启用（REMINDER_ENABLED=false）")
