import asyncio
import re

import requests
from bs4 import BeautifulSoup
from nonebot import on_command
from nonebot.adapters import Message

from nonebot.params import CommandArg
from nonebot.rule import to_me
from playwright.async_api import async_playwright
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeout

from plugins import config as cfg
from plugins.env_utils import get_proxies
from plugins.playwright_utils import (
    load_cookie_file,
    get_headless,
    is_playwright_enabled,
    cookie_file_to_header,
)
from plugins.message_reaction import reaction_cleanup
from plugins.error_logger import log_error
from plugins.protocol import image, send


browser = None
page = None


async def init_playwright():
    global browser, page
    if browser is None:
        playwright = await async_playwright().start()
        browser = await playwright.chromium.launch(headless=get_headless())

        # playwright 的 cookie 严格区分站点，使用共享函数从文件加载
        context = await browser.new_context(proxy={"server": cfg.HTTP_PROXY})
        await load_cookie_file(context)
        page = await context.new_page()
        # await page.set_viewport_size(({"width": 800, "height": 1920}))


calendar = on_command("calendar", rule=to_me(), aliases={"cale", "愿望单", "冤枉单","任务"}, priority=10, block=True)


@calendar.handle()

async def handle_function(bot, event, args: Message = CommandArg()):
    cleanup = await reaction_cleanup(bot, event)

    pic_data = None
    if is_playwright_enabled():
        try:
            pic_data = await take_screenshot()
        except Exception as e:
            log_error("calendar.take_screenshot", f"日历截图异常: {e}")

    if pic_data:
        await send(image(raw=pic_data), matcher=calendar)
    else:
        # Playwright 禁用或截图失败（浏览器不可用等）→ requests 文本回落
        calendar_text = await fetch_calendar_text()
        await send(calendar_text, matcher=calendar)

    if cleanup: await cleanup()


async def fetch_calendar_text() -> str:
    """
    Playwright 禁用时，用 requests 抓取 Steam 个人日历页面并提取游戏列表。

    同步网络请求放到线程中执行，避免阻塞事件循环。

    Returns:
        str: 面向用户的日历文本。
    """
    return await asyncio.to_thread(_fetch_calendar_text_sync)


def _fetch_calendar_text_sync() -> str:
    """
    同步实现：Cookie 由 PLAYWRIGHT_COOKIE_FILE 转换为请求头（未配置则匿名访问）。
    检测到登录页时提示刷新 cookie / 启用 Playwright；解析不到游戏时给出标题提示；
    请求异常返回错误文本。永不抛异常。
    """
    url = "https://store.steampowered.com/personalcalendar/"
    try:
        proxies = get_proxies()
        headers = {
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) "
                           "Chrome/120.0.0.0 Safari/537.36"),
            "Cookie": cookie_file_to_header(),
        }
        resp = requests.get(url, headers=headers, timeout=30, proxies=proxies,
                            verify=not bool(proxies))
        resp.raise_for_status()

        # 登录页检测：最终 URL 或 <title> 命中登录特征
        soup = BeautifulSoup(resp.text, "html.parser")
        title_tag = soup.find("title")
        title_text = title_tag.get_text(strip=True) if title_tag else ""
        title_lower = title_text.lower()
        if "login" in resp.url.lower() or any(
            keyword in title_lower for keyword in ("sign in", "login", "welcome to steam")
        ):
            return (
                "⚠️ 个人日历需要登录态，当前无法用 requests 访问。\n"
                "请刷新 Playwright Cookie（运行 python scripts/get_steam_cookies.py）"
                "或启用 Playwright（PLAYWRIGHT_ENABLED=true）后重试"
            )

        # 解析 /app/<appid> 链接，按 appid 去重保序，最多 20 条
        games: list[tuple[str, str]] = []
        seen: set[str] = set()
        for a in soup.select('a[href*="/app/"]'):
            href = a.get("href")
            if not isinstance(href, str):
                continue
            m = re.search(r"(?:app/)(\d+)", href)
            if not m:
                continue
            appid = m.group(1)
            if appid in seen:
                continue
            name = a.get_text(strip=True)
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
    except Exception as e:
        return f"⚠️ 日历请求失败: {e}"


async def take_screenshot():
    if not is_playwright_enabled():
        print("[calendar] PLAYWRIGHT_ENABLED=false，跳过日历截图")
        return None
    url = "https://store.steampowered.com/personalcalendar/"
    print("start_screenshot")
    await init_playwright()
    print("new_browser")
    if page:
        await page.goto(url, wait_until="domcontentloaded", timeout=60000)
        print("page_goto")
        
        print("screenshot_bytes")
        # screenshot_bytes = await page.locator('xpath=//div[@class="glance_ctn"]').screenshot()
        try:
            # 例如等待某个元素并截图
            screenshot_bytes = await page.locator('xpath=//div[@class="_1ogG0o0tuYDOljO3JVMG4j p6KFiyUG9MYjbErC0_SGJ Panel Focusable"]').screenshot()
        except PlaywrightTimeout:
            print("截图超时，30 秒内元素未出现")
            screenshot_bytes = None
        except PlaywrightError as e:
            print("页面打开失败:", e.message)
            screenshot_bytes = None

        # print(type(screenshot_bytes))
        # base64_data = base64.b64encode(screenshot_bytes).decode("utf-8")
        return screenshot_bytes
    else:
        print("Playwright初始化失败")
