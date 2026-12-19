"""AI 回复 Markdown 转图片测试。"""

from __future__ import annotations

import asyncio

from plugins import playwright_utils
from plugins.chat import markdown_image


def test_markdown_to_html_renders_blocks_and_escapes_html():
    result = markdown_image.markdown_to_html(
        "# 标题\n\n"
        "<script>alert(1)</script>\n\n"
        "- **粗体**\n"
        "- `code`\n\n"
        "```python\nprint(1)\n```\n\n"
        "| A | B |\n"
        "|---|---|\n"
        "| 1 | 2 |\n\n"
        "[ok](https://example.com) [bad](javascript:alert(1))"
    )
    assert "<h1>标题</h1>" in result
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in result
    assert "<script>" not in result
    assert "<strong>粗体</strong>" in result
    assert "<code>code</code>" in result
    assert '<code class="language-python">print(1)</code>' in result
    assert "<table><thead><tr><th>A</th><th>B</th></tr></thead>" in result
    assert "<td>1</td><td>2</td>" in result
    assert 'href="https://example.com"' in result
    assert 'href="javascript:' not in result


def test_render_markdown_image_returns_none_when_playwright_disabled(monkeypatch):
    monkeypatch.setattr(playwright_utils, "is_playwright_enabled", lambda: False)
    assert asyncio.run(markdown_image.render_markdown_image("# 标题")) is None


def test_render_markdown_image_screenshots_and_closes_page(monkeypatch):
    state: dict = {}

    class FakeContext:
        async def close(self):
            state["closed"] = True

    class FakePage:
        def __init__(self):
            self.context = FakeContext()

        async def set_content(self, content, **kwargs):
            state["content"] = content
            state["set_content_kwargs"] = kwargs

        async def evaluate(self, script):
            state["script"] = script
            return 321

        async def set_viewport_size(self, size):
            state["viewport"] = size

        async def screenshot(self, **kwargs):
            state["screenshot_kwargs"] = kwargs
            return b"PNG"

    async def fake_create_page(**kwargs):
        state["create_page_kwargs"] = kwargs
        return FakePage()

    monkeypatch.setattr(playwright_utils, "is_playwright_enabled", lambda: True)
    monkeypatch.setattr(playwright_utils, "create_page", fake_create_page)

    result = asyncio.run(markdown_image.render_markdown_image("**你好**"))
    assert result == b"PNG"
    assert state["closed"] is True
    assert "<strong>你好</strong>" in state["content"]
    assert state["viewport"] == {"width": 760, "height": 321}
    assert state["screenshot_kwargs"]["type"] == "png"
    assert state["create_page_kwargs"]["load_cookie"] is False
