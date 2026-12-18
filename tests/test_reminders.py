"""个人定时提醒测试（临时 SQLite，不访问网络）。"""

from __future__ import annotations

import asyncio
from datetime import datetime

import pytest

from plugins import env_utils, reminders
from plugins.protocol import ChatRef


def test_reminder_config_defaults(monkeypatch, tmp_path):
    values = {"REMINDER_DB_PATH": str(tmp_path / "reminders.db")}
    monkeypatch.setattr(reminders, "_read_dotenv", lambda key: values.get(key, ""))
    monkeypatch.setattr(env_utils, "_read_dotenv", lambda key: values.get(key, ""))
    config = reminders.get_reminder_config()
    assert config.enabled is False
    assert config.db_path == values["REMINDER_DB_PATH"]
    assert config.max_per_user == 20
    assert config.tick_seconds == 30

    values.update(
        {
            "REMINDER_ENABLED": "true",
            "REMINDER_MAX_PER_USER": "5",
            "REMINDER_TICK_SECONDS": "15",
        }
    )
    config = reminders.get_reminder_config()
    assert config.enabled is True
    assert config.max_per_user == 5
    assert config.tick_seconds == 15


def test_parse_due_time_relative_and_absolute():
    now = datetime(2026, 1, 1, 10, 0, 0).timestamp()
    assert reminders.parse_due_time("10m", now=now) == now + 600
    assert reminders.parse_due_time("2小时", now=now) == now + 7200
    assert reminders.parse_due_time("2026-01-02 09:30", now=now) == datetime(
        2026, 1, 2, 9, 30, 0
    ).timestamp()
    assert reminders.parse_due_time("09:00", now=now) == datetime(
        2026, 1, 2, 9, 0, 0
    ).timestamp()
    assert reminders.parse_due_time("11:30", now=now) == datetime(
        2026, 1, 1, 11, 30, 0
    ).timestamp()

    with pytest.raises(ValueError):
        reminders.parse_due_time("0m", now=now)
    with pytest.raises(ValueError):
        reminders.parse_due_time("2025-12-31 10:00", now=now)
    with pytest.raises(ValueError):
        reminders.parse_due_time("not-a-time", now=now)


def test_parse_remind_args():
    now = datetime(2026, 1, 1, 10, 0, 0).timestamp()
    due_at, content = reminders.parse_remind_args("5m 喝水", now=now)
    assert due_at == now + 300
    assert content == "喝水"
    with pytest.raises(ValueError):
        reminders.parse_remind_args("5m", now=now)
    with pytest.raises(ValueError):
        reminders.parse_remind_args("5m " + "x" * 600, now=now)


def test_add_list_cancel_and_due(tmp_path):
    db_path = str(tmp_path / "reminders.db")
    now = 1_800_000_000.0
    first = reminders.add_reminder(
        db_path,
        user_id=1001,
        nickname="alice",
        chat_type="group",
        peer_id=2002,
        content="later",
        due_at=now + 60,
        now=now,
    )
    second = reminders.add_reminder(
        db_path,
        user_id=1001,
        nickname="alice",
        chat_type="private",
        peer_id=1001,
        content="sooner",
        due_at=now + 10,
        now=now,
    )
    assert [row["id"] for row in reminders.list_reminders(db_path, 1001)] == [
        second,
        first,
    ]
    assert reminders.cancel_reminder(db_path, 1001, first) is True
    assert reminders.cancel_reminder(db_path, 9999, second) is False
    assert [row["id"] for row in reminders.list_reminders(db_path, 1001)] == [
        second
    ]

    assert [row["id"] for row in reminders.due_reminders(db_path, now + 20)] == [
        second
    ]
    reminders.record_delivery(db_path, second, success=False, attempts=0, now=now)
    row = reminders.due_reminders(db_path, now + 20)[0]
    assert row["attempts"] == 1
    assert row["status"] == "pending"
    reminders.record_delivery(db_path, second, success=True, attempts=1, now=now)
    assert reminders.due_reminders(db_path, now + 20) == []


def test_add_reminder_limit(tmp_path):
    db_path = str(tmp_path / "reminders.db")
    reminders.add_reminder(
        db_path,
        user_id=1,
        nickname="a",
        chat_type="group",
        peer_id=2,
        content="x",
        due_at=100,
        max_per_user=1,
    )
    with pytest.raises(ValueError):
        reminders.add_reminder(
            db_path,
            user_id=1,
            nickname="a",
            chat_type="group",
            peer_id=2,
            content="y",
            due_at=200,
            max_per_user=1,
        )


def test_deliver_due_reminders_sends_and_marks_sent(monkeypatch, tmp_path):
    db_path = str(tmp_path / "reminders.db")
    now = 1_800_000_000.0
    reminder_id = reminders.add_reminder(
        db_path,
        user_id=1001,
        nickname="alice",
        chat_type="group",
        peer_id=2002,
        content="喝水",
        due_at=now - 1,
        now=now - 10,
    )
    config = reminders.ReminderConfig(
        enabled=True, db_path=db_path, max_per_user=20, tick_seconds=30
    )
    monkeypatch.setattr(reminders, "get_reminder_config", lambda: config)
    sent: list[tuple[ChatRef, str]] = []

    async def fake_send(target, message):
        sent.append((target, message))
        return True

    monkeypatch.setattr(reminders, "send_to_chat", fake_send)
    assert asyncio.run(reminders.deliver_due_reminders(now=now)) == 1
    assert sent == [
        (ChatRef(scene="group", peer_id=2002), "⏰ 提醒：喝水")
    ]
    assert reminders.due_reminders(db_path, now + 10) == []
    assert reminders.list_reminders(db_path, 1001) == []


def test_format_reminder_list():
    assert reminders.format_reminder_list([]) == "你还没有待发送的提醒。"
    text = reminders.format_reminder_list(
        [{"id": 3, "due_at": 0, "content": "test"}]
    )
    assert "#3" in text and "test" in text
