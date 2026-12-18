"""AI 对话引用/图片上下文测试（不访问真实网络）。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from plugins import env_utils
from plugins.chat import config as chat_config
from plugins.chat import context, llm, store


def test_config_parses_vision_values(monkeypatch, tmp_path):
    values = {
        "CHAT_VISION_ENABLED": "true",
        "CHAT_VISION_MAX_IMAGES": "3",
        "CHAT_VISION_MAX_IMAGE_BYTES": "2048",
        "CHAT_VISION_TIMEOUT_SECONDS": "8",
        "CHAT_DB_PATH": str(tmp_path / "chat.db"),
    }

    monkeypatch.setattr(
        env_utils, "_read_dotenv", lambda key: values.get(key, "")
    )
    monkeypatch.setattr(
        chat_config, "_read_dotenv", lambda key: values.get(key, "")
    )
    config = chat_config.get_chat_config()
    assert config.vision_enabled is True
    assert config.vision_max_images == 3
    assert config.vision_max_image_bytes == 2048
    assert config.vision_timeout_seconds == 8.0


def test_extract_quoted_text_from_adapter_reply_object():
    reply = SimpleNamespace(
        message=[
            SimpleNamespace(type="text", data={"text": "原消息"}),
            SimpleNamespace(
                type="image", data={"url": "https://example.com/a.png"}
            ),
        ],
        sender=SimpleNamespace(nickname="Bob", card=""),
    )
    event = SimpleNamespace(reply=reply, original_message=[])
    assert context.extract_quoted_text(event) == "Bob: 原消息[图片]"


def test_extract_quoted_text_and_images_from_raw_reply_segment():
    event = SimpleNamespace(
        reply=None,
        original_message=[
            {
                "type": "reply",
                "data": {
                    "sender_name": "Alice",
                    "segments": [
                        {"type": "text", "data": {"text": "被引用的内容"}},
                        {
                            "type": "image",
                            "data": {"temp_url": "https://example.com/quoted.png"},
                        },
                    ],
                },
            },
            {
                "type": "image",
                "data": {"temp_url": "https://example.com/current.png"},
            },
            {
                "type": "image",
                "data": {"url": "https://example.com/current.png"},
            },
        ],
    )
    assert context.extract_quoted_text(event) == "Alice: 被引用的内容[图片]"
    assert context.extract_image_urls(event) == [
        "https://example.com/current.png",
        "https://example.com/quoted.png",
    ]
    assert context.extract_quoted_text(SimpleNamespace(reply=None, original_message=[])) == ""


def test_build_user_content_without_quote_keeps_legacy_format():
    content, stored = context.build_user_content("alice", "你好")
    assert content == "alice: 你好"
    assert stored == "alice: 你好"


def test_build_user_content_with_quote_and_images():
    content, stored = context.build_user_content(
        "alice",
        "这图里是什么",
        quoted_text="Bob: 原消息",
        image_data_urls=["data:image/png;base64,AAA"],
    )
    assert isinstance(content, list)
    assert content[0]["type"] == "text"
    assert "[引用消息]\nBob: 原消息" in content[0]["text"]
    assert "[当前问题]\nalice: 这图里是什么" in content[0]["text"]
    assert "[附带 1 张图片]" in content[0]["text"]
    assert content[1] == {
        "type": "image_url",
        "image_url": {"url": "data:image/png;base64,AAA"},
    }
    assert stored == content[0]["text"]


def test_load_image_data_urls_downloads_safe_image(monkeypatch):
    captured: dict = {}

    class FakeResponse:
        status_code = 200
        headers = {"content-type": "image/png; charset=utf-8"}

        async def aiter_bytes(self):
            yield b"\x89PNG"

    class FakeStream:
        async def __aenter__(self):
            return FakeResponse()

        async def __aexit__(self, *args):
            return False

    class FakeClient:
        def __init__(self, **kwargs):
            captured["kwargs"] = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, method, url):
            captured["method"] = method
            captured["url"] = url
            return FakeStream()

    async def safe(_url):
        return True

    monkeypatch.setattr(context, "is_safe_public_url_async", safe)
    monkeypatch.setattr(context, "get_httpx_proxy", lambda: "")
    monkeypatch.setattr(context.httpx, "AsyncClient", FakeClient)

    urls = asyncio.run(
        context.load_image_data_urls(
            ["https://example.com/a.png"], max_images=2, max_bytes=1024, timeout=5
        )
    )
    assert len(urls) == 1
    assert urls[0].startswith("data:image/png;base64,")
    assert captured["method"] == "GET"
    assert captured["url"] == "https://example.com/a.png"
    assert captured["kwargs"]["follow_redirects"] is False


def test_load_image_data_urls_rejects_private_and_oversized(monkeypatch):
    class FakeResponse:
        status_code = 200
        headers = {"content-type": "image/png"}

        async def aiter_bytes(self):
            yield b"x" * 2048

    class FakeStream:
        async def __aenter__(self):
            return FakeResponse()

        async def __aexit__(self, *args):
            return False

    class FakeClient:
        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, _method, _url):
            return FakeStream()

    async def safe(url):
        return "private" not in url

    monkeypatch.setattr(context, "is_safe_public_url_async", safe)
    monkeypatch.setattr(context, "get_httpx_proxy", lambda: "")
    monkeypatch.setattr(context.httpx, "AsyncClient", FakeClient)

    assert asyncio.run(
        context.load_image_data_urls(
            ["https://private.example.com/a.png"], max_bytes=100
        )
    ) == []
    assert asyncio.run(
        context.load_image_data_urls(
            ["https://example.com/a.png"], max_bytes=100
        )
    ) == []


def test_generate_reply_sends_multimodal_content_and_stores_plain_text(
    monkeypatch, tmp_path
):
    config = chat_config.ChatConfig(
        enabled=True,
        wake_at_enabled=True,
        wake_name_enabled=False,
        api_base=chat_config.DEFAULT_API_BASE,
        api_key="sk-test",
        model=chat_config.DEFAULT_MODEL,
        system_prompt=chat_config.DEFAULT_SYSTEM_PROMPT,
        max_history=12,
        timeout=60.0,
        max_output=2000,
        max_tokens=1024,
        allow_groups=frozenset(),
        db_path=str(tmp_path / "chat.db"),
    )
    monkeypatch.setattr(llm, "_load_paint_config", lambda: None)
    seen: list[list[dict]] = []

    async def fake_call_llm(_config, messages, tools=None):
        seen.append(messages)
        return {"role": "assistant", "content": "看到了"}

    monkeypatch.setattr(llm, "call_llm", fake_call_llm)
    result = asyncio.run(
        llm.generate_reply(
            config,
            "group-1",
            "alice",
            "这图是什么",
            quoted_text="Bob: 引用内容",
            image_data_urls=["data:image/png;base64,AAA"],
        )
    )
    assert result.text == "看到了"
    user_message = seen[0][-1]
    assert user_message["role"] == "user"
    assert isinstance(user_message["content"], list)
    assert user_message["content"][0]["type"] == "text"
    assert user_message["content"][1]["type"] == "image_url"

    stored = store.load_history(config.db_path, "group-1", 10)
    assert stored[-2]["role"] == "user"
    assert isinstance(stored[-2]["content"], str)
    assert "[引用消息]" in stored[-2]["content"]
    assert "[附带 1 张图片]" in stored[-2]["content"]
    assert stored[-1] == {"role": "assistant", "content": "看到了"}
