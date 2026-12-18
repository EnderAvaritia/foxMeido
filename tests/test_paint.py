from __future__ import annotations

import asyncio
import base64

import pytest

from plugins import env_utils
from plugins.paint import config as paint_config
from plugins.paint import service as paint_service


def _patch_env(monkeypatch, values: dict[str, str]) -> None:
    def fake_read(key: str) -> str:
        return values.get(key, "")

    monkeypatch.setattr(env_utils, "_read_dotenv", fake_read)
    monkeypatch.setattr(paint_config, "_read_dotenv", fake_read)


def _config(**overrides):
    values = {
        "PAINT_ENABLED": "true",
        "PAINT_API_KEY": "sk-test",
        "PAINT_MODEL": "gpt-image-1",
        "PAINT_SIZE": "1024x1024",
        "PAINT_TIMEOUT": "30",
        "PAINT_COOLDOWN_SECONDS": "0",
        "PAINT_MAX_PROMPT_LENGTH": "1000",
    }
    values.update(overrides)
    return paint_config.PaintConfig(
        enabled=values["PAINT_ENABLED"].lower() in ("true", "1", "yes"),
        api_base=values.get("PAINT_API_BASE", paint_config.DEFAULT_API_BASE),
        api_key=values["PAINT_API_KEY"],
        model=values["PAINT_MODEL"],
        size=values["PAINT_SIZE"],
        timeout=float(values["PAINT_TIMEOUT"]),
        cooldown_seconds=float(values["PAINT_COOLDOWN_SECONDS"]),
        max_prompt_length=int(values["PAINT_MAX_PROMPT_LENGTH"]),
        max_image_bytes=int(values.get("PAINT_MAX_IMAGE_BYTES", 10 * 1024 * 1024)),
    )


def test_config_defaults_disabled(monkeypatch):
    _patch_env(monkeypatch, {})
    config = paint_config.get_paint_config()
    assert config.enabled is False
    assert config.ready is False
    assert config.api_base == paint_config.DEFAULT_API_BASE
    assert config.model == paint_config.DEFAULT_MODEL
    assert config.size == paint_config.DEFAULT_SIZE
    assert config.cooldown_seconds == 10.0


def test_config_parses_and_falls_back_to_chat(monkeypatch):
    _patch_env(
        monkeypatch,
        {
            "PAINT_ENABLED": "true",
            "CHAT_API_BASE": "https://chat.example.com/v1",
            "CHAT_API_KEY": "sk-chat",
            "PAINT_MODEL": "flux-1",
            "PAINT_SIZE": "1024X1792",
            "PAINT_TIMEOUT": "45",
            "PAINT_COOLDOWN_SECONDS": "0",
            "PAINT_MAX_PROMPT_LENGTH": "500",
        },
    )
    config = paint_config.get_paint_config()
    assert config.enabled is True
    assert config.ready is True
    assert config.api_base == "https://chat.example.com/v1"
    assert config.api_key == "sk-chat"
    assert config.model == "flux-1"
    assert config.size == "1024x1792"
    assert config.timeout == 45.0
    assert config.cooldown_seconds == 0.0
    assert config.max_prompt_length == 500


def test_config_invalid_size_falls_back(monkeypatch):
    _patch_env(monkeypatch, {"PAINT_SIZE": "not-a-size"})
    config = paint_config.get_paint_config()
    assert config.size == paint_config.DEFAULT_SIZE


def test_normalize_size():
    assert paint_config.normalize_size("1024x1024") == "1024x1024"
    assert paint_config.normalize_size("1024X1792") == "1024x1792"
    assert paint_config.normalize_size("abc") is None
    assert paint_config.normalize_size("") is None
    assert paint_config.normalize_size(None) is None


def test_validate_prompt():
    config = _config(PAINT_MAX_PROMPT_LENGTH="5")
    assert paint_service.validate_prompt(config, "  cat  ") == "cat"
    with pytest.raises(paint_service.PaintError, match="不能为空"):
        paint_service.validate_prompt(config, "   ")
    with pytest.raises(paint_service.PaintError, match="过长"):
        paint_service.validate_prompt(config, "123456")


def test_rate_limiter_cooldown():
    limiter = paint_service.PaintRateLimiter()
    assert limiter.check("u1", 10.0, now=100.0) == 0.0
    remaining = limiter.check("u1", 10.0, now=103.0)
    assert remaining == pytest.approx(7.0)
    assert limiter.check("u1", 10.0, now=110.0) == 0.0
    assert limiter.check("u1", 0.0, now=111.0) == 0.0
    assert limiter.check("u2", 10.0, now=100.0) == 0.0


def test_generate_for_user_checks_enabled_ready_and_cooldown(monkeypatch):
    disabled = _config(PAINT_ENABLED="false")
    with pytest.raises(paint_service.PaintError, match="未启用"):
        asyncio.run(paint_service.generate_for_user(disabled, "u1", "cat"))

    not_ready = _config(PAINT_API_KEY="")
    with pytest.raises(paint_service.PaintError, match="配置不完整"):
        asyncio.run(paint_service.generate_for_user(not_ready, "u1", "cat"))

    config = _config(PAINT_COOLDOWN_SECONDS="60")
    monkeypatch.setattr(paint_service, "generate_image", _fake_generate_image)

    first = asyncio.run(paint_service.generate_for_user(config, "u-cooldown", "cat"))
    assert first == b"IMG"
    with pytest.raises(paint_service.PaintError, match="太快"):
        asyncio.run(paint_service.generate_for_user(config, "u-cooldown", "cat"))


async def _fake_generate_image(config, prompt, *, size=None):
    return b"IMG"


def test_generate_image_b64_response(monkeypatch):
    config = _config(PAINT_API_BASE="https://example.com/v1/")
    captured: dict = {}
    raw = b"PNGDATA"

    class FakeResponse:
        status_code = 200
        text = ""

        def json(self):
            return {"data": [{"b64_json": base64.b64encode(raw).decode()}]}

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

    monkeypatch.setattr(paint_service.httpx, "AsyncClient", FakeClient)
    data = asyncio.run(paint_service.generate_image(config, "a cat"))
    assert data == raw
    assert captured["url"] == "https://example.com/v1/images/generations"
    assert captured["headers"]["Authorization"] == "Bearer sk-test"
    assert captured["json"] == {
        "model": "gpt-image-1",
        "prompt": "a cat",
        "n": 1,
        "size": "1024x1024",
    }


def test_generate_image_url_response_and_custom_size(monkeypatch):
    config = _config()
    captured: dict = {}

    class FakeResponse:
        def __init__(self, status_code=200, payload=None, content=b""):
            self.status_code = status_code
            self._payload = payload
            self.content = content
            self.text = ""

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
            captured["json"] = json
            return FakeResponse(payload={"data": [{"url": "https://cdn.example.com/a.png"}]})

        async def get(self, url):
            captured["get_url"] = url
            return FakeResponse(content=b"URLIMG")

    async def _public(_url):
        return True

    monkeypatch.setattr(paint_service, "is_safe_public_url_async", _public)
    monkeypatch.setattr(paint_service.httpx, "AsyncClient", FakeClient)
    data = asyncio.run(
        paint_service.generate_image(config, "a dog", size="1024X1792")
    )
    assert data == b"URLIMG"
    assert captured["get_url"] == "https://cdn.example.com/a.png"
    assert captured["json"]["size"] == "1024x1792"


def test_generate_image_errors(monkeypatch):
    config = _config()

    with pytest.raises(paint_service.PaintError, match="尺寸格式"):
        asyncio.run(paint_service.generate_image(config, "cat", size="bad"))

    class FakeResponse:
        status_code = 500
        text = "server error"

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            return FakeResponse()

    monkeypatch.setattr(paint_service.httpx, "AsyncClient", FakeClient)
    with pytest.raises(paint_service.PaintError, match="500"):
        asyncio.run(paint_service.generate_image(config, "cat"))


def test_rate_limiter_blocks_concurrent_request():
    limiter = paint_service.PaintRateLimiter()
    assert limiter.acquire("u1", 10.0, now=100.0) == 0.0
    assert limiter.acquire("u1", 10.0, now=101.0) == -1.0
    limiter.release("u1")
    assert limiter.acquire("u1", 10.0, now=102.0) == pytest.approx(8.0)
    assert limiter.acquire("u2", 10.0, now=102.0) == 0.0


def test_generate_image_rejects_private_and_redirect_urls(monkeypatch):
    config = _config()

    class FakeResponse:
        def __init__(self, status_code=200, payload=None, content=b"", headers=None):
            self.status_code = status_code
            self._payload = payload
            self.content = content
            self.headers = headers or {}
            self.text = ""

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
            return FakeResponse(
                payload={"data": [{"url": "http://127.0.0.1/a.png"}]}
            )

    monkeypatch.setattr(paint_service.httpx, "AsyncClient", FakeClient)
    with pytest.raises(paint_service.PaintError, match="不合法"):
        asyncio.run(paint_service.generate_image(config, "cat"))

    class RedirectClient(FakeClient):
        async def post(self, url, headers=None, json=None):
            return FakeResponse(
                payload={"data": [{"url": "https://cdn.example.com/a.png"}]}
            )

        async def get(self, url):
            return FakeResponse(status_code=302)

    async def _public(_url):
        return True

    monkeypatch.setattr(paint_service, "is_safe_public_url_async", _public)
    monkeypatch.setattr(paint_service.httpx, "AsyncClient", RedirectClient)
    with pytest.raises(paint_service.PaintError, match="重定向"):
        asyncio.run(paint_service.generate_image(config, "cat"))


def test_generate_image_rejects_non_image_content_type(monkeypatch):
    config = _config()

    class FakeResponse:
        def __init__(self, status_code=200, payload=None, content=b"", headers=None):
            self.status_code = status_code
            self._payload = payload
            self.content = content
            self.headers = headers or {}
            self.text = ""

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
            return FakeResponse(
                payload={"data": [{"url": "https://cdn.example.com/a.png"}]}
            )

        async def get(self, url):
            return FakeResponse(
                content=b"<html>",
                headers={"content-type": "text/html"},
            )

    async def _public(_url):
        return True

    monkeypatch.setattr(paint_service, "is_safe_public_url_async", _public)
    monkeypatch.setattr(paint_service.httpx, "AsyncClient", FakeClient)
    with pytest.raises(paint_service.PaintError, match="不是图片"):
        asyncio.run(paint_service.generate_image(config, "cat"))


def test_generate_image_rejects_oversized_b64(monkeypatch):
    config = _config(PAINT_MAX_IMAGE_BYTES="4")
    raw = base64.b64encode(b"1234567890").decode()

    class FakeResponse:
        status_code = 200
        text = ""

        def json(self):
            return {"data": [{"b64_json": raw}]}

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            return FakeResponse()

    monkeypatch.setattr(paint_service.httpx, "AsyncClient", FakeClient)
    with pytest.raises(paint_service.PaintError, match="过大"):
        asyncio.run(paint_service.generate_image(config, "cat"))


def test_generate_image_error_does_not_leak_upstream_body(monkeypatch):
    config = _config()

    class FakeResponse:
        status_code = 500
        text = "SECRET upstream body"

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            return FakeResponse()

    monkeypatch.setattr(paint_service.httpx, "AsyncClient", FakeClient)
    with pytest.raises(paint_service.PaintError) as exc_info:
        asyncio.run(paint_service.generate_image(config, "cat"))
    assert "500" in str(exc_info.value)
    assert "SECRET" not in str(exc_info.value)


def test_generate_image_missing_data_raises(monkeypatch):
    config = _config()

    class FakeResponse:
        status_code = 200
        text = ""

        def json(self):
            return {"data": []}

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            return FakeResponse()

    monkeypatch.setattr(paint_service.httpx, "AsyncClient", FakeClient)
    with pytest.raises(paint_service.PaintError, match="未返回图片"):
        asyncio.run(paint_service.generate_image(config, "cat"))
