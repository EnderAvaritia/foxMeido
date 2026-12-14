from nonebot import on_command
from nonebot.rule import to_me
from nonebot.adapters import Message
from nonebot.params import CommandArg
# from nonebot.adapters.onebot.v11 import Bot, MessageEvent, MessageSegment
try:
    from nonebot.adapters.qq import MessageSegment
except ImportError:
    from nonebot.adapters.onebot.v11 import MessageSegment

import base64
import asyncio
import requests
from bs4 import BeautifulSoup, Tag
from playwright.async_api import async_playwright
from urllib.parse import urljoin

from plugins.env_utils import get_proxies, get_http_proxy
from plugins.playwright_utils import get_headless, is_playwright_enabled, _save_failure_screenshot
from plugins.steam_utils import extract_steam_id, get_header_image_bytes
from plugins.error_logger import log_error
from plugins.message_reaction import reaction_cleanup

finder = on_command("finder", rule=to_me(), aliases={"finder"}, priority=10, block=True)

@finder.handle()
async def handle_function(bot, event, args: Message = CommandArg()):
    cleanup = await reaction_cleanup(bot, event)
    # goodId = args.extract_plain_text()
    # goodIdList = goodId.split()
    # message = "\n".join(goodIdList)
    # await finder.send(message)
    
    url = args.extract_plain_text()
    print(url)
    title = await fetch_title(url)
    # await finder.send(title)
    print(title)
    # pic_base64 = await take_screenshot(url)
    # print ("pic_base64")
    # pic = MessageSegment.image(f'base64://{pic_base64}')
    # await finder.send(pic)
    # pic = MessageSegment.file_image(take_screenshot(url))
    
    pic_data = None
    try:
        pic_data = await take_screenshot(url)
    except Exception as e:
        log_error("finder.handle_function", f"截图异常: {e}")
    if not pic_data and is_playwright_enabled():
        # Playwright 已启用但不可用/截图失败 → requests 图片回落
        pic_data = await asyncio.to_thread(_requests_image_fallback, url)
    if pic_data:
        pic = MessageSegment.image(f"base64://{base64.b64encode(pic_data).decode()}")
        print(type(pic_data))
        print(type(pic))
        await finder.send(pic)
    else:
        note = "（截图已禁用，且未找到可回落的图片）" if not is_playwright_enabled() else "（截图失败）"
        await finder.send(f"{title}\n{note}")
    if cleanup: await cleanup()
    
async def fetch_title(url: str) -> str:
    try:
        # 发送HTTP GET请求
        request_kwargs = {}
        proxy_cfg = get_proxies()
        if proxy_cfg:
            request_kwargs["proxies"] = proxy_cfg
            request_kwargs["verify"] = False
        response = requests.get(url, **request_kwargs)
        response.raise_for_status()
        print(response.status_code)

        # 解析网页内容
        soup = BeautifulSoup(response.content, 'html.parser')

        # 提取<title>标签内容
        title_tag = soup.find('title')
        if title_tag:
            return f"网页标题: {title_tag.string.strip()}"

        return "出现异常"
    except requests.exceptions.RequestException as e:
        return f"请求出错: {e}"
        
def _requests_image_fallback(url: str) -> bytes | None:
    """
    Playwright 禁用时，用 requests 抓取页面图片作为回落。

    优先识别 Steam AppID 并用 Steam Store API 取封面图（与 idAuto 同款回落）；
    识别不到或封面获取失败时，解析页面 ``<meta og:image>`` 或首个 ``img[src]``
    并下载图片原始字节。

    Returns:
        bytes | None: 图片字节，全部失败返回 None。
    """
    try:
        headers = {
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) "
                           "Chrome/120.0.0.0 Safari/537.36"),
        }
        proxies = get_proxies()
        request_kwargs = {"headers": headers, "timeout": 30}
        if proxies:
            request_kwargs["proxies"] = proxies
            request_kwargs["verify"] = False

        appid = extract_steam_id(url)
        if appid:
            print(f"[finder] 识别 Steam AppID={appid}，改用封面图回落")
            cover = get_header_image_bytes(appid)
            if cover:
                return cover

        resp = requests.get(url, **request_kwargs)
        resp.raise_for_status()
        # URL 本身就是图片时直接返回字节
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
        # 跳过 data URI 等无法用 requests 下载的来源
        if not image_url or image_url.startswith("data:"):
            return None

        image_url = urljoin(resp.url, image_url)
        img_resp = requests.get(image_url, **request_kwargs)
        img_resp.raise_for_status()
        return img_resp.content
    except Exception as e:
        log_error("finder._requests_image_fallback", f"图片回落失败: {url} {e}")
        return None


async def take_screenshot(url: str):
    if not is_playwright_enabled():
        print("[finder] PLAYWRIGHT_ENABLED=false，改用 requests 回落")
        return await asyncio.to_thread(_requests_image_fallback, url)
    async with async_playwright() as p:
        print("p")
        try:
            ctx_kwargs = {}
            proxy = get_http_proxy()
            if proxy:
                ctx_kwargs["proxy"] = {"server": proxy}
            
            browser = await p.chromium.launch(headless=get_headless(), slow_mo=1000)
            context = await browser.new_context(**ctx_kwargs)
            page = await context.new_page()
            print("new")
            await page.goto(url, wait_until="domcontentloaded", timeout=60000)
            print("goto")

            print("screenshot_bytes")
            screenshot_bytes = await page.screenshot()
            
            print(type(screenshot_bytes))
            
            await browser.close()
            
            return screenshot_bytes
        except Exception as e:
            log_error("finder.take_screenshot", f"截图异常: {e}")
            # 截图失败时尝试保存当前页面快照用于调试
            page = locals().get('page')
            if page:
                await _save_failure_screenshot(page, "finder")
            try:
                browser = locals().get('browser')
                if browser:
                    await browser.close()
            except Exception:
                pass
            return None