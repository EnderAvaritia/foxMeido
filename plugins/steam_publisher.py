"""steam_publisher.py - Steam 发行商页面查询的共享实现。"""

from __future__ import annotations

import asyncio
import re
from urllib.parse import quote

import requests
from bs4 import BeautifulSoup

from plugins.env_utils import get_proxies
from plugins.playwright_utils import (
    publisher_screenshot_failure_message,
    take_publisher_screenshot,
)
from plugins.protocol import MessageLike, image, text

_PUBLISHER_RE = re.compile(r"(?<=publisher/)([^/?#\s]+)")


def extract_publisher(raw: str) -> str | None:
    """从发行商 URL/文本中提取 publisher slug。"""
    matches = _PUBLISHER_RE.findall(raw or "")
    return matches[0] if matches else None


def _fetch_title_sync(url: str) -> str:
    try:
        kwargs: dict = {"timeout": 15}
        proxies = get_proxies()
        if proxies:
            kwargs["proxies"] = proxies
        response = requests.get(url, **kwargs)
        response.raise_for_status()
        soup = BeautifulSoup(response.content, "html.parser")
        title_tag = soup.find("title")
        if title_tag:
            return title_tag.get_text(strip=True)
        return "出现异常"
    except requests.exceptions.RequestException as e:
        return f"请求出错: {e}"


async def fetch_title(url: str) -> str:
    """在线程中请求发行商页面标题，避免阻塞事件循环。"""
    return await asyncio.to_thread(_fetch_title_sync, url)


async def build_publisher_message(publisher: str) -> MessageLike:
    """构造发行商页面查询结果（标题 + 截图 / 失败说明）。"""
    url = (
        f"https://store.steampowered.com/publisher/{quote(publisher, safe='')}"
        "?flavor=all_upcoming"
    )
    title = await fetch_title(url)

    if title in ("Steam 搜索", "Steam Search"):
        return f"{publisher}无效"
    if title == "站点错误":
        return f"{publisher}锁区看不见"

    pic_data = await take_publisher_screenshot(url)
    if pic_data:
        return text(title) + image(raw=pic_data)
    return publisher_screenshot_failure_message(title)
