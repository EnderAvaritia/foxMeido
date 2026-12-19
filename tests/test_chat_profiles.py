"""AI 对话多服务商 / 多模型 profile 路由测试。"""

from __future__ import annotations

import asyncio
import json

from plugins import env_utils
from plugins.chat import config as chat_config
from plugins.chat import llm


def _patch_env(monkeypatch, values: dict[str, str]) -> None:
    def fake_read(key: str) -> str:
        return values.get(key, "")

    monkeypatch.setattr(env_utils, "_read_dotenv", fake_read)
    monkeypatch.setattr(chat_config, "_read_dotenv", fake_read)


def _base_env(tmp_path) -> dict[str, str]:
    return {
        "CHAT_ENABLED": "true",
        "CHAT_API_BASE": "https://chat.example.com/v1",
        "CHAT_API_KEY": "sk-chat",
        "CHAT_MODEL": "chat-model",
        "CHAT_DB_PATH": str(tmp_path / "chat.db"),
    }


def test_config_parses_vision_and_tool_profiles(monkeypatch, tmp_path):
    values = _base_env(tmp_path)
    values.update(
        {
            "CHAT_VISION_API_BASE": "https://vision.example.com/v1",
            "CHAT_VISION_API_KEY": "sk-vision",
            "CHAT_VISION_MODEL": "vision-model",
            "CHAT_VISION_SUPPORTS_TOOLS": "true",
            "CHAT_TOOL_MODEL": "tool-model",
            "CHAT_TOOL_SUPPORTS_VISION": "true",
        }
    )
    _patch_env(monkeypatch, values)
    config = chat_config.get_chat_config()

    vision = config.vision_profile
    assert vision is not None
    assert vision.name == "vision"
    assert vision.api_base == "https://vision.example.com/v1"
    assert vision.api_key == "sk-vision"
    assert vision.model == "vision-model"
    assert vision.ready is True
    assert vision.supports_vision is True
    assert vision.supports_tools is True

    tool = config.tool_profile
    assert tool is not None
    assert tool.name == "tool"
    # 只覆盖模型时沿用默认服务商与密钥
    assert tool.api_base == "https://chat.example.com/v1"
    assert tool.api_key == "sk-chat"
    assert tool.model == "tool-model"
    assert tool.ready is True
    assert tool.supports_tools is True
    assert tool.supports_vision is True


def test_profile_different_origin_does_not_inherit_chat_key(monkeypatch, tmp_path):
    values = _base_env(tmp_path)
    values.update(
        {
            "CHAT_VISION_API_BASE": "https://other.example.com/v1",
            "CHAT_VISION_MODEL": "vision-model",
        }
    )
    _patch_env(monkeypatch, values)
    config = chat_config.get_chat_config()
    vision = config.vision_profile
    assert vision is not None
    assert vision.api_key == ""
    assert vision.ready is False

    profile, allow_tools = config.select_profile(has_images=True, has_tools=False)
    assert profile.name == "default"
    assert allow_tools is False


def test_profile_same_origin_inherits_chat_key(monkeypatch, tmp_path):
    values = _base_env(tmp_path)
    values.update(
        {
            "CHAT_VISION_API_BASE": "https://chat.example.com/other",
            "CHAT_VISION_MODEL": "vision-model",
        }
    )
    _patch_env(monkeypatch, values)
    config = chat_config.get_chat_config()
    vision = config.vision_profile
    assert vision is not None
    assert vision.api_key == "sk-chat"
    assert vision.ready is True


def test_select_profile_routes_by_capability(monkeypatch, tmp_path):
    values = _base_env(tmp_path)
    _patch_env(monkeypatch, values)
    config = chat_config.get_chat_config()
    assert config.select_profile(has_images=False, has_tools=False) == (
        config.default_profile,
        False,
    )
    assert config.select_profile(has_images=True, has_tools=False)[0].name == "default"
    assert config.select_profile(has_images=False, has_tools=True)[0].name == "default"

    values.update(
        {
            "CHAT_VISION_API_BASE": "https://vision.example.com/v1",
            "CHAT_VISION_API_KEY": "sk-vision",
            "CHAT_VISION_MODEL": "vision-model",
            "CHAT_TOOL_API_BASE": "https://tool.example.com/v1",
            "CHAT_TOOL_API_KEY": "sk-tool",
            "CHAT_TOOL_MODEL": "tool-model",
        }
    )
    _patch_env(monkeypatch, values)
    config = chat_config.get_chat_config()

    assert config.select_profile(has_images=True, has_tools=False) == (
        config.vision_profile,
        False,
    )
    assert config.select_profile(has_images=False, has_tools=True) == (
        config.tool_profile,
        True,
    )

    # 两个覆盖 profile 都不支持另一项能力时，优先保留图片并关闭工具
    profile, allow_tools = config.select_profile(has_images=True, has_tools=True)
    assert profile.name == "vision"
    assert allow_tools is False

    values["CHAT_VISION_SUPPORTS_TOOLS"] = "true"
    _patch_env(monkeypatch, values)
    config = chat_config.get_chat_config()
    profile, allow_tools = config.select_profile(has_images=True, has_tools=True)
    assert profile.name == "vision"
    assert allow_tools is True

    values["CHAT_VISION_SUPPORTS_TOOLS"] = "false"
    values["CHAT_TOOL_SUPPORTS_VISION"] = "true"
    _patch_env(monkeypatch, values)
    config = chat_config.get_chat_config()
    profile, allow_tools = config.select_profile(has_images=True, has_tools=True)
    assert profile.name == "tool"
    assert allow_tools is True


def test_call_llm_uses_profile_fields(monkeypatch, tmp_path):
    values = _base_env(tmp_path)
    values.update(
        {
            "CHAT_VISION_API_BASE": "https://vision.example.com/v1/",
            "CHAT_VISION_API_KEY": "sk-vision",
            "CHAT_VISION_MODEL": "vision-model",
        }
    )
    _patch_env(monkeypatch, values)
    config = chat_config.get_chat_config()
    profile = config.vision_profile
    assert profile is not None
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
            captured.update(url=url, headers=headers, json=json)
            return FakeResponse()

    monkeypatch.setattr(llm.httpx, "AsyncClient", FakeClient)
    asyncio.run(llm.call_llm(profile, [{"role": "user", "content": "hi"}]))
    assert captured["url"] == "https://vision.example.com/v1/chat/completions"
    assert captured["headers"]["Authorization"] == "Bearer sk-vision"
    assert captured["json"]["model"] == "vision-model"


def test_generate_reply_routes_image_to_vision_profile(monkeypatch, tmp_path):
    values = _base_env(tmp_path)
    values.update(
        {
            "CHAT_VISION_API_BASE": "https://vision.example.com/v1",
            "CHAT_VISION_API_KEY": "sk-vision",
            "CHAT_VISION_MODEL": "vision-model",
        }
    )
    _patch_env(monkeypatch, values)
    config = chat_config.get_chat_config()
    monkeypatch.setattr(llm, "_load_paint_config", lambda: None)
    seen_profiles: list[str] = []

    async def fake_call_llm(profile, _messages, tools=None):
        seen_profiles.append(profile.name)
        return {"role": "assistant", "content": "看到了"}

    monkeypatch.setattr(llm, "call_llm", fake_call_llm)
    result = asyncio.run(
        llm.generate_reply(
            config,
            "group-1",
            "alice",
            "这是什么",
            image_data_urls=["data:image/png;base64,AAA"],
        )
    )
    assert result.text == "看到了"
    assert seen_profiles == ["vision"]


def test_generate_reply_routes_tool_to_tool_profile_and_keeps_it_for_rounds(
    monkeypatch, tmp_path
):
    values = _base_env(tmp_path)
    values.update(
        {
            "CHAT_TOOL_API_BASE": "https://tool.example.com/v1",
            "CHAT_TOOL_API_KEY": "sk-tool",
            "CHAT_TOOL_MODEL": "tool-model",
        }
    )
    _patch_env(monkeypatch, values)
    config = chat_config.get_chat_config()
    monkeypatch.setattr(llm, "_load_paint_config", lambda: object())
    seen_profiles: list[str] = []
    seen_tools: list[bool] = []

    async def fake_call_llm(profile, _messages, tools=None):
        seen_profiles.append(profile.name)
        seen_tools.append(tools is not None)
        if len(seen_profiles) == 1:
            return {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": "generate_image",
                            "arguments": json.dumps({"prompt": "cat"}),
                        },
                    }
                ],
            }
        return {"role": "assistant", "content": "完成"}

    async def fake_execute_tool(_name, _arguments, _user_key, **_kwargs):
        return "ok", None

    monkeypatch.setattr(llm, "call_llm", fake_call_llm)
    monkeypatch.setattr(llm, "_execute_tool", fake_execute_tool)
    result = asyncio.run(llm.generate_reply(config, "group-1", "alice", "画猫"))
    assert result.text == "完成"
    # 工具调用循环内 profile 必须保持一致，不能中途切换服务商
    assert seen_profiles == ["tool", "tool"]
    assert seen_tools == [True, True]


def test_generate_reply_disables_tools_for_image_when_vision_cannot_tools(
    monkeypatch, tmp_path
):
    values = _base_env(tmp_path)
    values.update(
        {
            "CHAT_VISION_API_BASE": "https://vision.example.com/v1",
            "CHAT_VISION_API_KEY": "sk-vision",
            "CHAT_VISION_MODEL": "vision-model",
        }
    )
    _patch_env(monkeypatch, values)
    config = chat_config.get_chat_config()
    monkeypatch.setattr(llm, "_load_paint_config", lambda: object())
    seen: list[tuple[str, bool]] = []

    async def fake_call_llm(profile, _messages, tools=None):
        seen.append((profile.name, tools is not None))
        return {"role": "assistant", "content": "看到了"}

    monkeypatch.setattr(llm, "call_llm", fake_call_llm)
    result = asyncio.run(
        llm.generate_reply(
            config,
            "group-1",
            "alice",
            "画一下这个",
            image_data_urls=["data:image/png;base64,AAA"],
        )
    )
    assert result.text == "看到了"
    assert seen == [("vision", False)]


def test_vision_profile_without_tools_flag_keeps_default_tools_fallback(
    monkeypatch, tmp_path
):
    values = _base_env(tmp_path)
    values.update(
        {
            "CHAT_VISION_API_BASE": "https://vision.example.com/v1",
            "CHAT_VISION_API_KEY": "sk-vision",
            "CHAT_VISION_MODEL": "vision-model",
        }
    )
    _patch_env(monkeypatch, values)
    config = chat_config.get_chat_config()
    # 仅图片：使用视觉 profile；仅工具：无工具覆盖时仍使用默认 profile
    assert config.select_profile(has_images=True, has_tools=False)[0].name == "vision"
    assert config.select_profile(has_images=False, has_tools=True)[0].name == "default"


def test_direct_chat_config_vision_model_inherits_default_credentials():
    config = chat_config.ChatConfig(
        enabled=True,
        wake_at_enabled=True,
        wake_name_enabled=False,
        api_base="https://chat.example.com/v1",
        api_key="sk-chat",
        model="chat-model",
        system_prompt="",
        max_history=12,
        timeout=60.0,
        max_output=2000,
        max_tokens=1024,
        allow_groups=frozenset(),
        db_path=":memory:",
        vision_model="vision-model",
    )
    vision = config.vision_profile
    assert vision is not None
    assert vision.api_base == "https://chat.example.com/v1"
    assert vision.api_key == "sk-chat"
    assert vision.model == "vision-model"
    assert vision.ready is True
