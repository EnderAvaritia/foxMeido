from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from plugins import env_utils
from plugins.chat import config as chat_config
from plugins.chat import gate, llm, store


def _patch_env(monkeypatch, values: dict[str, str]) -> None:
    def fake_read(key: str) -> str:
        return values.get(key, "")

    monkeypatch.setattr(env_utils, "_read_dotenv", fake_read)
    monkeypatch.setattr(chat_config, "_read_dotenv", fake_read)


def _event(
    *,
    text: str = "你好",
    group_id: int | None = 20002,
    to_me: bool = True,
    user_id: int = 10001,
    self_id: str = "10000",
    at_bot: bool = True,
    nickname_prefix: str | None = None,
):
    if nickname_prefix is not None:
        original = [
            SimpleNamespace(
                type="text", data={"text": f"{nickname_prefix} {text}"}
            )
        ]
    elif at_bot:
        original = [
            SimpleNamespace(type="at", data={"qq": self_id}),
            SimpleNamespace(type="text", data={"text": f" {text}"}),
        ]
    else:
        original = [SimpleNamespace(type="text", data={"text": text})]
    return SimpleNamespace(
        user_id=user_id,
        group_id=group_id,
        message_id=333,
        self_id=self_id,
        sender=SimpleNamespace(nickname="alice", card=""),
        get_plaintext=lambda: text,
        is_tome=lambda: to_me,
        original_message=original,
    )


def _enabled_config(tmp_path, **overrides):
    values = {
        "CHAT_ENABLED": "true",
        "CHAT_API_KEY": "sk-test",
        "CHAT_DB_PATH": str(tmp_path / "chat.db"),
        "CHAT_WAKE_AT_ENABLED": "true",
    }
    values.update(overrides)
    return chat_config.ChatConfig(
        enabled=values.get("CHAT_ENABLED", "false").lower() in ("true", "1", "yes"),
        wake_at_enabled=values.get("CHAT_WAKE_AT_ENABLED", "false").lower()
        in ("true", "1", "yes"),
        wake_name_enabled=values.get("CHAT_WAKE_NAME_ENABLED", "false").lower()
        in ("true", "1", "yes"),
        wake_reply_enabled=values.get("CHAT_WAKE_REPLY_ENABLED", "false").lower()
        in ("true", "1", "yes"),
        api_base=values.get("CHAT_API_BASE", chat_config.DEFAULT_API_BASE),
        api_key=values.get("CHAT_API_KEY", ""),
        model=values.get("CHAT_MODEL", chat_config.DEFAULT_MODEL),
        system_prompt=values.get("CHAT_SYSTEM_PROMPT", chat_config.DEFAULT_SYSTEM_PROMPT),
        max_history=int(values.get("CHAT_MAX_HISTORY", 12)),
        timeout=float(values.get("CHAT_TIMEOUT", 60)),
        max_output=int(values.get("CHAT_MAX_OUTPUT", 2000)),
        max_tokens=int(values.get("CHAT_MAX_TOKENS", 1024)),
        allow_groups=chat_config.parse_group_ids(values.get("CHAT_ALLOW_GROUPS", "")),
        db_path=values["CHAT_DB_PATH"],
        max_input=int(values.get("CHAT_MAX_INPUT", 2000)),
        user_cooldown_seconds=float(values.get("CHAT_USER_COOLDOWN_SECONDS", 5)),
        max_concurrent=int(values.get("CHAT_MAX_CONCURRENT", 8)),
        max_tool_rounds=int(values.get("CHAT_MAX_TOOL_ROUNDS", 2)),
        max_tool_calls=int(values.get("CHAT_MAX_TOOL_CALLS", 4)),
        tool_timeout_seconds=float(values.get("CHAT_TOOL_TIMEOUT_SECONDS", 30)),
        steam_tools_enabled=values.get("CHAT_STEAM_TOOLS_ENABLED", "true").lower()
        in ("true", "1", "yes"),
        archive_tools_enabled=values.get("CHAT_ARCHIVE_TOOLS_ENABLED", "true").lower()
        in ("true", "1", "yes"),
        markdown_enabled=values.get("CHAT_MARKDOWN_ENABLED", "false").lower()
        in ("true", "1", "yes"),
        markdown_image_enabled=values.get(
            "CHAT_MARKDOWN_IMAGE_ENABLED", "false"
        ).lower()
        in ("true", "1", "yes"),
        max_retries=int(values.get("CHAT_MAX_RETRIES", 2)),
    )


def test_config_defaults_disabled(monkeypatch, tmp_path):
    _patch_env(monkeypatch, {"CHAT_DB_PATH": str(tmp_path / "chat.db")})
    config = chat_config.get_chat_config()
    assert config.enabled is False
    assert config.wake_at_enabled is False
    assert config.wake_name_enabled is False
    assert config.wake_reply_enabled is False
    assert config.ready is False
    assert config.api_base == chat_config.DEFAULT_API_BASE
    assert config.model == chat_config.DEFAULT_MODEL
    assert config.max_history == 12
    assert config.max_output == 2000


def test_config_parses_values(monkeypatch, tmp_path):
    db_path = str(tmp_path / "chat.db")
    _patch_env(
        monkeypatch,
        {
            "CHAT_ENABLED": "true",
            "CHAT_WAKE_AT_ENABLED": "true",
            "CHAT_WAKE_NAME_ENABLED": "true",
            "CHAT_WAKE_REPLY_ENABLED": "true",
            "CHAT_API_BASE": "https://example.com/v1",
            "CHAT_API_KEY": "sk-test",
            "CHAT_MODEL": "test-model",
            "CHAT_SYSTEM_PROMPT": "custom prompt",
            "CHAT_MAX_HISTORY": "6",
            "CHAT_TIMEOUT": "15",
            "CHAT_MAX_RETRIES": "3",
            "CHAT_MAX_OUTPUT": "500",
            "CHAT_MAX_TOKENS": "256",
            "CHAT_ALLOW_GROUPS": "123, 456，789",
            "CHAT_DB_PATH": db_path,
        },
    )
    config = chat_config.get_chat_config()
    assert config.enabled is True
    assert config.wake_at_enabled is True
    assert config.wake_name_enabled is True
    assert config.wake_reply_enabled is True
    assert config.ready is True
    assert config.api_base == "https://example.com/v1"
    assert config.model == "test-model"
    assert config.system_prompt == "custom prompt"
    assert config.max_history == 6
    assert config.timeout == 15.0
    assert config.max_retries == 3
    assert config.max_output == 500
    assert config.max_tokens == 256
    assert config.allow_groups == frozenset({123, 456, 789})
    assert config.db_path == db_path


def test_config_loads_system_prompt_file(monkeypatch, tmp_path):
    persona = tmp_path / "personas" / "fox.md"
    persona.parent.mkdir()
    persona.write_text("你是小狐。\n\n请简短回答。\n", encoding="utf-8-sig")
    _patch_env(
        monkeypatch,
        {
            "CHAT_SYSTEM_PROMPT_FILE": "personas/fox.md",
            "CHAT_SYSTEM_PROMPT": "内联提示词",
            "CHAT_DB_PATH": str(tmp_path / "chat.db"),
        },
    )
    monkeypatch.setattr(chat_config, "_PROJECT_ROOT", str(tmp_path))

    config = chat_config.get_chat_config()
    assert config.system_prompt == "你是小狐。\n\n请简短回答。"


def test_config_system_prompt_file_fallbacks(monkeypatch, tmp_path):
    empty = tmp_path / "empty.md"
    empty.write_text(" \n", encoding="utf-8")
    _patch_env(
        monkeypatch,
        {
            "CHAT_SYSTEM_PROMPT_FILE": str(tmp_path / "missing.md"),
            "CHAT_SYSTEM_PROMPT": "内联提示词",
            "CHAT_DB_PATH": str(tmp_path / "chat.db"),
        },
    )
    assert chat_config.get_chat_config().system_prompt == "内联提示词"

    _patch_env(
        monkeypatch,
        {
            "CHAT_SYSTEM_PROMPT_FILE": str(empty),
            "CHAT_DB_PATH": str(tmp_path / "chat.db"),
        },
    )
    assert (
        chat_config.get_chat_config().system_prompt
        == chat_config.DEFAULT_SYSTEM_PROMPT
    )


def test_config_invalid_numbers_fall_back(monkeypatch, tmp_path):
    _patch_env(
        monkeypatch,
        {
            "CHAT_ENABLED": "true",
            "CHAT_API_KEY": "sk-test",
            "CHAT_MAX_HISTORY": "abc",
            "CHAT_TIMEOUT": "oops",
            "CHAT_DB_PATH": str(tmp_path / "chat.db"),
        },
    )
    config = chat_config.get_chat_config()
    assert config.max_history == 12
    assert config.timeout == 60.0


def test_eligible_requires_enabled_group_at_and_text(tmp_path):
    config = _enabled_config(tmp_path)
    assert gate.eligible_for_chat(_event(), config) is True

    disabled = _enabled_config(tmp_path, CHAT_ENABLED="false")
    assert gate.eligible_for_chat(_event(), disabled) is False

    # 配置不完整时仍允许匹配，由 handler 记录一次警告并静默跳过
    missing_key = _enabled_config(tmp_path, CHAT_API_KEY="")
    assert gate.eligible_for_chat(_event(), missing_key) is True
    assert missing_key.ready is False

    assert gate.eligible_for_chat(_event(to_me=False, at_bot=False), config) is False
    # 原始消息段明确 @机器人 时，不再依赖适配器的 to_me 标记
    assert gate.eligible_for_chat(_event(to_me=False, at_bot=True), config) is True
    assert gate.eligible_for_chat(_event(group_id=None), config) is False
    assert gate.eligible_for_chat(_event(text="   "), config) is False


def test_eligible_respects_allow_groups(tmp_path):
    config = _enabled_config(tmp_path, CHAT_ALLOW_GROUPS="123")
    assert gate.eligible_for_chat(_event(group_id=123), config) is True
    assert gate.eligible_for_chat(_event(group_id=456), config) is False


def test_wake_switches_default_disabled(tmp_path):
    no_wake = _enabled_config(tmp_path, CHAT_WAKE_AT_ENABLED="false")
    assert gate.eligible_for_chat(_event(at_bot=True), no_wake) is False


def test_at_wake_requires_switch(tmp_path):
    event = _event(at_bot=True)
    name_only = _enabled_config(
        tmp_path,
        CHAT_WAKE_AT_ENABLED="false",
        CHAT_WAKE_NAME_ENABLED="true",
    )
    assert gate.eligible_for_chat(event, name_only) is False

    at_enabled = _enabled_config(tmp_path)
    assert gate.eligible_for_chat(event, at_enabled) is True


def test_name_wake_requires_switch_and_nickname(monkeypatch, tmp_path):
    monkeypatch.setattr(gate, "_configured_nicknames", lambda: {"小狐"})
    event = _event(text="这个游戏多少钱", nickname_prefix="小狐")

    at_only = _enabled_config(tmp_path)
    assert gate.eligible_for_chat(event, at_only) is False

    name_only = _enabled_config(
        tmp_path,
        CHAT_WAKE_AT_ENABLED="false",
        CHAT_WAKE_NAME_ENABLED="true",
    )
    assert gate.eligible_for_chat(event, name_only) is True

    other_name = _event(text="这个游戏多少钱", nickname_prefix="别人")
    assert gate.eligible_for_chat(other_name, name_only) is False


def test_name_wake_does_not_require_is_tome(monkeypatch, tmp_path):
    monkeypatch.setattr(gate, "_configured_nicknames", lambda: {"小狐"})
    event = _event(
        text="这个游戏多少钱", nickname_prefix="小狐", to_me=False
    )
    delattr(event, "is_tome")
    config = _enabled_config(
        tmp_path,
        CHAT_WAKE_AT_ENABLED="false",
        CHAT_WAKE_NAME_ENABLED="true",
    )
    assert gate.eligible_for_chat(event, config) is True


def test_config_parses_hardening_values(monkeypatch, tmp_path):
    _patch_env(
        monkeypatch,
        {
            "CHAT_DB_PATH": str(tmp_path / "chat.db"),
            "CHAT_MAX_INPUT": "500",
            "CHAT_USER_COOLDOWN_SECONDS": "2.5",
            "CHAT_MAX_CONCURRENT": "3",
            "CHAT_MAX_TOOL_ROUNDS": "1",
            "CHAT_MAX_TOOL_CALLS": "2",
            "CHAT_TOOL_TIMEOUT_SECONDS": "12",
            "CHAT_STEAM_TOOLS_ENABLED": "false",
        },
    )
    config = chat_config.get_chat_config()
    assert config.max_input == 500
    assert config.user_cooldown_seconds == 2.5
    assert config.max_concurrent == 3
    assert config.max_tool_rounds == 1
    assert config.max_tool_calls == 2
    assert config.tool_timeout_seconds == 12.0
    assert config.steam_tools_enabled is False


def test_milky_mention_wakes_when_at_enabled(tmp_path):
    event = _event(text="你好", at_bot=False)
    event.original_message = [
        SimpleNamespace(type="mention", data={"user_id": "10000"}),
        SimpleNamespace(type="text", data={"text": "你好"}),
    ]
    assert gate.eligible_for_chat(event, _enabled_config(tmp_path)) is True


def test_reply_only_does_not_wake(tmp_path):
    event = _event(to_me=True, at_bot=False)
    config = _enabled_config(tmp_path, CHAT_WAKE_NAME_ENABLED="true")
    assert gate.eligible_for_chat(event, config) is False


def _reply_event(*, sender_id: int = 10000, text: str = "继续"):
    event = _event(text=text, at_bot=False, to_me=True)
    event.reply = SimpleNamespace(
        sender=SimpleNamespace(user_id=sender_id),
        message=[SimpleNamespace(type="text", data={"text": "原消息"})],
    )
    return event


def test_reply_to_bot_wakes_when_enabled(tmp_path):
    event = _reply_event(sender_id=10000)
    disabled = _enabled_config(tmp_path, CHAT_WAKE_AT_ENABLED="false")
    assert gate.eligible_for_chat(event, disabled) is False

    enabled = _enabled_config(
        tmp_path,
        CHAT_WAKE_AT_ENABLED="false",
        CHAT_WAKE_REPLY_ENABLED="true",
    )
    assert gate.eligible_for_chat(event, enabled) is True


def test_reply_to_other_user_does_not_wake(tmp_path):
    event = _reply_event(sender_id=10001)
    config = _enabled_config(
        tmp_path,
        CHAT_WAKE_AT_ENABLED="false",
        CHAT_WAKE_REPLY_ENABLED="true",
    )
    assert gate.eligible_for_chat(event, config) is False


def test_milky_reply_sender_id_wakes(tmp_path):
    event = _event(text="继续", at_bot=False, to_me=True)
    event.reply = SimpleNamespace(sender_id=10000)
    config = _enabled_config(
        tmp_path,
        CHAT_WAKE_AT_ENABLED="false",
        CHAT_WAKE_REPLY_ENABLED="true",
    )
    assert gate.eligible_for_chat(event, config) is True


def test_reply_segment_sender_id_fallback(tmp_path):
    event = _event(text="继续", at_bot=False, to_me=True)
    event.reply = None
    event.original_message = [
        {"type": "reply", "data": {"message_seq": 1, "sender_id": 10000}},
        {"type": "text", "data": {"text": "继续"}},
    ]
    config = _enabled_config(
        tmp_path,
        CHAT_WAKE_AT_ENABLED="false",
        CHAT_WAKE_REPLY_ENABLED="true",
    )
    assert gate.eligible_for_chat(event, config) is True


def test_history_roundtrip_and_isolation(tmp_path):
    db_path = str(tmp_path / "chat.db")
    store.append_history(db_path, "group-1", [("user", "u1"), ("assistant", "a1")])
    store.append_history(db_path, "group-1", [("user", "u2"), ("assistant", "a2")])
    store.append_history(db_path, "group-2", [("user", "other")])

    assert store.load_history(db_path, "group-1", 10) == [
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "a2"},
    ]
    assert store.load_history(db_path, "group-1", 2) == [
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "a2"},
    ]
    assert store.load_history(db_path, "group-2", 10) == [
        {"role": "user", "content": "other"},
    ]
    assert store.load_history(db_path, "group-1", 0) == []


def test_generate_reply_uses_history_and_persists(monkeypatch, tmp_path):
    config = _enabled_config(tmp_path)
    monkeypatch.setattr(llm, "_load_paint_config", lambda: None)
    seen: list[list[dict[str, str]]] = []

    async def fake_call_llm(_config, messages, tools=None):
        seen.append(messages)
        return {"role": "assistant", "content": f"答案{len(seen)}"}

    monkeypatch.setattr(llm, "call_llm", fake_call_llm)

    first = asyncio.run(llm.generate_reply(config, "group-1", "alice", "第一问"))
    second = asyncio.run(llm.generate_reply(config, "group-1", "bob", "第二问"))

    assert first.text == "答案1"
    assert first.images == []
    assert second.text == "答案2"
    assert seen[0] == [
        {"role": "system", "content": chat_config.DEFAULT_SYSTEM_PROMPT},
        {"role": "user", "content": "alice: 第一问"},
    ]
    assert seen[1] == [
        {"role": "system", "content": chat_config.DEFAULT_SYSTEM_PROMPT},
        {"role": "user", "content": "alice: 第一问"},
        {"role": "assistant", "content": "答案1"},
        {"role": "user", "content": "bob: 第二问"},
    ]

    stored = store.load_history(config.db_path, "group-1", 10)
    assert stored[-2:] == [
        {"role": "user", "content": "bob: 第二问"},
        {"role": "assistant", "content": "答案2"},
    ]


def test_generate_reply_truncates_and_skips_persist_on_error(monkeypatch, tmp_path):
    config = _enabled_config(tmp_path, CHAT_MAX_OUTPUT="4")
    monkeypatch.setattr(llm, "_load_paint_config", lambda: None)

    async def long_call(_config, _messages, tools=None):
        return {"role": "assistant", "content": "123456789"}

    monkeypatch.setattr(llm, "call_llm", long_call)
    reply = asyncio.run(llm.generate_reply(config, "group-1", "alice", "hi"))
    assert reply.text == "1234…"

    async def failing_call(_config, _messages, tools=None):
        raise RuntimeError("boom")

    monkeypatch.setattr(llm, "call_llm", failing_call)
    with pytest.raises(RuntimeError):
        asyncio.run(llm.generate_reply(config, "group-2", "alice", "hi"))
    assert store.load_history(config.db_path, "group-2", 10) == []


def test_generate_reply_executes_paint_tool(monkeypatch, tmp_path):
    config = _enabled_config(tmp_path)
    monkeypatch.setattr(llm, "_load_paint_config", lambda: object())
    calls: list[dict] = []

    async def fake_call_llm(_config, messages, tools=None):
        calls.append(
            {
                "messages": [dict(item) for item in messages],
                "tools": tools,
            }
        )
        if len(calls) == 1:
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": "generate_image",
                            "arguments": json.dumps({"prompt": "一只猫"}),
                        },
                    }
                ],
            }
        return {"role": "assistant", "content": "画好了"}

    executed: list[tuple[str, str, str]] = []

    async def fake_execute_tool(name, arguments, user_key, **_kwargs):
        executed.append((name, arguments, user_key))
        return "图片已生成", b"PNGDATA"

    monkeypatch.setattr(llm, "call_llm", fake_call_llm)
    monkeypatch.setattr(llm, "_execute_tool", fake_execute_tool)

    result = asyncio.run(
        llm.generate_reply(
            config, "group-1", "alice", "画一只猫", user_key="10001"
        )
    )

    assert result.text == "画好了"
    assert result.images == [b"PNGDATA"]
    assert executed == [
        ("generate_image", json.dumps({"prompt": "一只猫"}), "10001")
    ]
    assert calls[0]["tools"] is not None
    assert calls[1]["messages"][-2]["role"] == "assistant"
    assert calls[1]["messages"][-2]["tool_calls"][0]["id"] == "call_1"
    assert calls[1]["messages"][-1] == {
        "role": "tool",
        "tool_call_id": "call_1",
        "content": "图片已生成",
    }


def test_execute_tool_handles_invalid_arguments(monkeypatch):
    monkeypatch.setattr(llm, "_load_paint_config", lambda: object())
    text, image = asyncio.run(llm._execute_tool("generate_image", "not json", "u"))
    assert "JSON" in text
    assert image is None

    text, image = asyncio.run(llm._execute_tool("unknown", "{}", "u"))
    assert "未知工具" in text
    assert image is None


def test_execute_tool_calls_paint_service(monkeypatch):
    from plugins.paint import service as paint_service

    monkeypatch.setattr(llm, "_load_paint_config", lambda: object())

    async def fake_generate(_config, _user_key, prompt, size=None):
        assert prompt == "cat"
        assert size is None
        return b"IMG"

    monkeypatch.setattr(paint_service, "generate_for_user", fake_generate)
    text, image = asyncio.run(
        llm._execute_tool("generate_image", '{"prompt": "cat"}', "u1")
    )
    assert image == b"IMG"
    assert "已生成" in text


def test_call_llm_builds_request_and_parses_content(monkeypatch, tmp_path):
    config = _enabled_config(tmp_path, CHAT_API_BASE="https://example.com/v1/")
    captured: dict = {}

    class FakeResponse:
        status_code = 200
        text = ""

        def json(self):
            return {"choices": [{"message": {"role": "assistant", "content": "hello"}}]}

    class FakeClient:
        def __init__(self, **kwargs):
            captured["client_kwargs"] = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            captured.update(url=url, headers=headers, json=json)
            return FakeResponse()

    monkeypatch.setattr(llm.httpx, "AsyncClient", FakeClient)
    message = asyncio.run(
        llm.call_llm(config, [{"role": "user", "content": "hi"}])
    )
    assert message == {"role": "assistant", "content": "hello"}
    assert captured["url"] == "https://example.com/v1/chat/completions"
    assert captured["headers"]["Authorization"] == "Bearer sk-test"
    assert captured["json"]["model"] == chat_config.DEFAULT_MODEL
    assert "tools" not in captured["json"]


def test_call_llm_includes_tools_when_provided(monkeypatch, tmp_path):
    config = _enabled_config(tmp_path)
    captured: dict = {}

    class FakeResponse:
        status_code = 200
        text = ""

        def json(self):
            return {"choices": [{"message": {"role": "assistant", "content": "ok"}}]}

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            captured["json"] = json
            return FakeResponse()

    monkeypatch.setattr(llm.httpx, "AsyncClient", FakeClient)
    tools = [{"type": "function", "function": {"name": "generate_image"}}]
    asyncio.run(
        llm.call_llm(config, [{"role": "user", "content": "hi"}], tools=tools)
    )
    assert captured["json"]["tools"] == tools


def test_call_llm_raises_on_http_error(monkeypatch, tmp_path):
    config = _enabled_config(tmp_path)

    class FakeResponse:
        status_code = 401
        text = "unauthorized"

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            return FakeResponse()

    monkeypatch.setattr(llm.httpx, "AsyncClient", FakeClient)
    with pytest.raises(RuntimeError, match="401"):
        asyncio.run(llm.call_llm(config, [{"role": "user", "content": "hi"}]))


def test_call_llm_retries_transient_522_then_succeeds(monkeypatch, tmp_path):
    config = _enabled_config(tmp_path)
    monkeypatch.setattr(llm, "_RETRY_BACKOFF_SECONDS", 0.0)
    calls = {"count": 0}

    class FakeResponse:
        def __init__(self, status_code: int, text: str = "", payload=None):
            self.status_code = status_code
            self.text = text
            self._payload = payload

        def json(self):
            return self._payload

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            calls["count"] += 1
            if calls["count"] == 1:
                return FakeResponse(522, "")
            return FakeResponse(
                200, payload={"choices": [{"message": {"role": "assistant", "content": "ok"}}]}
            )

    monkeypatch.setattr(llm.httpx, "AsyncClient", FakeClient)
    message = asyncio.run(
        llm.call_llm(config, [{"role": "user", "content": "hi"}])
    )
    assert message == {"role": "assistant", "content": "ok"}
    assert calls["count"] == 2


def test_call_llm_raises_after_retries_exhausted(monkeypatch, tmp_path):
    config = _enabled_config(tmp_path)
    monkeypatch.setattr(llm, "_RETRY_BACKOFF_SECONDS", 0.0)
    calls = {"count": 0}

    class FakeResponse:
        status_code = 522
        text = ""

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            calls["count"] += 1
            return FakeResponse()

    monkeypatch.setattr(llm.httpx, "AsyncClient", FakeClient)
    with pytest.raises(RuntimeError, match="522"):
        asyncio.run(llm.call_llm(config, [{"role": "user", "content": "hi"}]))
    assert calls["count"] == 3


def test_call_llm_does_not_retry_non_retryable_status(monkeypatch, tmp_path):
    config = _enabled_config(tmp_path)
    calls = {"count": 0}

    class FakeResponse:
        status_code = 401
        text = "unauthorized"

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            calls["count"] += 1
            return FakeResponse()

    monkeypatch.setattr(llm.httpx, "AsyncClient", FakeClient)
    with pytest.raises(RuntimeError, match="401"):
        asyncio.run(llm.call_llm(config, [{"role": "user", "content": "hi"}]))
    assert calls["count"] == 1


def test_call_llm_raises_on_malformed_response(monkeypatch, tmp_path):
    config = _enabled_config(tmp_path)

    class FakeResponse:
        status_code = 200
        text = ""

        def json(self):
            return {}

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            return FakeResponse()

    monkeypatch.setattr(llm.httpx, "AsyncClient", FakeClient)
    with pytest.raises(RuntimeError, match="格式异常"):
        asyncio.run(llm.call_llm(config, [{"role": "user", "content": "hi"}]))


def test_extract_content_handles_list_parts():
    assert llm.extract_content({"content": [{"text": "a"}, {"text": "b"}]}) == "ab"
    assert llm.extract_content({}) == ""


def test_generate_reply_survives_history_write_failure(monkeypatch, tmp_path):
    config = _enabled_config(tmp_path)
    monkeypatch.setattr(llm, "_load_paint_config", lambda: None)

    async def fake_call_llm(_config, _messages, tools=None):
        return {"role": "assistant", "content": "仍然要回复"}

    def broken_append(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(llm, "call_llm", fake_call_llm)
    monkeypatch.setattr(llm, "append_history", broken_append)

    result = asyncio.run(llm.generate_reply(config, "group-1", "alice", "hi"))
    assert result.text == "仍然要回复"


def test_generate_reply_caps_tool_calls_per_round(monkeypatch, tmp_path):
    config = _enabled_config(tmp_path, CHAT_MAX_TOOL_CALLS="1")
    monkeypatch.setattr(llm, "_load_paint_config", lambda: object())
    calls = {"llm": 0, "tool": 0}

    async def fake_call_llm(_config, messages, tools=None):
        calls["llm"] += 1
        if calls["llm"] == 1:
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": f"call_{i}",
                        "type": "function",
                        "function": {"name": "generate_image", "arguments": "{}"},
                    }
                    for i in range(3)
                ],
            }
        return {"role": "assistant", "content": "完成"}

    async def fake_execute_tool(name, arguments, user_key, **_kwargs):
        calls["tool"] += 1
        return "ok", None

    monkeypatch.setattr(llm, "call_llm", fake_call_llm)
    monkeypatch.setattr(llm, "_execute_tool", fake_execute_tool)

    result = asyncio.run(llm.generate_reply(config, "group-1", "alice", "画图"))
    assert result.text == "完成"
    assert calls["tool"] == 1


def test_generate_reply_does_not_execute_tools_on_last_round(monkeypatch, tmp_path):
    config = _enabled_config(tmp_path, CHAT_MAX_TOOL_ROUNDS="0")
    monkeypatch.setattr(llm, "_load_paint_config", lambda: object())
    executed = []
    seen_tools = []

    async def fake_call_llm(_config, _messages, tools=None):
        seen_tools.append(tools)
        return {
            "role": "assistant",
            "content": "直接回答",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "generate_image", "arguments": "{}"},
                }
            ],
        }

    async def fake_execute_tool(*_args, **_kwargs):
        executed.append(True)
        return "ok", None

    monkeypatch.setattr(llm, "call_llm", fake_call_llm)
    monkeypatch.setattr(llm, "_execute_tool", fake_execute_tool)

    result = asyncio.run(llm.generate_reply(config, "group-1", "alice", "hi"))
    assert result.text == "直接回答"
    assert executed == []
    assert seen_tools == [None]


def test_handle_chat_adds_and_removes_reaction(monkeypatch, tmp_path):
    import plugins.chat as chat_plugin

    config = _enabled_config(tmp_path, CHAT_USER_COOLDOWN_SECONDS="0")
    calls: list[str] = []

    async def fake_cleanup(bot, event):
        calls.append("add")

        async def remove():
            calls.append("remove")

        return remove

    async def fake_generate_reply(*args, **kwargs):
        calls.append("generate")
        return SimpleNamespace(text="你好", images=[])

    async def fake_send(message, **kwargs):
        calls.append("send")
        return True

    monkeypatch.setattr(chat_plugin, "reaction_cleanup", fake_cleanup)
    monkeypatch.setattr(chat_plugin, "get_chat_config", lambda: config)
    monkeypatch.setattr(chat_plugin, "generate_reply", fake_generate_reply)
    monkeypatch.setattr(chat_plugin, "send", fake_send)

    asyncio.run(chat_plugin.handle_chat(object(), _event(user_id=55555)))
    assert calls == ["add", "generate", "send", "remove"]


def test_handle_chat_renders_markdown_image(monkeypatch, tmp_path):
    import plugins.chat as chat_plugin

    config = _enabled_config(
        tmp_path,
        CHAT_USER_COOLDOWN_SECONDS="0",
        CHAT_MARKDOWN_IMAGE_ENABLED="true",
    )
    rendered: list[str] = []
    sent: list[object] = []

    async def fake_cleanup(bot, event):
        return None

    async def fake_generate_reply(*args, **kwargs):
        return SimpleNamespace(text="**你好**", images=[])

    async def fake_render(text):
        rendered.append(text)
        return b"PNG"

    async def fake_send(message, **kwargs):
        sent.append(message)
        return True

    monkeypatch.setattr(chat_plugin, "reaction_cleanup", fake_cleanup)
    monkeypatch.setattr(chat_plugin, "get_chat_config", lambda: config)
    monkeypatch.setattr(chat_plugin, "generate_reply", fake_generate_reply)
    monkeypatch.setattr(chat_plugin, "render_markdown_image", fake_render)
    monkeypatch.setattr(chat_plugin, "image", lambda raw=None: ("img", raw))
    monkeypatch.setattr(chat_plugin, "send", fake_send)

    asyncio.run(chat_plugin.handle_chat(object(), _event(user_id=55556)))
    assert rendered == ["**你好**"]
    assert sent == [("img", b"PNG")]


def test_handle_chat_markdown_image_falls_back_to_native(monkeypatch, tmp_path):
    import plugins.chat as chat_plugin

    config = _enabled_config(
        tmp_path,
        CHAT_USER_COOLDOWN_SECONDS="0",
        CHAT_MARKDOWN_ENABLED="true",
        CHAT_MARKDOWN_IMAGE_ENABLED="true",
    )
    sent: list[object] = []

    async def fake_cleanup(bot, event):
        return None

    async def fake_generate_reply(*args, **kwargs):
        return SimpleNamespace(text="**你好**", images=[])

    async def fake_render(text):
        return None

    async def fake_send(message, **kwargs):
        sent.append(message)
        return True

    monkeypatch.setattr(chat_plugin, "reaction_cleanup", fake_cleanup)
    monkeypatch.setattr(chat_plugin, "get_chat_config", lambda: config)
    monkeypatch.setattr(chat_plugin, "generate_reply", fake_generate_reply)
    monkeypatch.setattr(chat_plugin, "render_markdown_image", fake_render)
    monkeypatch.setattr(
        chat_plugin, "markdown", lambda text: ("markdown", text)
    )
    monkeypatch.setattr(chat_plugin, "send", fake_send)

    asyncio.run(chat_plugin.handle_chat(object(), _event(user_id=55557)))
    assert sent == [("markdown", "**你好**")]
