"""AI 对话消息归档工具测试（临时 SQLite，不访问网络）。"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta
from types import SimpleNamespace

from plugins import env_utils
from plugins import message_archive as archive
from plugins.chat import llm
from plugins.chat.config import ChatConfig
from plugins.chat.tools import ToolContext, ToolRegistry
from plugins.message_archive import store
from plugins.message_archive.tools import register_archive_tools

_RIDDLE = "我出生在水中，在水中长大，但只要水一碰我，我就会死。我是什么？"


def _patch_archive_env(monkeypatch, db_path, *, enabled: bool = True) -> None:
    values = {
        "MESSAGE_ARCHIVE_ENABLED": "true" if enabled else "false",
        "MESSAGE_ARCHIVE_DB_PATH": str(db_path),
        "MESSAGE_ARCHIVE_MAX_RESULTS": "20",
    }
    monkeypatch.setattr(env_utils, "_read_dotenv", lambda key: values.get(key, ""))
    monkeypatch.setattr(archive, "_read_dotenv", lambda key: values.get(key, ""))
    monkeypatch.setattr(llm, "_load_paint_config", lambda: None)


def _seed(db_path) -> None:
    midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    today = midnight + timedelta(hours=12)
    yesterday = today - timedelta(days=1)
    seed_rows = [
        {
            "chat_id": "group:1",
            "chat_type": "group",
            "peer_id": 1,
            "message_id": 1458411755,
            "user_id": 840387366,
            "nickname": "Lamimi",
            "content": _RIDDLE,
            "timestamp": today.timestamp(),
        },
        {
            "chat_id": "group:1",
            "chat_type": "group",
            "peer_id": 1,
            "message_id": 1002,
            "user_id": 2,
            "nickname": "Alice",
            "content": "推荐 Hades 这款游戏",
            "timestamp": today.timestamp() + 60,
        },
        {
            "chat_id": "group:2",
            "chat_type": "group",
            "peer_id": 2,
            "message_id": 2001,
            "user_id": 4,
            "nickname": "Eve",
            "content": "Hades in another group",
            "timestamp": today.timestamp() + 120,
        },
        {
            "chat_id": "group:1",
            "chat_type": "group",
            "peer_id": 1,
            "message_id": 1003,
            "user_id": 3,
            "nickname": "Bob",
            "content": "昨天的消息：Hades 打折",
            "timestamp": yesterday.timestamp(),
        },
    ]
    for row in seed_rows:
        assert store.append_message(db_path, **row) is True


def _run(registry: ToolRegistry, name: str, arguments: dict, session: str = "group-1"):
    return asyncio.run(
        registry.execute(
            name,
            json.dumps(arguments, ensure_ascii=False),
            ToolContext(user_key="840387366", session=session),
        )
    )


def test_store_lookup_and_range_queries(tmp_path):
    db_path = str(tmp_path / "archive.db")
    _seed(db_path)

    row = store.get_message_by_id(db_path, "group:1", 1458411755)
    assert row is not None
    assert row["nickname"] == "Lamimi"
    assert row["user_id"] == 840387366
    assert row["content"] == _RIDDLE
    # 会话隔离：别的群查不到
    assert store.get_message_by_id(db_path, "group:2", 1458411755) is None
    assert store.get_message_by_id(db_path, "group:1", 999999) is None

    midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0)
    start = midnight.timestamp()
    end = (midnight + timedelta(days=1)).timestamp()

    rows, total = store.list_messages_between(db_path, "group:1", start, end)
    assert total == 2
    assert [r["nickname"] for r in rows] == ["Lamimi", "Alice"]

    rows, total = store.list_messages_between(
        db_path, "group:1", start, end, user="Lamimi"
    )
    assert total == 1
    assert rows[0]["message_id"] == 1458411755

    rows, total = store.list_messages_between(
        db_path, "group:1", start, end, user="840387366"
    )
    assert total == 1
    assert rows[0]["nickname"] == "Lamimi"

    # limit 只保留时段内最新的 N 条，仍按时间正序返回
    rows, total = store.list_messages_between(db_path, "group:1", start, end, limit=1)
    assert total == 2
    assert [r["nickname"] for r in rows] == ["Alice"]

    rows, total = store.list_messages_between(
        db_path, "group:1", start - 86400, start
    )
    assert total == 1
    assert rows[0]["nickname"] == "Bob"


def test_archive_tools_registered():
    registry = ToolRegistry()
    register_archive_tools(registry)
    specs = {spec["function"]["name"]: spec["function"] for spec in registry.specs()}
    assert list(specs) == [
        "chat_read_messages",
        "chat_search_messages",
        "chat_get_message",
    ]
    assert specs["chat_search_messages"]["parameters"]["required"] == ["query"]
    assert specs["chat_get_message"]["parameters"]["required"] == ["message_id"]


def test_read_messages_tool_today_user_and_date(monkeypatch, tmp_path):
    db_path = tmp_path / "archive.db"
    _patch_archive_env(monkeypatch, db_path)
    _seed(db_path)
    registry = ToolRegistry()
    register_archive_tools(registry)

    result = _run(registry, "chat_read_messages", {})
    assert "Lamimi #1458411755" in result.text
    assert "Alice #1002" in result.text
    assert "Hades in another group" not in result.text
    assert "昨天的消息" not in result.text
    # 按时间正序
    assert result.text.index("Lamimi") < result.text.index("Alice")

    filtered = _run(registry, "chat_read_messages", {"date": "today", "user": "Lamimi"})
    assert _RIDDLE[:10] in filtered.text
    assert "Alice" not in filtered.text

    by_qq = _run(registry, "chat_read_messages", {"user": "840387366"})
    assert "Lamimi" in by_qq.text

    yesterday = _run(registry, "chat_read_messages", {"date": "yesterday"})
    assert "Bob" in yesterday.text
    assert "Lamimi" not in yesterday.text

    explicit = _run(
        registry,
        "chat_read_messages",
        {"date": datetime.now().strftime("%Y-%m-%d")},
    )
    assert "Lamimi" in explicit.text

    invalid = _run(registry, "chat_read_messages", {"date": "2026/01/01"})
    assert "格式不正确" in invalid.text

    no_session = _run(registry, "chat_read_messages", {}, session="")
    assert "无法确定当前会话" in no_session.text


def test_get_message_tool_reports_sender_and_content(monkeypatch, tmp_path):
    db_path = tmp_path / "archive.db"
    _patch_archive_env(monkeypatch, db_path)
    _seed(db_path)
    registry = ToolRegistry()
    register_archive_tools(registry)

    result = _run(registry, "chat_get_message", {"message_id": "1458411755"})
    assert "发送者：Lamimi（QQ 840387366）" in result.text
    assert _RIDDLE in result.text
    assert "消息 ID：1458411755" in result.text

    numeric = _run(registry, "chat_get_message", {"message_id": 1458411755})
    assert "Lamimi" in numeric.text

    # 其它群的消息 ID 在当前会话不可见
    other_chat = _run(registry, "chat_get_message", {"message_id": "2001"})
    assert "未找到消息 ID 2001" in other_chat.text

    missing = _run(registry, "chat_get_message", {"message_id": "424242"})
    assert "未找到消息 ID 424242" in missing.text

    invalid = _run(registry, "chat_get_message", {"message_id": "abc"})
    assert "必须是数字" in invalid.text


def test_search_messages_tool_scoped_to_current_chat(monkeypatch, tmp_path):
    db_path = tmp_path / "archive.db"
    _patch_archive_env(monkeypatch, db_path)
    _seed(db_path)
    registry = ToolRegistry()
    register_archive_tools(registry)

    result = _run(registry, "chat_search_messages", {"query": "Hades"})
    assert "Alice" in result.text
    assert "Eve" not in result.text

    result = _run(registry, "chat_search_messages", {"query": "不存在的关键词"})
    assert "未找到" in result.text


def test_archive_tools_disabled_when_archive_off(monkeypatch, tmp_path):
    db_path = tmp_path / "archive.db"
    _patch_archive_env(monkeypatch, db_path, enabled=False)
    _seed(db_path)
    registry = ToolRegistry()
    register_archive_tools(registry)

    result = _run(registry, "chat_get_message", {"message_id": "1458411755"})
    assert "未启用" in result.text

    config = SimpleNamespace(
        steam_tools_enabled=False,
        archive_tools_enabled=True,
        tool_timeout_seconds=30.0,
    )
    names = [
        spec["function"]["name"]
        for spec in llm.build_tool_registry("u", config=config).specs()
    ]
    assert names == []


def test_build_tool_registry_registers_archive_tools(monkeypatch, tmp_path):
    db_path = tmp_path / "archive.db"
    _patch_archive_env(monkeypatch, db_path)
    _seed(db_path)

    config = SimpleNamespace(
        steam_tools_enabled=False,
        archive_tools_enabled=True,
        tool_timeout_seconds=30.0,
    )
    names = [
        spec["function"]["name"]
        for spec in llm.build_tool_registry("u", config=config).specs()
    ]
    assert names == [
        "chat_read_messages",
        "chat_search_messages",
        "chat_get_message",
    ]

    disabled = SimpleNamespace(
        steam_tools_enabled=False,
        archive_tools_enabled=False,
        tool_timeout_seconds=30.0,
    )
    assert llm.build_tool_registry("u", config=disabled).has_tools() is False


def test_execute_tool_passes_session_to_archive_tools(monkeypatch, tmp_path):
    db_path = tmp_path / "archive.db"
    _patch_archive_env(monkeypatch, db_path)
    _seed(db_path)
    config = SimpleNamespace(
        steam_tools_enabled=False,
        archive_tools_enabled=True,
        tool_timeout_seconds=30.0,
    )
    text, image = asyncio.run(
        llm._execute_tool(
            "chat_get_message",
            json.dumps({"message_id": "1458411755"}),
            "840387366",
            session="group-1",
            config=config,
        )
    )
    assert image is None
    assert "Lamimi" in text


def test_generate_reply_tool_loop_uses_current_session(monkeypatch, tmp_path):
    db_path = tmp_path / "archive.db"
    _patch_archive_env(monkeypatch, db_path)
    _seed(db_path)

    config = ChatConfig(
        enabled=True,
        wake_at_enabled=True,
        wake_name_enabled=False,
        api_base="https://example.com/v1",
        api_key="sk-test",
        model="test-model",
        system_prompt="",
        max_history=4,
        timeout=10.0,
        max_output=500,
        max_tokens=256,
        allow_groups=frozenset(),
        db_path=str(tmp_path / "chat.db"),
    )
    calls: list[list[dict]] = []

    async def fake_call_llm(_profile, messages, tools=None):
        calls.append(list(messages))
        if len(calls) == 1:
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": "chat_get_message",
                            "arguments": json.dumps({"message_id": "1458411755"}),
                        },
                    }
                ],
            }
        return {"role": "assistant", "content": "是 Lamimi 发的"}

    monkeypatch.setattr(llm, "call_llm", fake_call_llm)
    result = asyncio.run(
        llm.generate_reply(
            config,
            "group-1",
            "Lamimi",
            "查一下 messageid 1458411755 是谁发的",
            user_key="840387366",
        )
    )
    assert result.text == "是 Lamimi 发的"
    tool_message = calls[1][-1]
    assert tool_message["role"] == "tool"
    assert "Lamimi" in tool_message["content"]
    assert "840387366" in tool_message["content"]
