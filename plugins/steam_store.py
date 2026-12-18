"""steam_store.py - Steam 商店详情消息构建与发送（命令/AI 工具共用）。"""

from __future__ import annotations

import asyncio
from typing import Any

from nonebot.log import logger

from plugins.playwright_utils import take_app_screenshot
from plugins.protocol import MessageLike, SendError, image, plaintext_of, send, text
from plugins.steam_utils import (
    extract_steam_id,
    get_game_info,
    get_header_image_bytes,
    get_popular_tags,
)

_STEAM_APP_URL_PREFIX = "https://store.steampowered.com/app/"


def is_appid_token(token: str) -> bool:
    """是否为可接受的 Steam AppID 输入（纯数字或商店链接）。"""
    value = (token or "").strip()
    return value.isdigit() or value.startswith(_STEAM_APP_URL_PREFIX)


def resolve_appid(token: str) -> str | None:
    """从单个 token 提取 AppID；不接受任意含数字的文本。"""
    value = (token or "").strip()
    if not is_appid_token(value):
        return None
    return extract_steam_id(value)


def format_price_lines(game_info: dict[str, Any]) -> list[str]:
    """格式化价格信息为多行文本。"""
    currency = game_info.get("currency")
    if not currency:
        return []
    initial = game_info.get("initial") or 0
    final = game_info.get("final") or 0
    discount = 100 - (final / initial * 100) if initial else 0
    return [
        f"原价：{initial}{currency}",
        f"现价：{final}{currency}",
        f"折扣：-{discount:.0f}%",
    ]


def format_game_detail_lines(
    game_info: dict[str, Any],
    tags_result: dict[str, Any] | None = None,
    *,
    appid: str | None = None,
) -> list[str]:
    """把 Steam 游戏信息与热门标签格式化为详情行。"""
    tags_result = tags_result or {}
    lines: list[str] = []
    if game_info.get("game_name"):
        lines.append(f'游戏名：{game_info["game_name"]}')
    if game_info.get("genres"):
        lines.append(f'类型：{game_info["genres"]}')
    tags = tags_result.get("tags")
    if tags:
        lines.append(f'热门标签：{", ".join(tags[:12])}')
    if game_info.get("supported_languages"):
        lines.append(f'支持语言：{game_info["supported_languages"]}')
    if game_info.get("release_date"):
        lines.append(f'发售日期：{game_info["release_date"]}')
    if game_info.get("publisher"):
        lines.append(f'发行商：{game_info["publisher"]}')
    lines.extend(format_price_lines(game_info))
    if game_info.get("region_note"):
        lines.append(f'注：{game_info["region_note"]}')
    resolved_appid = appid or game_info.get("steam_appid") or game_info.get("appid")
    if resolved_appid:
        lines.append(
            f"Steam商店页链接：{_STEAM_APP_URL_PREFIX}{resolved_appid}"
        )
    return lines


async def fetch_game_detail(
    appid: str,
) -> tuple[dict[str, Any], dict[str, Any], bytes | None]:
    """并发获取游戏信息、热门标签与截图；单项失败时返回兜底值。"""
    game_info_task = asyncio.create_task(asyncio.to_thread(get_game_info, appid))
    tags_task = asyncio.create_task(asyncio.to_thread(get_popular_tags, appid))
    shot_task = asyncio.create_task(take_app_screenshot(appid))
    game_info, tags_result, pic_data = await asyncio.gather(
        game_info_task, tags_task, shot_task, return_exceptions=True
    )
    if isinstance(game_info, BaseException):
        game_info = {"error": str(game_info)}
    if isinstance(tags_result, BaseException):
        tags_result = {}
    if isinstance(pic_data, BaseException):
        pic_data = None
    return game_info, tags_result, pic_data


async def build_game_detail_message(appid: str) -> MessageLike:
    """构建游戏详情消息（文本 + 截图/封面图）；获取失败返回错误文本。"""
    game_info, tags_result, pic_data = await fetch_game_detail(appid)
    if "error" in game_info:
        return f"游戏{appid}数据获取出错，请反馈"

    base_text = "\n".join(format_game_detail_lines(game_info, tags_result, appid=appid))
    if not pic_data:
        try:
            pic_data = await asyncio.to_thread(get_header_image_bytes, appid)
        except Exception as exc:  # noqa: BLE001 - 封面回落失败按无图处理
            logger.warning("Steam 封面回落失败 appid={}: {}", appid, exc)
            pic_data = None

    if pic_data:
        return text(base_text) + text("\n") + image(raw=pic_data)
    return base_text + "\n（截图获取失败，请点链接查看）"


async def send_with_fallback(message: MessageLike, matcher: Any) -> None:
    """发送详情消息；图片发送失败时重试一次，仍失败降级为纯文本。"""
    try:
        await send(message, matcher=matcher)
        return
    except SendError as exc:
        logger.warning("发送失败，重试一次: {}", exc)
        await asyncio.sleep(2)
        try:
            await send(message, matcher=matcher)
            return
        except SendError as retry_exc:
            logger.warning("重试仍失败，降级为纯文本: {}", retry_exc)

    plain = plaintext_of(message).strip()
    if plain:
        await send(plain, matcher=matcher)


async def send_game_detail(appid: str, matcher: Any) -> None:
    """构建并发送游戏详情（带图片发送失败降级）。"""
    message = await build_game_detail_message(appid)
    await send_with_fallback(message, matcher)
