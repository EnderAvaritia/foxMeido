"""
Cookie JSON → Cookie 请求头纯函数测试。

只覆盖 plugins.playwright_utils 中与网络无关的纯逻辑，
不 import nonebot，不做任何网络请求。
"""

from __future__ import annotations

import json
import time

from plugins.playwright_utils import build_cookie_header, cookie_file_to_header


def test_build_cookie_header_filters_non_steam_domains():
    cookies = [
        {"name": "steamLoginSecure", "value": "abc", "domain": ".steampowered.com"},
        {"name": "sessionid", "value": "123", "domain": "steamcommunity.com"},
        {"name": "other", "value": "x", "domain": ".example.com"},
    ]
    assert build_cookie_header(cookies) == "steamLoginSecure=abc; sessionid=123"


def test_build_cookie_header_dedupes_by_name_later_wins():
    cookies = [
        {"name": "sessionid", "value": "old", "domain": ".steampowered.com"},
        {"name": "sessionid", "value": "new", "domain": ".steampowered.com"},
    ]
    assert build_cookie_header(cookies) == "sessionid=new"


def test_build_cookie_header_skips_expired_keeps_session():
    expired = int(time.time() - 100)
    future = int(time.time() + 3600)
    cookies = [
        {"name": "expired", "value": "x", "domain": ".steampowered.com", "expires": expired},
        {"name": "session", "value": "y", "domain": ".steampowered.com", "expires": -1},
        {"name": "zero", "value": "z", "domain": ".steampowered.com", "expires": 0},
        {"name": "future", "value": "f", "domain": ".steampowered.com", "expires": future},
    ]
    header = build_cookie_header(cookies)
    assert "expired=" not in header
    assert "session=y" in header
    assert "zero=z" in header
    assert "future=f" in header


def test_build_cookie_header_skips_empty_name_and_value():
    cookies = [
        {"name": "", "value": "x", "domain": ".steampowered.com"},
        {"name": "empty", "value": "", "domain": ".steampowered.com"},
        {"name": "ok", "value": "v", "domain": ".steampowered.com"},
        {"value": "n", "domain": ".steampowered.com"},
    ]
    assert build_cookie_header(cookies) == "ok=v"


def test_build_cookie_header_empty_keywords_keeps_all():
    cookies = [
        {"name": "a", "value": "1", "domain": ".example.com"},
        {"name": "b", "value": "2", "domain": ".steampowered.com"},
    ]
    assert build_cookie_header(cookies, domain_keywords=()) == "a=1; b=2"


def test_cookie_file_to_header_from_absolute_tmp_file(tmp_path):
    cookies = [
        {"name": "steamLoginSecure", "value": "tok", "domain": ".steampowered.com"},
        {"name": "ignore", "value": "x", "domain": ".example.com"},
    ]
    fpath = tmp_path / "cookies.json"
    fpath.write_text(json.dumps(cookies), encoding="utf-8")
    assert cookie_file_to_header(str(fpath)) == "steamLoginSecure=tok"


def test_cookie_file_to_header_missing_file_returns_empty(tmp_path):
    missing = tmp_path / "missing.json"
    assert cookie_file_to_header(str(missing)) == ""


def test_cookie_file_to_header_invalid_json_returns_empty(tmp_path):
    fpath = tmp_path / "bad.json"
    fpath.write_text("{not valid json", encoding="utf-8")
    assert cookie_file_to_header(str(fpath)) == ""


def test_cookie_file_to_header_non_list_returns_empty(tmp_path):
    fpath = tmp_path / "obj.json"
    fpath.write_text(json.dumps({"name": "x"}), encoding="utf-8")
    assert cookie_file_to_header(str(fpath)) == ""
