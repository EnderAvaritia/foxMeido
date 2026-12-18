"""steam_tools.py - AI 对话可用的 Steam 只读工具。"""

from __future__ import annotations

import asyncio
import re
from typing import Any
from urllib.parse import urlencode

import httpx
from nonebot.log import logger

from plugins.chat.tools import ToolContext, ToolRegistry, ToolResult
from plugins.env_utils import get_httpx_proxy
from plugins.steam_store import format_game_detail_lines, resolve_appid
from plugins.steam_utils import (
    get_game_info,
    get_multi_region_prices,
    get_popular_tags,
)

_STEAM_SEARCH_URL = "https://store.steampowered.com/api/storesearch/"
_SEARCH_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:138.0) "
        "Gecko/20100101 Firefox/138.0"
    ),
    "Accept": "application/json, text/javascript, */*; q=0.01",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}
_MAX_SEARCH_QUERY_LENGTH = 100
_MAX_SEARCH_LIMIT = 10
_MAX_PRICE_REGIONS = 15


def _resolve_tool_appid(value: Any) -> str | None:
    """解析工具传入的 AppID/商店链接；纯数字允许 1-11 位（如 730）。"""
    if isinstance(value, int) and not isinstance(value, bool):
        token = str(value)
    elif isinstance(value, str):
        token = value.strip()
    else:
        return None
    if not token:
        return None
    if token.isdigit():
        return token if 1 <= len(token) <= 11 else None
    return resolve_appid(token)


def _parse_limit(value: Any, default: int = 5) -> int:
    """解析并限制搜索结果数量。"""
    if isinstance(value, bool) or value is None:
        return default
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, min(parsed, _MAX_SEARCH_LIMIT))


def _format_search_price(item_price: Any) -> str:
    """格式化 storesearch 返回的价格摘要。"""
    if not isinstance(item_price, dict):
        return ""
    final = item_price.get("final")
    if final == 0:
        return "免费"
    formatted = str(item_price.get("final_formatted") or "").strip()
    if not formatted:
        currency = str(item_price.get("currency") or "").strip()
        if final is not None:
            try:
                formatted = f"{int(final) / 100:.2f} {currency}".strip()
            except (TypeError, ValueError):
                formatted = ""
    discount = item_price.get("discount_percent")
    if formatted and isinstance(discount, int) and discount > 0:
        return f"{formatted}（-{discount}%）"
    return formatted


async def search_games(query: str, limit: int = 5) -> list[dict[str, str]]:
    """调用 Steam storesearch API 搜索游戏，返回精简结果列表。"""
    params = {"term": query, "l": "schinese"}
    try:
        from plugins.config import STEAM_CC

        if STEAM_CC:
            params["cc"] = STEAM_CC
    except Exception:  # noqa: BLE001 - 配置读取失败不影响搜索
        pass

    url = f"{_STEAM_SEARCH_URL}?{urlencode(params)}"
    client_kwargs: dict[str, Any] = {"timeout": 15.0}
    proxy = get_httpx_proxy()
    if proxy:
        client_kwargs["proxy"] = proxy
        client_kwargs["verify"] = False

    async with httpx.AsyncClient(**client_kwargs) as client:
        response = await client.get(url, headers=_SEARCH_HEADERS)
        response.raise_for_status()
        payload = response.json()

    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return []

    results: list[dict[str, str]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        appid = item.get("id")
        name = item.get("name")
        if appid is None or str(appid).strip() == "" or not name:
            continue
        results.append(
            {
                "appid": str(appid),
                "name": str(name).strip(),
                "price": _format_search_price(item.get("price")),
            }
        )
        if len(results) >= max(1, min(limit, _MAX_SEARCH_LIMIT)):
            break
    return results


async def _steam_search_handler(
    args: dict[str, Any], _context: ToolContext
) -> ToolResult:
    query = args.get("query")
    if not isinstance(query, str) or not query.strip():
        return ToolResult("请提供要搜索的游戏名称")
    query = query.strip()
    if len(query) > _MAX_SEARCH_QUERY_LENGTH:
        return ToolResult(f"搜索关键词过长（最多 {_MAX_SEARCH_QUERY_LENGTH} 个字符）")

    limit = _parse_limit(args.get("limit"))
    try:
        results = await search_games(query, limit)
    except Exception as exc:  # noqa: BLE001 - 不向模型暴露网络异常细节
        logger.warning("Steam 搜索工具失败: {}: {}", type(exc).__name__, exc)
        return ToolResult("Steam 搜索暂时不可用，请稍后重试")

    if not results:
        return ToolResult(f"未找到与「{query}」匹配的 Steam 游戏")

    lines = [f"Steam 搜索结果（关键词：{query}）："]
    for index, item in enumerate(results, 1):
        price = f" {item['price']}" if item.get("price") else ""
        lines.append(f"{index}. {item['name']}（AppID {item['appid']}）{price}")
    lines.append("可使用 steam_game_detail 查询详情，或 steam_region_price 查询区域价格。")
    return ToolResult("\n".join(lines))


async def _steam_game_detail_handler(
    args: dict[str, Any], _context: ToolContext
) -> ToolResult:
    appid = _resolve_tool_appid(args.get("game"))
    if not appid:
        return ToolResult("无法识别 Steam AppID 或商店链接")

    try:
        game_info, tags_result = await asyncio.gather(
            asyncio.to_thread(get_game_info, appid),
            asyncio.to_thread(get_popular_tags, appid),
            return_exceptions=True,
        )
    except Exception as exc:  # noqa: BLE001 - gather 自身异常保护
        logger.warning("Steam 详情工具失败 appid={}: {}: {}", appid, type(exc).__name__, exc)
        return ToolResult(f"获取 Steam 游戏 {appid} 详情失败，请稍后重试")

    if isinstance(game_info, BaseException) or not isinstance(game_info, dict):
        logger.warning(
            "Steam 详情工具获取失败 appid={} error={}",
            appid,
            type(game_info).__name__ if isinstance(game_info, BaseException) else "invalid",
        )
        return ToolResult(f"获取 Steam 游戏 {appid} 详情失败，请稍后重试")
    if "error" in game_info:
        return ToolResult(f"获取 Steam 游戏 {appid} 详情失败，请检查 AppID 是否正确")

    tags = tags_result if isinstance(tags_result, dict) else {}
    lines = format_game_detail_lines(game_info, tags, appid=appid)
    if not lines:
        return ToolResult(f"Steam 游戏 {appid} 没有可显示的详情")
    return ToolResult("\n".join(lines))


def _default_price_regions() -> list[str]:
    """读取默认比价区域列表。"""
    from plugins import config as config_module

    return list(config_module.PRICE_REGIONS)


def _parse_price_regions(raw: Any) -> tuple[list[str], str]:
    """解析工具传入的区域列表，返回 (区域列表, 错误信息)。"""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return _default_price_regions(), ""

    if isinstance(raw, str):
        parts: list[Any] = re.split(r"[,，\s]+", raw.strip())
    elif isinstance(raw, (list, tuple)):
        parts = list(raw)
    else:
        return [], "regions 参数需为逗号分隔的区域码字符串"

    regions: list[str] = []
    for part in parts:
        if not isinstance(part, str):
            continue
        cc = part.strip().lower()
        if len(cc) == 2 and cc.isalpha() and cc not in regions:
            regions.append(cc)
    if not regions:
        return [], "区域码格式不正确，请使用两位字母区域码，如 cn,us,jp"
    if len(regions) > _MAX_PRICE_REGIONS:
        return [], f"一次最多查询 {_MAX_PRICE_REGIONS} 个区域"
    return regions, ""


def _format_region_price_result(data: dict[str, Any]) -> str:
    """把 get_multi_region_prices 结果格式化为工具文本。"""
    appid = data.get("appid")
    name = data.get("name") or f"AppID {appid}"
    lines = [f"{name}（AppID {appid}）区域价格："]

    rows = [row for row in data.get("rows") or [] if isinstance(row, dict)]
    rows.sort(
        key=lambda row: (
            row.get("cny") is None,
            row.get("cny") if isinstance(row.get("cny"), (int, float)) else 0.0,
        )
    )
    for row in rows:
        cc = str(row.get("cc") or "").upper()
        if row.get("is_free"):
            lines.append(f"{cc}：免费")
            continue
        local = str(row.get("final_formatted") or "").strip()
        if not local:
            local = f"{row.get('final', 0):.2f} {row.get('currency') or ''}".strip()
        cny = row.get("cny")
        tail = ""
        if row.get("currency") != "CNY" and isinstance(cny, (int, float)):
            tail = f" ≈¥{cny:,.2f}"
        discount = ""
        percent = row.get("discount_percent")
        if isinstance(percent, int) and percent > 0:
            original = str(row.get("initial_formatted") or "").strip()
            if original:
                discount = f"（-{percent}%，原价 {original}）"
        lines.append(f"{cc}：{local}{tail}{discount}")

    locked = [str(cc).upper() for cc in data.get("locked") or []]
    if locked:
        lines.append("锁区/下架：" + "、".join(locked))
    unavailable = [str(cc).upper() for cc in data.get("unavailable") or []]
    if unavailable:
        lines.append("无价格（未上架/不可购买）：" + "、".join(unavailable))
    failed = [str(cc).upper() for cc in data.get("failed") or []]
    if failed:
        lines.append("请求失败（网络异常）：" + "、".join(failed))

    priced = [
        row
        for row in rows
        if not row.get("is_free") and isinstance(row.get("cny"), (int, float))
    ]
    if priced:
        cheapest = min(priced, key=lambda row: row["cny"])
        lines.append(f"最低：{str(cheapest.get('cc') or '').upper()} ¥{cheapest['cny']:,.2f}")
    return "\n".join(lines)


async def _steam_region_price_handler(
    args: dict[str, Any], _context: ToolContext
) -> ToolResult:
    appid = _resolve_tool_appid(args.get("game"))
    if not appid:
        return ToolResult("无法识别 Steam AppID 或商店链接")

    regions, error = _parse_price_regions(args.get("regions"))
    if error:
        return ToolResult(error)

    try:
        data = await asyncio.to_thread(get_multi_region_prices, appid, regions)
    except Exception as exc:  # noqa: BLE001 - 不向模型暴露内部异常细节
        logger.warning("Steam 价格工具失败 appid={}: {}: {}", appid, type(exc).__name__, exc)
        return ToolResult("Steam 区域价格查询暂时不可用，请稍后重试")

    if not isinstance(data, dict):
        return ToolResult("Steam 区域价格查询返回异常")
    if data.get("error") and not data.get("rows"):
        return ToolResult(str(data["error"]))
    return ToolResult(_format_region_price_result(data))


def register_steam_tools(registry: ToolRegistry) -> None:
    """向对话工具注册表注册 Steam 只读工具。"""
    registry.register(
        "steam_search_games",
        (
            "搜索 Steam 商店游戏，返回候选游戏名称、AppID 与价格。"
            "用户想找游戏或不确定 AppID 时先调用。只读查询，不会修改任何数据。"
        ),
        {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "要搜索的游戏名称或关键词",
                },
                "limit": {
                    "type": "integer",
                    "description": "返回结果数量，1-10，默认 5",
                },
            },
            "required": ["query"],
        },
        _steam_search_handler,
    )
    registry.register(
        "steam_game_detail",
        (
            "查询指定 Steam 游戏的详情：名称、类型、热门标签、支持语言、发售日期、"
            "发行商和价格。参数可以是 AppID 或 Steam 商店链接。只读查询。"
        ),
        {
            "type": "object",
            "properties": {
                "game": {
                    "type": "string",
                    "description": "Steam AppID 或 Steam 商店链接",
                },
            },
            "required": ["game"],
        },
        _steam_game_detail_handler,
    )
    registry.register(
        "steam_region_price",
        (
            "查询指定 Steam 游戏在多个区域的价格并按折合人民币比较。"
            "参数可以是 AppID 或 Steam 商店链接。只读查询。"
        ),
        {
            "type": "object",
            "properties": {
                "game": {
                    "type": "string",
                    "description": "Steam AppID 或 Steam 商店链接",
                },
                "regions": {
                    "type": "string",
                    "description": "可选，逗号分隔的两位区域码，如 cn,us,jp；留空使用默认区域",
                },
            },
            "required": ["game"],
        },
        _steam_region_price_handler,
    )
