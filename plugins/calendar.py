"""calendar.py - Steam 个人日历截图 / 文本回落。"""

from __future__ import annotations

import asyncio
import re

import requests
from bs4 import BeautifulSoup
from nonebot import on_command
from nonebot.adapters import Message
from nonebot.log import logger
from nonebot.params import CommandArg
from nonebot.rule import to_me
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeout

from plugins.env_utils import get_proxies
from plugins.error_logger import log_error
from plugins.message_reaction import reaction_cleanup
from plugins.playwright_utils import (
    cookie_file_to_header,
    create_page,
    ensure_browser,
    is_playwright_enabled,
)
from plugins.protocol import image, send


calendar = on_command(
    "calendar",
    rule=to_me(),
    aliases={"cale", "愿望单", "冤枉单", "任务"},
    priority=10,
    block=True,
)


@calendar.handle()
async def handle_function(bot, event, args: Message = CommandArg()):
    cleanup = await reaction_cleanup(bot, event)
    try:
        pic_data = None
        if is_playwright_enabled():
            try:
                pic_data = await take_screenshot()
            except Exception as exc:  # noqa: BLE001 - 截图失败回落文本
                log_error("calendar.take_screenshot", f"日历截图异常: {exc}")

        if pic_data:
            await send(image(raw=pic_data), matcher=calendar)
        else:
            calendar_text = await fetch_calendar_text()
            await send(calendar_text, matcher=calendar)
    finally:
        if cleanup:
            await cleanup()


async def fetch_calendar_text() -> str:
    """Playwright 禁用/失败时，用 requests 抓取日历页面并提取游戏列表。"""
    return await asyncio.to_thread(_fetch_calendar_text_sync)


def _fetch_calendar_text_sync() -> str:
    """同步实现；请求异常返回错误文本，永不抛异常。"""
    url = "https://store.steampowered.com/personalcalendar/"
    try:
        proxies = get_proxies()
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
            "Cookie": cookie_file_to_header(),
        }
        resp = requests.get(
            url,
            headers=headers,
            timeout=30,
            proxies=proxies,
            verify=not bool(proxies),
        )
        resp.raise_for_status()

        soup = BeautifulSoup(resp.text, "html.parser")
        title_tag = soup.find("title")
        title_text = title_tag.get_text(strip=True) if title_tag else ""
        title_lower = title_text.lower()
        if "login" in resp.url.lower() or any(
            keyword in title_lower
            for keyword in ("sign in", "login", "welcome to steam")
        ):
            return (
                "⚠️ 个人日历需要登录态，当前无法用 requests 访问。\n"
                "请刷新 Playwright Cookie（运行 python scripts/get_steam_cookies.py）"
                "或启用 Playwright（PLAYWRIGHT_ENABLED=true）后重试"
            )

        games: list[tuple[str, str]] = []
        seen: set[str] = set()
        for anchor in soup.select('a[href*="/app/"]'):
            href = anchor.get("href")
            if not isinstance(href, str):
                continue
            match = re.search(r"(?:app/)(\d+)", href)
            if not match:
                continue
            appid = match.group(1)
            if appid in seen:
                continue
            name = anchor.get_text(strip=True)
            if not name:
                continue
            seen.add(appid)
            games.append((appid, name))
            if len(games) >= 20:
                break

        header_line = "🗓 个人日历（Playwright 已禁用，用 requests 回落）"
        if games:
            lines = [header_line]
            for _appid, name in games:
                lines.append(f"· {name}")
            return "\n".join(lines)

        return f"{header_line}\n未解析到游戏列表（可能页面结构变化或未登录）"
    except Exception as exc:  # noqa: BLE001 - 返回用户友好错误
        return f"⚠️ 日历请求失败: {exc}"


async def take_screenshot() -> bytes | None:
    """使用全局共享浏览器抓取个人日历页面截图，失败返回 None。"""
    if not is_playwright_enabled():
        return None
    if not await ensure_browser():
        return None

    url = "https://store.steampowered.com/personalcalendar/"
    page = await create_page(load_cookie=True)
    if page is None:
        return None
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=60000)
        try:
            return await page.locator(
                'xpath=//div[@class="_1ogG0o0tuYDOljO3JVMG4j '
                'p6KFiyUG9MYjbErC0_SGJ Panel Focusable"]'
            ).screenshot()
        except PlaywrightTimeout:
            logger.warning("日历截图超时，30 秒内元素未出现")
            return None
        except PlaywrightError as exc:
            logger.warning("日历页面截图失败: {}", getattr(exc, "message", exc))
            return None
    finally:
        await page.context.close()
