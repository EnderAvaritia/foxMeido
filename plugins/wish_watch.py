"""wish_watch.py - 愿望单降价监控与推送（默认关闭）。

读取业务数据库的 wishlist 表，定时查询 Steam 价格；同一 AppID 在折扣力度
变大或现价更低时推送一次，避免每次轮询重复刷屏。状态保存在独立 SQLite。

配置（.env）：
    WISHLIST_WATCH_ENABLED            是否启用（默认 false）
    WISHLIST_WATCH_DB_PATH            状态 SQLite 路径（默认 data/db/wish_watch.db）
    WISHLIST_WATCH_INTERVAL_MINUTES   轮询间隔分钟数（默认 120，范围 5-1440）
    WISHLIST_WATCH_MIN_DISCOUNT       最低折扣百分比（默认 0，即任何正折扣都推送）
    WISHLIST_WATCH_NOTIFY_GROUP       推送目标群号，逗号分隔
    WISHLIST_WATCH_NOTIFY_USER        推送目标 QQ 号，逗号分隔

命令：
    wishwatch                         手动执行一次检查并推送到配置的目标
"""

from __future__ import annotations

import asyncio
import os
import re
import sqlite3
import time
from dataclasses import dataclass
from typing import Any

from nonebot import on_command, require
from nonebot.log import logger

from plugins.env_utils import _env_bool, _env_int, _read_dotenv
from plugins.message_reaction import reaction_cleanup
from plugins.protocol import SendError, send, send_group, send_private

require("nonebot_plugin_apscheduler")
from nonebot_plugin_apscheduler import scheduler  # noqa: E402

_PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ID_SPLIT_RE = re.compile(r"[,，\s]+")


@dataclass(frozen=True)
class WishWatchConfig:
    enabled: bool
    db_path: str
    interval_minutes: int
    min_discount: int
    notify_groups: tuple[str, ...]
    notify_users: tuple[str, ...]


def _split_ids(raw: str) -> tuple[str, ...]:
    return tuple(
        part for part in _ID_SPLIT_RE.split(raw.strip()) if part.isdigit()
    )


def get_wishlist_watch_config() -> WishWatchConfig:
    db_path = _read_dotenv("WISHLIST_WATCH_DB_PATH") or os.path.join(
        "data", "db", "wish_watch.db"
    )
    if not os.path.isabs(db_path):
        db_path = os.path.join(_PROJECT_ROOT, db_path)
    return WishWatchConfig(
        enabled=_env_bool("WISHLIST_WATCH_ENABLED", "false"),
        db_path=db_path,
        interval_minutes=_env_int(
            "WISHLIST_WATCH_INTERVAL_MINUTES", 120, minimum=5, maximum=1440
        ),
        min_discount=_env_int(
            "WISHLIST_WATCH_MIN_DISCOUNT", 0, minimum=0, maximum=100
        ),
        notify_groups=_split_ids(_read_dotenv("WISHLIST_WATCH_NOTIFY_GROUP")),
        notify_users=_split_ids(_read_dotenv("WISHLIST_WATCH_NOTIFY_USER")),
    )


def _connect(db_path: str) -> sqlite3.Connection:
    parent = os.path.dirname(os.path.abspath(db_path))
    os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS wish_prices (
            app_id TEXT PRIMARY KEY,
            game_name TEXT NOT NULL DEFAULT '',
            discount_percent INTEGER NOT NULL DEFAULT 0,
            initial_price INTEGER NOT NULL DEFAULT 0,
            final_price INTEGER NOT NULL DEFAULT 0,
            currency TEXT NOT NULL DEFAULT '',
            notified_discount INTEGER NOT NULL DEFAULT 0,
            notified_final INTEGER NOT NULL DEFAULT 0,
            updated_at REAL NOT NULL DEFAULT 0,
            last_notified_at REAL
        )
        """
    )
    return conn


def get_wish_price_state(db_path: str, app_id: str) -> dict[str, Any] | None:
    conn = _connect(db_path)
    try:
        row = conn.execute(
            "SELECT * FROM wish_prices WHERE app_id = ?", (str(app_id),)
        ).fetchone()
        return dict(row) if row is not None else None
    finally:
        conn.close()


def _to_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def record_price_snapshot(
    db_path: str,
    app_id: str,
    game_name: str,
    price: dict[str, Any],
    *,
    now: float | None = None,
    min_discount: int = 0,
) -> dict[str, Any] | None:
    """记录当前价格并判断是否需要推送；返回推送载荷或 None。

    只有成功推送后才调用 ``mark_notified``。这样发送失败时下一轮仍会重试。
    折扣结束后会重置已通知标记，下次再打折可以重新提醒。
    """
    current = time.time() if now is None else float(now)
    app_key = str(app_id)
    discount = max(0, _to_int(price.get("discount_percent")))
    final = max(0, _to_int(price.get("final")))
    initial = max(0, _to_int(price.get("initial")))
    currency = str(price.get("currency") or "")
    final_formatted = str(price.get("final_formatted") or "")
    initial_formatted = str(price.get("initial_formatted") or "")

    previous = get_wish_price_state(db_path, app_key)
    prev_discount = _to_int(previous.get("notified_discount")) if previous else 0
    prev_final = _to_int(previous.get("notified_final")) if previous else 0
    prev_name = str(previous.get("game_name") or "") if previous else ""
    resolved_name = game_name.strip() or prev_name or f"AppID {app_key}"

    threshold = max(1, int(min_discount))
    should_notify = discount > 0 and discount >= threshold and (
        discount > prev_discount
        or (discount == prev_discount and final < prev_final)
    )

    if discount == 0:
        kept_discount, kept_final = 0, 0
    else:
        kept_discount, kept_final = prev_discount, prev_final

    conn = _connect(db_path)
    try:
        conn.execute(
            """
            INSERT INTO wish_prices
                (app_id, game_name, discount_percent, initial_price, final_price,
                 currency, notified_discount, notified_final, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(app_id) DO UPDATE SET
                game_name = excluded.game_name,
                discount_percent = excluded.discount_percent,
                initial_price = excluded.initial_price,
                final_price = excluded.final_price,
                currency = excluded.currency,
                notified_discount = excluded.notified_discount,
                notified_final = excluded.notified_final,
                updated_at = excluded.updated_at
            """,
            (
                app_key,
                resolved_name,
                discount,
                initial,
                final,
                currency,
                kept_discount,
                kept_final,
                current,
            ),
        )
        conn.commit()
    finally:
        conn.close()

    if not should_notify:
        return None
    return {
        "app_id": app_key,
        "game_name": resolved_name,
        "discount_percent": discount,
        "initial": initial,
        "final": final,
        "currency": currency,
        "final_formatted": final_formatted,
        "initial_formatted": initial_formatted,
    }


def mark_notified(
    db_path: str,
    app_id: str,
    discount_percent: int,
    final_price: int,
    *,
    now: float | None = None,
) -> None:
    current = time.time() if now is None else float(now)
    conn = _connect(db_path)
    try:
        conn.execute(
            "UPDATE wish_prices SET notified_discount = ?, notified_final = ?, "
            "last_notified_at = ? WHERE app_id = ?",
            (
                int(discount_percent),
                int(final_price),
                current,
                str(app_id),
            ),
        )
        conn.commit()
    finally:
        conn.close()


def fetch_price_overview(app_id: str) -> dict[str, Any] | None:
    """查询 Steam 当前价格；免费/锁区/异常返回 None。"""
    from plugins.config import STEAM_CC
    from plugins.steam_utils import _fetch_region_price

    region = (STEAM_CC or "cn").strip() or "cn"
    data, status = _fetch_region_price(app_id, region)
    if status != "ok" or not isinstance(data, dict):
        return None
    price = data.get("price_overview")
    if not isinstance(price, dict):
        return None
    return {
        "discount_percent": _to_int(price.get("discount_percent")),
        "final": _to_int(price.get("final")),
        "initial": _to_int(price.get("initial")),
        "currency": str(price.get("currency") or ""),
        "final_formatted": str(price.get("final_formatted") or ""),
        "initial_formatted": str(price.get("initial_formatted") or ""),
    }


def _load_wishlist_games() -> dict[str, str]:
    """从业务数据库读取 wishlist 表中的 AppID -> 游戏名映射。"""
    try:
        from plugins.db import get_backend

        backend = get_backend()
        result = backend.get_records("wishlist", sort="gameId")
    except Exception as exc:  # noqa: BLE001 - 数据库不可用时不中断机器人
        logger.warning(
            "读取愿望单失败: {}: {}", type(exc).__name__, exc
        )
        return {}
    if not isinstance(result, dict) or "error" in result:
        logger.warning("读取愿望单失败: {}", result.get("error") if isinstance(result, dict) else result)
        return {}

    games: dict[str, str] = {}
    for row in result.get("list") or []:
        if not isinstance(row, dict):
            continue
        app_id = str(row.get("gameId") or "").strip()
        if not app_id.isdigit():
            continue
        name = str(row.get("gameName") or "").strip()
        if app_id not in games or name:
            games[app_id] = name
    return games


def _price_text(formatted: str, cents: int, currency: str) -> str:
    if formatted.strip():
        return formatted.strip()
    if cents <= 0:
        return "免费"
    return f"{cents / 100:.2f} {currency}".strip()


def format_discount_notice(payload: dict[str, Any]) -> str:
    app_id = str(payload.get("app_id") or "")
    name = str(payload.get("game_name") or f"AppID {app_id}")
    discount = _to_int(payload.get("discount_percent"))
    initial = _to_int(payload.get("initial"))
    final = _to_int(payload.get("final"))
    currency = str(payload.get("currency") or "")
    old_price = _price_text(
        str(payload.get("initial_formatted") or ""), initial, currency
    )
    new_price = _price_text(
        str(payload.get("final_formatted") or ""), final, currency
    )
    lines = [
        "💰 愿望单降价提醒",
        f"《{name}》（AppID {app_id}）",
    ]
    if discount > 0:
        lines.append(f"折扣：-{discount}%")
    if initial > 0 and initial >= final:
        lines.append(f"原价：{old_price} → 现价：{new_price}")
    else:
        lines.append(f"现价：{new_price}")
    lines.append(f"https://store.steampowered.com/app/{app_id}")
    return "\n".join(lines)


async def run_wishlist_check(now: float | None = None) -> list[dict[str, Any]]:
    """执行一轮愿望单价格检查，返回本次成功推送的降价载荷列表。"""
    config = get_wishlist_watch_config()
    if not config.enabled:
        return []
    if not config.notify_groups and not config.notify_users:
        logger.info("愿望单降价监控未配置推送目标，跳过检查")
        return []

    games = await asyncio.to_thread(_load_wishlist_games)
    if not games:
        logger.info("愿望单为空或读取失败，跳过降价检查")
        return []

    sent_notifications: list[dict[str, Any]] = []
    for app_id, game_name in games.items():
        try:
            price = await asyncio.to_thread(fetch_price_overview, app_id)
        except Exception as exc:  # noqa: BLE001 - 单个游戏失败继续检查其他游戏
            logger.warning(
                "查询愿望单价格失败 appid={}: {}: {}",
                app_id,
                type(exc).__name__,
                exc,
            )
            continue
        if not price:
            continue
        try:
            payload = await asyncio.to_thread(
                record_price_snapshot,
                config.db_path,
                app_id,
                game_name,
                price,
                now=now,
                min_discount=config.min_discount,
            )
        except Exception as exc:  # noqa: BLE001 - 状态写入失败不影响其他游戏
            logger.warning(
                "记录愿望单价格失败 appid={}: {}: {}",
                app_id,
                type(exc).__name__,
                exc,
            )
            continue
        if payload is None:
            continue

        message = format_discount_notice(payload)
        delivered = False
        for group_id in config.notify_groups:
            try:
                if await send_group(int(group_id), message):
                    delivered = True
            except (ValueError, SendError) as exc:
                logger.warning(
                    "愿望单降价推送群失败 group={}: {}", group_id, exc
                )
            except Exception as exc:  # noqa: BLE001 - 单目标异常不影响其他目标
                logger.warning(
                    "愿望单降价推送群异常 group={}: {}: {}",
                    group_id,
                    type(exc).__name__,
                    exc,
                )
        for user_id in config.notify_users:
            try:
                if await send_private(int(user_id), message):
                    delivered = True
            except (ValueError, SendError) as exc:
                logger.warning(
                    "愿望单降价推送用户失败 user={}: {}", user_id, exc
                )
            except Exception as exc:  # noqa: BLE001 - 单目标异常不影响其他目标
                logger.warning(
                    "愿望单降价推送用户异常 user={}: {}: {}",
                    user_id,
                    type(exc).__name__,
                    exc,
                )

        if delivered:
            await asyncio.to_thread(
                mark_notified,
                config.db_path,
                app_id,
                int(payload["discount_percent"]),
                int(payload["final"]),
                now=now,
            )
            sent_notifications.append(payload)
        else:
            logger.warning(
                "愿望单降价推送未送达 appid={}，将在下一轮重试", app_id
            )
    return sent_notifications


wishwatch_cmd = on_command(
    "wishwatch",
    aliases={"愿望单降价", "降价监控"},
    priority=10,
    block=True,
)


@wishwatch_cmd.handle()
async def handle_wishwatch(bot, event):
    cleanup = await reaction_cleanup(bot, event)
    try:
        config = get_wishlist_watch_config()
        if not config.enabled:
            await send(
                "愿望单降价监控未启用，请在 .env 中设置 WISHLIST_WATCH_ENABLED=true",
                matcher=wishwatch_cmd,
                finish=True,
            )
            return
        if not config.notify_groups and not config.notify_users:
            await send(
                "请先配置 WISHLIST_WATCH_NOTIFY_GROUP 或 WISHLIST_WATCH_NOTIFY_USER",
                matcher=wishwatch_cmd,
                finish=True,
            )
            return
        notifications = await run_wishlist_check()
        if notifications:
            await send(
                f"✅ 愿望单检查完成，已推送 {len(notifications)} 条新的降价提醒",
                matcher=wishwatch_cmd,
                finish=True,
            )
        else:
            await send(
                "✅ 愿望单检查完成，本次没有新的降价提醒",
                matcher=wishwatch_cmd,
                finish=True,
            )
    finally:
        if cleanup:
            await cleanup()


_watch_config = get_wishlist_watch_config()
if _watch_config.enabled:
    scheduler.add_job(
        run_wishlist_check,
        "interval",
        minutes=_watch_config.interval_minutes,
        id="wishlist_watch",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
        misfire_grace_time=300,
    )
    logger.info(
        "愿望单降价监控已启用，每 {} 分钟检查一次",
        _watch_config.interval_minutes,
    )
else:
    logger.info("愿望单降价监控未启用（WISHLIST_WATCH_ENABLED=false）")
