"""愿望单降价监控测试（临时 SQLite，不访问网络）。"""

from __future__ import annotations

import asyncio

from plugins import env_utils, wish_watch


def _patch_env(monkeypatch, values: dict[str, str]) -> None:
    monkeypatch.setattr(env_utils, "_read_dotenv", lambda key: values.get(key, ""))
    monkeypatch.setattr(wish_watch, "_read_dotenv", lambda key: values.get(key, ""))


def test_wish_watch_config_defaults(monkeypatch, tmp_path):
    db_path = str(tmp_path / "wish_watch.db")
    _patch_env(monkeypatch, {})
    config = wish_watch.get_wishlist_watch_config()
    assert config.enabled is False
    assert config.interval_minutes == 120
    assert config.min_discount == 0
    assert config.notify_groups == ()
    assert config.notify_users == ()
    assert config.db_path.endswith("wish_watch.db")

    _patch_env(
        monkeypatch,
        {
            "WISHLIST_WATCH_ENABLED": "true",
            "WISHLIST_WATCH_DB_PATH": db_path,
            "WISHLIST_WATCH_INTERVAL_MINUTES": "30",
            "WISHLIST_WATCH_MIN_DISCOUNT": "20",
            "WISHLIST_WATCH_NOTIFY_GROUP": "10001, 10002，bad",
            "WISHLIST_WATCH_NOTIFY_USER": "20001",
        },
    )
    config = wish_watch.get_wishlist_watch_config()
    assert config.enabled is True
    assert config.db_path == db_path
    assert config.interval_minutes == 30
    assert config.min_discount == 20
    assert config.notify_groups == ("10001", "10002")
    assert config.notify_users == ("20001",)


def _sale(discount: int = 50, final: int = 4900, initial: int = 9800):
    return {
        "discount_percent": discount,
        "final": final,
        "initial": initial,
        "currency": "CNY",
        "final_formatted": f"¥{final / 100:.2f}",
        "initial_formatted": f"¥{initial / 100:.2f}",
    }


def test_record_price_snapshot_notifies_once_and_resets_after_sale(tmp_path):
    db_path = str(tmp_path / "wish_watch.db")
    first = wish_watch.record_price_snapshot(
        db_path, "730", "CS2", _sale(), now=1000
    )
    assert first is not None
    assert first["discount_percent"] == 50
    assert first["game_name"] == "CS2"

    # 发送失败未 mark_notified 时，下一轮仍会返回通知
    retry = wish_watch.record_price_snapshot(
        db_path, "730", "CS2", _sale(), now=1060
    )
    assert retry is not None

    wish_watch.mark_notified(db_path, "730", 50, 4900, now=1060)
    assert (
        wish_watch.record_price_snapshot(
            db_path, "730", "CS2", _sale(), now=1120
        )
        is None
    )

    # 折扣结束重置通知标记
    assert (
        wish_watch.record_price_snapshot(
            db_path, "730", "CS2", _sale(0, 9800, 9800), now=1180
        )
        is None
    )
    again = wish_watch.record_price_snapshot(
        db_path, "730", "CS2", _sale(), now=1240
    )
    assert again is not None


def test_record_price_snapshot_bigger_discount_and_threshold(tmp_path):
    db_path = str(tmp_path / "wish_watch.db")
    assert (
        wish_watch.record_price_snapshot(
            db_path, "10", "Game", _sale(10, 9000, 10000),
            now=1000, min_discount=20,
        )
        is None
    )
    first = wish_watch.record_price_snapshot(
        db_path, "10", "Game", _sale(20, 8000, 10000), now=1060, min_discount=20
    )
    assert first is not None
    wish_watch.mark_notified(db_path, "10", 20, 8000, now=1060)

    # 同折扣但现价更低也应通知
    lower = wish_watch.record_price_snapshot(
        db_path, "10", "Game", _sale(20, 7900, 10000), now=1120, min_discount=20
    )
    assert lower is not None
    wish_watch.mark_notified(db_path, "10", 20, 7900, now=1120)

    bigger = wish_watch.record_price_snapshot(
        db_path, "10", "Game", _sale(30, 7000, 10000), now=1180, min_discount=20
    )
    assert bigger is not None
    assert bigger["discount_percent"] == 30


def test_format_discount_notice():
    text = wish_watch.format_discount_notice(
        {
            "app_id": "730",
            "game_name": "CS2",
            "discount_percent": 50,
            "initial": 9800,
            "final": 4900,
            "currency": "CNY",
            "final_formatted": "¥49.00",
            "initial_formatted": "¥98.00",
        }
    )
    assert "CS2" in text
    assert "-50%" in text
    assert "¥98.00" in text and "¥49.00" in text
    assert "https://store.steampowered.com/app/730" in text


def test_run_wishlist_check_delivers_and_marks(monkeypatch, tmp_path):
    db_path = str(tmp_path / "wish_watch.db")
    config = wish_watch.WishWatchConfig(
        enabled=True,
        db_path=db_path,
        interval_minutes=60,
        min_discount=0,
        notify_groups=("10001",),
        notify_users=("20001",),
    )
    monkeypatch.setattr(wish_watch, "get_wishlist_watch_config", lambda: config)
    monkeypatch.setattr(
        wish_watch, "_load_wishlist_games", lambda: {"730": "CS2"}
    )
    monkeypatch.setattr(
        wish_watch, "fetch_price_overview", lambda app_id: _sale()
    )
    sent: list[tuple[str, int, str]] = []

    async def fake_send_group(group_id: int, message: str):
        sent.append(("group", group_id, message))
        return True

    async def fake_send_private(user_id: int, message: str):
        sent.append(("private", user_id, message))
        return True

    monkeypatch.setattr(wish_watch, "send_group", fake_send_group)
    monkeypatch.setattr(wish_watch, "send_private", fake_send_private)

    first = asyncio.run(wish_watch.run_wishlist_check(now=1000))
    assert len(first) == 1
    assert [item[0] for item in sent] == ["group", "private"]
    assert sent[0][1] == 10001
    assert sent[1][1] == 20001

    second = asyncio.run(wish_watch.run_wishlist_check(now=1060))
    assert second == []
    assert len(sent) == 2


def test_run_wishlist_check_retries_when_delivery_fails(monkeypatch, tmp_path):
    db_path = str(tmp_path / "wish_watch.db")
    config = wish_watch.WishWatchConfig(
        enabled=True,
        db_path=db_path,
        interval_minutes=60,
        min_discount=0,
        notify_groups=("10001",),
        notify_users=(),
    )
    monkeypatch.setattr(wish_watch, "get_wishlist_watch_config", lambda: config)
    monkeypatch.setattr(wish_watch, "_load_wishlist_games", lambda: {"730": "CS2"})
    monkeypatch.setattr(
        wish_watch, "fetch_price_overview", lambda app_id: _sale()
    )
    delivered = {"value": False}

    async def fake_send_group(group_id: int, message: str):
        return delivered["value"]

    monkeypatch.setattr(wish_watch, "send_group", fake_send_group)
    assert asyncio.run(wish_watch.run_wishlist_check(now=1000)) == []

    delivered["value"] = True
    assert len(asyncio.run(wish_watch.run_wishlist_check(now=1060))) == 1
