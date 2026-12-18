"""find.py - 交互式搜索 Steam 游戏。"""

from __future__ import annotations

import asyncio
from urllib.parse import quote_plus

import httpx
from lxml import html

from nonebot import require

from nonebot.rule import to_me

from plugins.env_utils import get_http_proxy
from plugins.message_reaction import reaction_cleanup
from plugins.protocol import image, text
from plugins.steam_store import (
    fetch_game_detail,
    format_game_detail_lines,
    resolve_appid,
)
from plugins.steam_utils import get_header_image_bytes

require("nonebot_plugin_apscheduler")
from nonebot_plugin_alconna import Alconna, Args, Match, UniMessage, on_alconna  # noqa: E402


steam_searcher = on_alconna(
    Alconna("搜索steam游戏", Args["name?", str]["number?", int]),
    rule=None,  # 如果不想每次都 @ 的话
    aliases={"find"},
    priority=10,
    block=True,
)


@steam_searcher.handle()
async def handle_function(bot, event, name: Match[str]):
    cleanup = await reaction_cleanup(bot, event)
    steam_searcher.set_path_arg("_reaction_cleanup", cleanup)
    if name.available:
        steam_searcher.set_path_arg("name", name.result)
    else:
        steam_searcher.set_path_arg("name", None)


@steam_searcher.got_path("name", prompt="请输入要搜索的游戏名称")
async def send_message(name: str):
    cleanup = steam_searcher.get_path_arg("_reaction_cleanup", None)
    if name and name.strip():
        await get_message(name.strip(), cleanup)
    else:
        if cleanup:
            await cleanup()
        await steam_searcher.finish("请输入有效的游戏名称")


def _search_headers() -> dict[str, str]:
    return {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:138.0) "
            "Gecko/20100101 Firefox/138.0"
        ),
        "Accept": "text/javascript, text/html, application/xml, text/xml, */*",
        "Accept-Language": (
            "zh-CN,zh;q=0.8,zh-TW;q=0.7,zh-HK;q=0.5,"
            "en-US;q=0.3,en;q=0.2"
        ),
        "X-Requested-With": "XMLHttpRequest",
        "X-Prototype-Version": "1.7",
        "DNT": "1",
        "Sec-GPC": "1",
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-origin",
    }


async def get_message(name: str, cleanup=None):
    proxy_url = get_http_proxy()
    url = (
        "https://store.steampowered.com/search/?term="
        + quote_plus(name)
        + "&supportedlang=schinese%2Cenglish%2Ctchinese%2Cjapanese"
    )

    client_kwargs: dict = {"timeout": 15}
    if proxy_url:
        client_kwargs["proxy"] = proxy_url
        client_kwargs["verify"] = False
    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            response = await client.get(url, headers=_search_headers())
    except httpx.HTTPError:
        if cleanup:
            await cleanup()
        await steam_searcher.finish("请求失败")
        return

    if response.status_code != 200:
        if cleanup:
            await cleanup()
        await steam_searcher.finish("请求失败")
        return

    tree = html.fromstring(response.text)
    items = tree.xpath('//a[@data-gpnav="item"]')
    if not items:
        if cleanup:
            await cleanup()
        await steam_searcher.finish("什么都找不到呢")
        return

    game_titles: list[str] = []
    game_links: list[str] = []
    for i, item in enumerate(items[:5], 1):
        title = item.xpath('.//span[@class="title"]/text()')
        title_text = title[0].strip() if title else f"未知游戏{i}"
        game_titles.append(f"{i}. {title_text}")
        game_links.append(item.get("href"))

    await steam_searcher.send("搜索结果：\n" + "\n".join(game_titles))
    steam_searcher.set_path_arg("game_links", game_links)


@steam_searcher.got_path("number", prompt="请选择要查看的游戏编号,输入0退出")
async def get_choice(number: int):
    cleanup = steam_searcher.get_path_arg("_reaction_cleanup", None)
    game_links = steam_searcher.get_path_arg("game_links", [])
    if number == 0:
        if cleanup:
            await cleanup()
        await steam_searcher.finish("已退出")
    if not game_links or number < 1 or number > len(game_links):
        await steam_searcher.reject("无效的选择，请重试")
        return

    appid = resolve_appid(game_links[number - 1] or "")
    if not appid:
        if cleanup:
            await cleanup()
        await steam_searcher.finish("无效的链接")
        return

    game_info, tags_result, screenshot_bytes = await fetch_game_detail(appid)
    if "error" in game_info:
        if cleanup:
            await cleanup()
        await steam_searcher.finish(f"游戏{appid}数据获取出错，请反馈")
        return

    info_text = "\n".join(
        format_game_detail_lines(game_info, tags_result, appid=appid)
    )
    if not screenshot_bytes:
        fallback_bytes = await _async_header_image(appid)
        if fallback_bytes:
            screenshot_bytes = fallback_bytes

    if cleanup:
        await cleanup()
    if screenshot_bytes:
        await steam_searcher.finish(
            message=text(info_text) + text("\n") + image(raw=screenshot_bytes)
        )
    else:
        await steam_searcher.finish(message=UniMessage.text(info_text))


async def _async_header_image(appid: str) -> bytes | None:
    """在线程中获取封面图回落。"""
    try:
        return await asyncio.to_thread(get_header_image_bytes, appid)
    except Exception:  # noqa: BLE001 - 封面回落失败按无图处理
        return None
