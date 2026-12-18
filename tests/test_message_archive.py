"""消息归档 + FTS5 搜索测试（使用临时 SQLite，不访问网络）。"""

from __future__ import annotations

import asyncio
import sqlite3
import time
from types import SimpleNamespace

from plugins import env_utils
from plugins import message_archive as archive
from plugins.message_archive import store


def _patch_env(monkeypatch, values: dict[str, str]) -> None:
    monkeypatch.setattr(env_utils, "_read_dotenv", lambda key: values.get(key, ""))
    monkeypatch.setattr(archive, "_read_dotenv", lambda key: values.get(key, ""))


def test_archive_config_defaults(monkeypatch, tmp_path):
    db_path = str(tmp_path / "archive.db")
    _patch_env(monkeypatch, {})
    config = archive.get_archive_config()
    assert config.enabled is False
    assert config.max_results == 5
    assert config.db_path.endswith("message_archive.db")

    _patch_env(
        monkeypatch,
        {
            "MESSAGE_ARCHIVE_ENABLED": "true",
            "MESSAGE_ARCHIVE_DB_PATH": db_path,
            "MESSAGE_ARCHIVE_MAX_RESULTS": "12",
        },
    )
    config = archive.get_archive_config()
    assert config.enabled is True
    assert config.db_path == db_path
    assert config.max_results == 12


def test_append_search_dedupe_and_isolation(tmp_path):
    db_path = str(tmp_path / "archive.db")
    now = time.time()
    assert store.append_message(
        db_path,
        chat_id="group:1",
        chat_type="group",
        peer_id=1,
        message_id=101,
        user_id=2,
        nickname="Alice",
        content="推荐 Hades 这款游戏",
        timestamp=now,
    ) is True
    # 相同平台消息 ID 重复投递应被忽略
    assert store.append_message(
        db_path,
        chat_id="group:1",
        chat_type="group",
        peer_id=1,
        message_id=101,
        user_id=2,
        nickname="Alice",
        content="重复消息",
        timestamp=now,
    ) is False
    assert store.append_message(
        db_path,
        chat_id="group:1",
        chat_type="group",
        peer_id=1,
        message_id=102,
        user_id=3,
        nickname="Bob",
        content="原神 新版本 100% 好玩",
        timestamp=now + 1,
    ) is True
    assert store.append_message(
        db_path,
        chat_id="group:2",
        chat_type="group",
        peer_id=2,
        message_id=201,
        user_id=4,
        nickname="Eve",
        content="Hades in another group",
        timestamp=now + 2,
    ) is True

    results = store.search_messages(db_path, "group:1", "Hades")
    assert len(results) == 1
    assert results[0]["nickname"] == "Alice"
    assert results[0]["content"] == "推荐 Hades 这款游戏"
    assert results[0]["chat_id"] == "group:1"

    # 中文两字查询在 trigram 下可能无 FTS 命中，应回退 LIKE
    results = store.search_messages(db_path, "group:1", "原神")
    assert len(results) == 1
    assert results[0]["nickname"] == "Bob"

    # LIKE 特殊字符不应破坏查询
    results = store.search_messages(db_path, "group:1", "100%")
    assert len(results) == 1
    assert "100%" in results[0]["content"]

    recent = store.list_recent_messages(db_path, "group:1", 5)
    assert [row["nickname"] for row in recent] == ["Bob", "Alice"]

    conn = sqlite3.connect(db_path)
    try:
        fts_count = conn.execute("SELECT count(*) FROM messages_fts").fetchone()[0]
    finally:
        conn.close()
    assert fts_count == 3


def test_search_falls_back_to_like_when_fts_fails(monkeypatch, tmp_path):
    db_path = str(tmp_path / "archive.db")
    store.append_message(
        db_path,
        chat_id="group:1",
        chat_type="group",
        peer_id=1,
        message_id=1,
        user_id=2,
        nickname="Alice",
        content="fallback searchable text",
    )

    def broken_fts(*_args, **_kwargs):
        raise sqlite3.OperationalError("fts unavailable")

    monkeypatch.setattr(store, "_search_fts", broken_fts)
    results = store.search_messages(db_path, "group:1", "searchable")
    assert len(results) == 1
    assert results[0]["snippet"] == "fallback searchable text"


def test_format_archive_rows_and_chat_id():
    text = archive.format_archive_rows(
        [
            {
                "created_at": 0,
                "nickname": "Alice",
                "snippet": "line1\n  line2",
            },
            {"nickname": "", "user_id": 123, "content": "x" * 210},
        ]
    )
    lines = text.splitlines()
    assert lines[0].endswith("Alice: line1 line2")
    assert lines[1].endswith("123: " + "x" * 200 + "…")

    received = SimpleNamespace(
        chat=SimpleNamespace(scene="group", peer_id=12345)
    )
    assert archive._chat_id(received) == "group:12345"


def test_archive_recorder_writes_message(monkeypatch, tmp_path):
    config = archive.ArchiveConfig(
        enabled=True, db_path=str(tmp_path / "archive.db"), max_results=5
    )
    monkeypatch.setattr(archive, "get_archive_config", lambda: config)
    captured: dict = {}

    def fake_append(_db_path, **kwargs):
        captured.update(kwargs)
        return True

    monkeypatch.setattr(archive, "append_message", fake_append)
    event = SimpleNamespace(
        user_id=10001,
        group_id=20002,
        message_id=333,
        self_id="10000",
        sender=SimpleNamespace(nickname="alice", card=""),
        get_plaintext=lambda: "归档内容",
        is_tome=lambda: False,
        original_message=[],
        get_type=lambda: "message",
    )
    asyncio.run(archive.handle_record(event))
    assert captured["chat_id"] == "group:20002"
    assert captured["content"] == "归档内容"
    assert captured["message_id"] == 333
    assert captured["nickname"] == "alice"
