"""Steam 只读 AI 工具测试（全部使用离线 mock）。"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from plugins import steam_tools
from plugins.chat import llm
from plugins.chat.tools import ToolContext, ToolRegistry


def _run_tool(registry: ToolRegistry, name: str, arguments: dict):
    return asyncio.run(
        registry.execute(
            name,
            json.dumps(arguments, ensure_ascii=False),
            ToolContext(user_key="10001"),
        )
    )


def test_steam_tools_registered_with_specs():
    registry = ToolRegistry()
    steam_tools.register_steam_tools(registry)
    names = [spec["function"]["name"] for spec in registry.specs()]
    assert names == [
        "steam_search_games",
        "steam_game_detail",
        "steam_region_price",
    ]
    specs = {spec["function"]["name"]: spec["function"] for spec in registry.specs()}
    assert specs["steam_search_games"]["parameters"]["required"] == ["query"]
    assert specs["steam_game_detail"]["parameters"]["required"] == ["game"]
    assert specs["steam_region_price"]["parameters"]["required"] == ["game"]


def test_build_tool_registry_registers_steam_tools(monkeypatch):
    monkeypatch.setattr(llm, "_load_paint_config", lambda: None)
    monkeypatch.setattr(llm, "_archive_tools_available", lambda: False)
    registry = llm.build_tool_registry("u")
    names = [spec["function"]["name"] for spec in registry.specs()]
    assert names == [
        "steam_search_games",
        "steam_game_detail",
        "steam_region_price",
    ]

    disabled = SimpleNamespace(steam_tools_enabled=False, tool_timeout_seconds=30.0)
    registry = llm.build_tool_registry("u", config=disabled)
    assert registry.has_tools() is False


def test_resolve_tool_appid_supports_small_ids_and_urls():
    assert steam_tools._resolve_tool_appid(730) == "730"
    assert steam_tools._resolve_tool_appid("570") == "570"
    assert (
        steam_tools._resolve_tool_appid(
            "https://store.steampowered.com/app/730/Counter-Strike_2/"
        )
        == "730"
    )
    assert steam_tools._resolve_tool_appid(True) is None
    assert steam_tools._resolve_tool_appid("not-an-app") is None


def test_search_games_parses_storesearch_response(monkeypatch):
    captured: dict = {}

    class FakeResponse:
        def raise_for_status(self):
            captured["checked"] = True

        def json(self):
            return {
                "items": [
                    {
                        "id": 730,
                        "name": "Counter-Strike 2",
                        "price": {"final": 0, "currency": "USD"},
                    },
                    {
                        "id": 570,
                        "name": "Dota 2",
                        "price": {
                            "final": 1999,
                            "final_formatted": "$19.99",
                            "currency": "USD",
                            "discount_percent": 50,
                        },
                    },
                    {"id": 999, "name": "No Price"},
                ]
            }

    class FakeClient:
        def __init__(self, **kwargs):
            captured["client_kwargs"] = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, headers=None):
            captured["url"] = url
            captured["headers"] = headers
            return FakeResponse()

    monkeypatch.setattr(steam_tools.httpx, "AsyncClient", FakeClient)
    results = asyncio.run(steam_tools.search_games("dota", 2))
    assert captured["checked"] is True
    assert "term=dota" in captured["url"]
    assert "l=schinese" in captured["url"]
    assert results == [
        {"appid": "730", "name": "Counter-Strike 2", "price": "免费"},
        {"appid": "570", "name": "Dota 2", "price": "$19.99（-50%）"},
    ]


def test_search_tool_success_and_empty(monkeypatch):
    async def fake_search(query, limit):
        assert query == "Hades"
        assert limit == 3
        return [
            {"appid": "1145360", "name": "Hades", "price": "¥ 80.00"},
            {"appid": "1145361", "name": "Hades II", "price": ""},
        ]

    monkeypatch.setattr(steam_tools, "search_games", fake_search)
    registry = ToolRegistry()
    steam_tools.register_steam_tools(registry)
    result = _run_tool(registry, "steam_search_games", {"query": " Hades ", "limit": 3})
    assert "1. Hades（AppID 1145360） ¥ 80.00" in result.text
    assert "2. Hades II（AppID 1145361）" in result.text
    assert "steam_game_detail" in result.text

    async def empty_search(_query, _limit):
        return []

    monkeypatch.setattr(steam_tools, "search_games", empty_search)
    result = _run_tool(registry, "steam_search_games", {"query": "nothing"})
    assert "未找到" in result.text


def test_search_tool_handles_invalid_input_and_failure(monkeypatch):
    registry = ToolRegistry()
    steam_tools.register_steam_tools(registry)

    result = _run_tool(registry, "steam_search_games", {"query": "   "})
    assert "请提供" in result.text
    result = _run_tool(registry, "steam_search_games", {"query": "x" * 101})
    assert "过长" in result.text

    async def broken_search(_query, _limit):
        raise OSError("network down")

    monkeypatch.setattr(steam_tools, "search_games", broken_search)
    result = _run_tool(registry, "steam_search_games", {"query": "Hades"})
    assert "暂时不可用" in result.text
    assert "network down" not in result.text


def test_game_detail_tool_formats_info_and_tags(monkeypatch):
    seen: list[str] = []
    game_info = {
        "game_name": "Counter-Strike 2",
        "genres": "Action, Free To Play",
        "publisher": "Valve",
        "release_date": "Sep 27, 2023",
        "supported_languages": "简体中文、英语",
        "initial": 0,
        "final": 0,
        "currency": None,
    }
    tags = {"tags": ["FPS", "Shooter", "Multiplayer"]}

    def fake_info(appid):
        seen.append(appid)
        return game_info

    monkeypatch.setattr(steam_tools, "get_game_info", fake_info)
    monkeypatch.setattr(steam_tools, "get_popular_tags", lambda _appid: tags)

    registry = ToolRegistry()
    steam_tools.register_steam_tools(registry)
    result = _run_tool(registry, "steam_game_detail", {"game": "730"})
    assert seen == ["730"]
    assert "游戏名：Counter-Strike 2" in result.text
    assert "热门标签：FPS, Shooter, Multiplayer" in result.text
    assert "Steam商店页链接：https://store.steampowered.com/app/730" in result.text


def test_game_detail_tool_handles_errors(monkeypatch):
    registry = ToolRegistry()
    steam_tools.register_steam_tools(registry)

    result = _run_tool(registry, "steam_game_detail", {"game": "invalid"})
    assert "无法识别" in result.text

    monkeypatch.setattr(
        steam_tools, "get_game_info", lambda _appid: {"error": "not found"}
    )
    monkeypatch.setattr(steam_tools, "get_popular_tags", lambda _appid: {})
    result = _run_tool(registry, "steam_game_detail", {"game": "730"})
    assert "详情失败" in result.text
    assert "not found" not in result.text


def test_region_price_tool_formats_and_sorts(monkeypatch):
    seen: dict = {}

    def fake_prices(appid, regions):
        seen["appid"] = appid
        seen["regions"] = regions
        return {
            "name": "Hades",
            "appid": appid,
            "rows": [
                {
                    "cc": "cn",
                    "currency": "CNY",
                    "is_free": False,
                    "final_formatted": "¥ 80.00",
                    "initial_formatted": "¥ 80.00",
                    "discount_percent": 0,
                    "final": 80.0,
                    "cny": 80.0,
                    "cny_ok": True,
                },
                {
                    "cc": "us",
                    "currency": "USD",
                    "is_free": False,
                    "final_formatted": "$9.99",
                    "initial_formatted": "$19.99",
                    "discount_percent": 50,
                    "final": 9.99,
                    "cny": 71.0,
                    "cny_ok": True,
                },
                {
                    "cc": "jp",
                    "currency": "JPY",
                    "is_free": False,
                    "final_formatted": "¥1,000",
                    "initial_formatted": "¥1,000",
                    "discount_percent": 0,
                    "final": 1000.0,
                    "cny": 50.0,
                    "cny_ok": True,
                },
            ],
            "locked": ["ru"],
            "unavailable": ["br"],
            "failed": ["tr"],
        }

    monkeypatch.setattr(
        steam_tools, "_default_price_regions", lambda: ["cn", "us", "jp"]
    )
    monkeypatch.setattr(steam_tools, "get_multi_region_prices", fake_prices)

    registry = ToolRegistry()
    steam_tools.register_steam_tools(registry)
    result = _run_tool(
        registry,
        "steam_region_price",
        {"game": "https://store.steampowered.com/app/1145360/"},
    )
    assert seen == {"appid": "1145360", "regions": ["cn", "us", "jp"]}
    lines = result.text.splitlines()
    assert lines[0] == "Hades（AppID 1145360）区域价格："
    assert lines[1] == "JP：¥1,000 ≈¥50.00"
    assert lines[2] == "US：$9.99 ≈¥71.00（-50%，原价 $19.99）"
    assert lines[3] == "CN：¥ 80.00"
    assert "锁区/下架：RU" in result.text
    assert "无价格（未上架/不可购买）：BR" in result.text
    assert "请求失败（网络异常）：TR" in result.text
    assert "最低：JP ¥50.00" in result.text


def test_region_price_tool_parses_regions_and_rejects_invalid(monkeypatch):
    seen: list = []

    def fake_prices(appid, regions):
        seen.append((appid, regions))
        return {
            "name": "Game",
            "appid": appid,
            "rows": [],
            "error": "该游戏在查询区域均不可购买",
        }

    monkeypatch.setattr(steam_tools, "get_multi_region_prices", fake_prices)
    registry = ToolRegistry()
    steam_tools.register_steam_tools(registry)

    result = _run_tool(
        registry, "steam_region_price", {"game": "730", "regions": "CN, us，cn"}
    )
    assert seen == [("730", ["cn", "us"])]
    assert "均不可购买" in result.text

    result = _run_tool(
        registry, "steam_region_price", {"game": "730", "regions": "china"}
    )
    assert "区域码格式不正确" in result.text
    assert len(seen) == 1


def test_region_price_tool_handles_invalid_game_and_exception(monkeypatch):
    registry = ToolRegistry()
    steam_tools.register_steam_tools(registry)

    result = _run_tool(registry, "steam_region_price", {"game": "bad"})
    assert "无法识别" in result.text

    def broken_prices(_appid, _regions):
        raise OSError("boom")

    monkeypatch.setattr(steam_tools, "get_multi_region_prices", broken_prices)
    result = _run_tool(
        registry, "steam_region_price", {"game": "730", "regions": "us"}
    )
    assert "暂时不可用" in result.text
    assert "boom" not in result.text
