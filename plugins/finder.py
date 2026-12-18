from __future__ import annotations

import asyncio
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup, Tag
from playwright.async_api import async_playwright

from nonebot import on_command
from nonebot.adapters import Message
from nonebot.params import CommandArg
from nonebot.rule import to_me

from plugins.env_utils import get_http_proxy, get_proxies
from plugins.error_logger import log_error
from plugins.message_reaction import reaction_cleanup
from plugins.net_utils import is_safe_public_url, is_safe_public_url_async
from plugins.playwright_utils import (
    _save_failure_screenshot,
    get_headless,
    is_playwright_enabled,
)
from plugins.protocol import image, send
from plugins.steam_utils import extract_steam_id, get_header_image_bytes

finder = on_command("finder", rule=to_me(), aliases={"finder"}, priority=10, block=True)


async def _validate_url(url: str) -> bool:
    return await is_safe_public_url_async(url)


@finder.handle()
async def handle_function(bot, event, args: Message = CommandArg()):
    cleanup = await reaction_cleanup(bot, event)
    try:
        url = args.extract_plain_text().strip()
        if not await _validate_url(url):
            await send("请输入合法的公网 http/https 链接", matcher=finder)
            return

        title = await fetch_title(url)
        pic_data = None
        try:
            pic_data = await take_screenshot(url)
        except Exception as e:
            log_error("finder.handle_function", f"截图异常: {e}")
        if not pic_data and is_playwright_enabled():
            pic_data = await asyncio.to_thread(_requests_image_fallback, url)
        if pic_data:
            await send(image(raw=pic_data), matcher=finder)
        else:
            note = (
                "（截图已禁用，且未找到可回落的图片）"
                if not is_playwright_enabled()
                else "（截图失败）"
            )
            await send(f"{title}\n{note}", matcher=finder)
    finally:
        if cleanup:
            await cleanup()


def _fetch_title_sync(url: str) -> str:
    try:
        kwargs: dict = {"timeout": 15}
        proxy_cfg = get_proxies()
        if proxy_cfg:
            kwargs["proxies"] = proxy_cfg
        response = requests.get(url, **kwargs)
        response.raise_for_status()
        soup = BeautifulSoup(response.content, "html.parser")
        title_tag = soup.find("title")
        if title_tag:
            return f"网页标题: {title_tag.get_text(strip=True)}"
        return "出现异常"
    except requests.exceptions.RequestException as e:
        return f"请求出错: {e}"


async def fetch_title(url: str) -> str:
    return await asyncio.to_thread(_fetch_title_sync, url)


def _requests_image_fallback(url: str) -> bytes | None:
    """Playwright 禁用/失败时，用 requests 抓取页面图片作为回落。"""
    try:
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/120.0.0.0 Safari/537.36"
            ),
        }
        proxies = get_proxies()
        request_kwargs: dict = {"headers": headers, "timeout": 30}
        if proxies:
            request_kwargs["proxies"] = proxies

        appid = extract_steam_id(url)
        if appid:
            cover = get_header_image_bytes(appid)
            if cover:
                return cover

        resp = requests.get(url, **request_kwargs)
        resp.raise_for_status()
        if "image" in resp.headers.get("Content-Type", "").lower():
            return resp.content
        soup = BeautifulSoup(resp.content, "html.parser")

        image_url = ""
        og = soup.find("meta", property="og:image")
        if isinstance(og, Tag):
            content = og.get("content")
            if isinstance(content, str):
                image_url = content.strip()
        if not image_url:
            img = soup.find("img", src=True)
            if isinstance(img, Tag):
                src = img.get("src")
                if isinstance(src, str):
                    image_url = src.strip()
        if not image_url or image_url.startswith("data:"):
            return None

        image_url = urljoin(resp.url, image_url)
        if not is_safe_public_url(image_url):
            return None
        img_resp = requests.get(image_url, **request_kwargs)
        img_resp.raise_for_status()
        return img_resp.content
    except Exception as e:
        log_error("finder._requests_image_fallback", f"图片回落失败: {url} {e}")
        return None


async def take_screenshot(url: str):
    if not is_playwright_enabled():
        return await asyncio.to_thread(_requests_image_fallback, url)
    if not await is_safe_public_url_async(url):
        return None
    browser = None
    context = None
    page = None
    async with async_playwright() as p:
        try:
            ctx_kwargs: dict = {}
            proxy = get_http_proxy()
            if proxy:
                ctx_kwargs["proxy"] = {"server": proxy}
            browser = await p.chromium.launch(headless=get_headless(), slow_mo=1000)
            context = await browser.new_context(**ctx_kwargs)
            page = await context.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=60000)
            return await page.screenshot()
        except Exception as e:
            log_error("finder.take_screenshot", f"截图异常: {e}")
            if page is not None:
                await _save_failure_screenshot(page, "finder")
            return None
        finally:
            if context is not None:
                try:
                    await context.close()
                except Exception:
                    pass
            if browser is not None:
                try:
                    await browser.close()
                except Exception:
                    pass
