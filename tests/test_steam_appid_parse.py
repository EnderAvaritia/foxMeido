"""
Steam AppID 解析测试（与 idAuto 的 token 规则对齐）。

只覆盖纯解析逻辑，不做网络请求。
"""

from __future__ import annotations

from plugins.steam_utils import extract_appids, extract_steam_id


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


# 从网页/表格复制的一列 appid 每行末尾带不可见控制符（\x02、\x01），
# str.split() 不把它们当空白，必须归一化后仍能逐个解析。
_PASTED_LIST_WITH_CONTROL_CHARS = (
    "5533700\x02\n"
    "4868150\x02\x01\n"
    "5013860\x02\n"
    "5556830\x02\n"
    "1805570\x02\n"
    "4514600\x02\n"
    "2548770\x02\n"
    "2683290"
)


def test_extract_appids_pasted_list_with_control_chars():
    assert extract_appids(_PASTED_LIST_WITH_CONTROL_CHARS) == [
        "5533700",
        "4868150",
        "5013860",
        "5556830",
        "1805570",
        "4514600",
        "2548770",
        "2683290",
    ]


def test_extract_appids_zero_width_chars_between_ids():
    assert extract_appids("123456\u200b654321\ufeff999999") == [
        "123456",
        "654321",
        "999999",
    ]


def test_extract_steam_id_strips_control_chars():
    assert extract_steam_id("\x02" + "5533700" + "\x02") == "5533700"
    assert extract_steam_id("https://store.steampowered.com/app/4762560\x02") == "4762560"

