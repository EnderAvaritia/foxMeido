"""富文本（Markdown）入站提取与出站导出测试。"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from nonebot.adapters.milky.message import Message as MilkyMessage

from plugins import env_utils
from plugins.chat import config as chat_config
from plugins.chat import context
from plugins.protocol import export, markdown, plaintext, plaintext_of


def test_plaintext_combines_text_and_markdown_segments():
    message = [
        {"type": "text", "data": {"text": "请总结："}},
        {"type": "markdown", "data": {"content": "# 标题\n- 第一项"}},
    ]
    event = SimpleNamespace(
        get_plaintext=lambda: "请总结：",
        get_message=lambda: message,
    )
    assert plaintext(event) == "请总结：# 标题\n- 第一项"


def test_plaintext_markdown_object_segments():
    segments = [
        SimpleNamespace(type="markdown", data={"content": "**粗体**"}),
        SimpleNamespace(type="text", data={"text": " 结尾"}),
    ]
    event = SimpleNamespace(message=segments)
    assert plaintext(event) == "**粗体** 结尾"


def test_plaintext_without_markdown_keeps_adapter_result():
    event = SimpleNamespace(
        get_plaintext=lambda: "普通文本",
        get_message=lambda: [{"type": "text", "data": {"text": "普通文本"}}],
    )
    assert plaintext(event) == "普通文本"


def test_quoted_markdown_segment_is_extracted():
    reply = SimpleNamespace(
        message=[
            SimpleNamespace(type="markdown", data={"content": "# 引用标题"}),
        ],
        sender=SimpleNamespace(nickname="Bob", card=""),
    )
    event = SimpleNamespace(reply=reply, original_message=[])
    assert context.extract_quoted_text(event) == "Bob: # 引用标题"


def test_markdown_exports_native_milky_segment():
    exported = asyncio.run(export(markdown("# 标题\n正文"), adapter="Milky"))
    assert isinstance(exported, MilkyMessage)
    assert exported[0].type == "markdown"
    assert exported[0].data == {"content": "# 标题\n正文"}
    assert plaintext_of(markdown("**降级**")) == "**降级**"


def test_markdown_falls_back_to_plain_text_on_other_adapters():
    exported = asyncio.run(export(markdown("**粗体**"), adapter="OneBot V11"))
    assert exported == "**粗体**"


def test_chat_config_markdown_flag(monkeypatch, tmp_path):
    values = {"CHAT_DB_PATH": str(tmp_path / "chat.db")}
    monkeypatch.setattr(env_utils, "_read_dotenv", lambda key: values.get(key, ""))
    monkeypatch.setattr(chat_config, "_read_dotenv", lambda key: values.get(key, ""))
    assert chat_config.get_chat_config().markdown_enabled is False
    assert chat_config.get_chat_config().markdown_image_enabled is False

    values["CHAT_MARKDOWN_ENABLED"] = "true"
    values["CHAT_MARKDOWN_IMAGE_ENABLED"] = "true"
    config = chat_config.get_chat_config()
    assert config.markdown_enabled is True
    assert config.markdown_image_enabled is True
