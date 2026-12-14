"""
Steam AppID 解析测试（与 idAuto 的 token 规则对齐）。

只覆盖纯解析逻辑，不做网络请求。
"""

from __future__ import annotations

from plugins.steam_utils import extract_appids


def test_extract_appids_store_url_with_query():
    text = "https://store.steampowered.com/app/4762560?snr=5000_5100__"
    assert extract_appids(text) == ["4762560"]


def test_extract_appids_plain_digit_token():
    assert extract_appids("4762560") == ["4762560"]


def test_extract_appids_url_with_slug():
    text = "https://store.steampowered.com/app/12345/Some_Game/"
    assert extract_appids(text) == ["12345"]


def test_extract_appids_multiple_and_dedup_preserves_order():
    text = (
        "https://store.steampowered.com/app/4762560 "
        "4762560 "
        "https://store.steampowered.com/app/12345/Some_Game"
    )
    assert extract_appids(text) == ["4762560", "12345"]


def test_extract_appids_ignores_keywords():
    assert extract_appids("发行商名") == []
    assert extract_appids("游戏 2077") == []


def test_extract_appids_ignores_non_prefix_urls():
    assert extract_appids("https://example.com/app/4762560") == []
