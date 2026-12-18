from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from plugins import _chat_core as chat_core
from plugins import env_utils


def _patch_env(monkeypatch, values: dict[str, str]) -> None:
    def fake_read(key: str) -> str:
        return values.get(key, "")

    monkeypatch.setattr(env_utils, "_read_dotenv", fake_read)
    monkeypatch.setattr(chat_core, "_read_dotenv", fake_read)


def _event(
    *,
    text: str = "你好",
    group_id: int | None = 20002,
    to_me: bool = True,
    user_id: int = 10001,
):
    return SimpleNamespace(
        user_id=user_id,
        group_id=group_id,
        message_id=333,
        sender=SimpleNamespace(nickname="alice", card=""),
        get_plaintext=lambda: text,
        is_tome=lambda: to_me,
    )


def _enabled_config(tmp_path, **overrides):
    values = {
        "CHAT_ENABLED": "true",
        "CHAT_API_KEY": "sk-test",
        "CHAT_DB_PATH": str(tmp_path / "chat.db"),
    }
    values.update(overrides)
    return chat_core.ChatConfig(
        enabled=values.get("CHAT_ENABLED", "false").lower() in ("true", "1", "yes"),
        api_base=values.get("CHAT_API_BASE", chat_core.DEFAULT_API_BASE),
        api_key=values.get("CHAT_API_KEY", ""),
        model=values.get("CHAT_MODEL", chat_core.DEFAULT_MODEL),
        system_prompt=values.get("CHAT_SYSTEM_PROMPT", chat_core.DEFAULT_SYSTEM_PROMPT),
        max_history=int(values.get("CHAT_MAX_HISTORY", 12)),
        timeout=float(values.get("CHAT_TIMEOUT", 60)),
        max_output=int(values.get("CHAT_MAX_OUTPUT", 2000)),
        max_tokens=int(values.get("CHAT_MAX_TOKENS", 1024)),
        allow_groups=chat_core._parse_group_ids(values.get("CHAT_ALLOW_GROUPS", "")),
        db_path=values["CHAT_DB_PATH"],
    )


def test_config_defaults_disabled(monkeypatch, tmp_path):
    _patch_env(monkeypatch, {"CHAT_DB_PATH": str(tmp_path / "chat.db")})
    config = chat_core.get_chat_config()
    assert config.enabled is False
    assert config.ready is False
    assert config.api_base == chat_core.DEFAULT_API_BASE
    assert config.model == chat_core.DEFAULT_MODEL
    assert config.max_history == 12
    assert config.max_output == 2000


def test_config_parses_values(monkeypatch, tmp_path):
    db_path = str(tmp_path / "chat.db")
    _patch_env(
        monkeypatch,
        {
            "CHAT_ENABLED": "true",
            "CHAT_API_BASE": "https://example.com/v1",
            "CHAT_API_KEY": "sk-test",
            "CHAT_MODEL": "test-model",
            "CHAT_SYSTEM_PROMPT": "custom prompt",
            "CHAT_MAX_HISTORY": "6",
            "CHAT_TIMEOUT": "15",
            "CHAT_MAX_OUTPUT": "500",
            "CHAT_MAX_TOKENS": "256",
            "CHAT_ALLOW_GROUPS": "123, 456，789",
            "CHAT_DB_PATH": db_path,
        },
    )
    config = chat_core.get_chat_config()
    assert config.enabled is True
    assert config.ready is True
    assert config.api_base == "https://example.com/v1"
    assert config.model == "test-model"
    assert config.system_prompt == "custom prompt"
    assert config.max_history == 6
    assert config.timeout == 15.0
    assert config.max_output == 500
    assert config.max_tokens == 256
    assert config.allow_groups == frozenset({123, 456, 789})
    assert config.db_path == db_path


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
    config = chat_core.get_chat_config()
    assert config.max_history == 12
    assert config.timeout == 60.0


def test_eligible_requires_enabled_group_at_and_text(tmp_path):
    config = _enabled_config(tmp_path)
    assert chat_core.eligible_for_chat(_event(), config) is True

    disabled = _enabled_config(tmp_path, CHAT_ENABLED="false")
    assert chat_core.eligible_for_chat(_event(), disabled) is False

    # 配置不完整时仍允许匹配，由 handler 记录一次警告并静默跳过
    missing_key = _enabled_config(tmp_path, CHAT_API_KEY="")
    assert chat_core.eligible_for_chat(_event(), missing_key) is True
    assert missing_key.ready is False

    assert chat_core.eligible_for_chat(_event(to_me=False), config) is False
    assert chat_core.eligible_for_chat(_event(group_id=None), config) is False
    assert chat_core.eligible_for_chat(_event(text="   "), config) is False


def test_eligible_respects_allow_groups(tmp_path):
    config = _enabled_config(tmp_path, CHAT_ALLOW_GROUPS="123")
    assert chat_core.eligible_for_chat(_event(group_id=123), config) is True
    assert chat_core.eligible_for_chat(_event(group_id=456), config) is False


def test_history_roundtrip_and_isolation(tmp_path):
    db_path = str(tmp_path / "chat.db")
    chat_core.append_history(db_path, "group-1", [("user", "u1"), ("assistant", "a1")])
    chat_core.append_history(db_path, "group-1", [("user", "u2"), ("assistant", "a2")])
    chat_core.append_history(db_path, "group-2", [("user", "other")])

    assert chat_core.load_history(db_path, "group-1", 10) == [
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "a2"},
    ]
    assert chat_core.load_history(db_path, "group-1", 2) == [
        {"role": "user", "content": "u2"},
        {"role": "assistant", "content": "a2"},
    ]
    assert chat_core.load_history(db_path, "group-2", 10) == [
        {"role": "user", "content": "other"},
    ]
    assert chat_core.load_history(db_path, "group-1", 0) == []


def test_generate_reply_uses_history_and_persists(monkeypatch, tmp_path):
    config = _enabled_config(tmp_path)
    seen: list[list[dict[str, str]]] = []

    async def fake_call_llm(_config, messages):
        seen.append(messages)
        return f"答案{len(seen)}"

    monkeypatch.setattr(chat_core, "call_llm", fake_call_llm)

    first = asyncio.run(chat_core.generate_reply(config, "group-1", "alice", "第一问"))
    second = asyncio.run(chat_core.generate_reply(config, "group-1", "bob", "第二问"))

    assert first == "答案1"
    assert second == "答案2"
    assert seen[0] == [
        {"role": "system", "content": chat_core.DEFAULT_SYSTEM_PROMPT},
        {"role": "user", "content": "alice: 第一问"},
    ]
    assert seen[1] == [
        {"role": "system", "content": chat_core.DEFAULT_SYSTEM_PROMPT},
        {"role": "user", "content": "alice: 第一问"},
        {"role": "assistant", "content": "答案1"},
        {"role": "user", "content": "bob: 第二问"},
    ]

    stored = chat_core.load_history(config.db_path, "group-1", 10)
    assert stored[-2:] == [
        {"role": "user", "content": "bob: 第二问"},
        {"role": "assistant", "content": "答案2"},
    ]


def test_generate_reply_truncates_and_skips_persist_on_error(monkeypatch, tmp_path):
    config = _enabled_config(tmp_path, CHAT_MAX_OUTPUT="4")

    async def long_call(_config, _messages):
        return "123456789"

    monkeypatch.setattr(chat_core, "call_llm", long_call)
    reply = asyncio.run(chat_core.generate_reply(config, "group-1", "alice", "hi"))
    assert reply == "1234…"

    async def failing_call(_config, _messages):
        raise RuntimeError("boom")

    monkeypatch.setattr(chat_core, "call_llm", failing_call)
    with pytest.raises(RuntimeError):
        asyncio.run(chat_core.generate_reply(config, "group-2", "alice", "hi"))
    assert chat_core.load_history(config.db_path, "group-2", 10) == []


def test_call_llm_builds_request_and_parses_content(monkeypatch, tmp_path):
    config = _enabled_config(tmp_path, CHAT_API_BASE="https://example.com/v1/")
    captured: dict = {}

    class FakeResponse:
        status_code = 200
        text = ""

        def json(self):
            return {"choices": [{"message": {"content": "hello"}}]}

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

    monkeypatch.setattr(chat_core.httpx, "AsyncClient", FakeClient)
    reply = asyncio.run(
        chat_core.call_llm(config, [{"role": "user", "content": "hi"}])
    )
    assert reply == "hello"
    assert captured["url"] == "https://example.com/v1/chat/completions"
    assert captured["headers"]["Authorization"] == "Bearer sk-test"
    assert captured["json"]["model"] == chat_core.DEFAULT_MODEL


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

    monkeypatch.setattr(chat_core.httpx, "AsyncClient", FakeClient)
    with pytest.raises(RuntimeError, match="401"):
        asyncio.run(chat_core.call_llm(config, [{"role": "user", "content": "hi"}]))


def test_extract_content_handles_list_parts():
    data = {"choices": [{"message": {"content": [{"text": "a"}, {"text": "b"}]}}]}
    assert chat_core._extract_content(data) == "ab"
    with pytest.raises(RuntimeError):
        chat_core._extract_content({})
