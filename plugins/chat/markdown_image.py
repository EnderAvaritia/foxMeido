"""markdown_image.py - 将 AI 回复的 Markdown 渲染为 PNG 图片。

仅使用本地 HTML + 现有 Playwright Chromium，不访问外部资源。
生成的 HTML 会先转义原始 HTML，避免模型输出注入标签/脚本。
"""

from __future__ import annotations

import html
import re
from urllib.parse import urlsplit

from nonebot.log import logger

_IMAGE_WIDTH = 760
_MAX_IMAGE_HEIGHT = 6000

_LIST_RE = re.compile(r"^\s*([-*+]|\d+[.)])\s+(.*)$")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
_HR_RE = re.compile(r"^\s*([-*_])(?:\s*\1){2,}\s*$")
_FENCE_RE = re.compile(r"^\s*(```|~~~)\s*([A-Za-z0-9_+.-]*)\s*$")
_INLINE_CODE_RE = re.compile(r"`+([^`]+?)`+")
_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_TABLE_SEP_RE = re.compile(r"^\s*:?-{3,}:?\s*$")


def _escape(text: str) -> str:
    return html.escape(text, quote=True)


def _safe_href(url: str) -> str | None:
    raw = url.strip()
    if raw.startswith("#"):
        return raw
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return None
    if parsed.scheme.lower() in ("http", "https", "mailto"):
        return raw
    return None


def _emphasis(text: str) -> str:
    text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
    text = re.sub(r"__(.+?)__", r"<strong>\1</strong>", text)
    text = re.sub(r"~~(.+?)~~", r"<del>\1</del>", text)
    text = re.sub(
        r"(?<!\*)\*(?!\s)([^*\n]+?)(?<!\s)\*(?!\*)",
        r"<em>\1</em>",
        text,
    )
    text = re.sub(
        r"(?<!_)_(?!\s)([^_\n]+?)(?<!\s)_(?!_)",
        r"<em>\1</em>",
        text,
    )
    return text


def _render_inline(text: str) -> str:
    # 先保护行内代码，再做 HTML 转义、链接和强调格式化。
    tokens: list[str] = []

    def _code_token(match: re.Match[str]) -> str:
        token = f"\x00CODE{len(tokens)}\x00"
        tokens.append(f"<code>{_escape(match.group(1))}</code>")
        return token

    masked = _INLINE_CODE_RE.sub(_code_token, text)
    parts: list[str] = []
    pos = 0
    for match in _LINK_RE.finditer(masked):
        parts.append(_emphasis(_escape(masked[pos : match.start()])))
        label = _emphasis(_escape(match.group(1)))
        href = _safe_href(match.group(2))
        if href is not None:
            parts.append(
                f'<a href="{_escape(href)}" target="_blank" '
                f'rel="noopener noreferrer">{label}</a>'
            )
        else:
            parts.append(label)
        pos = match.end()
    parts.append(_emphasis(_escape(masked[pos:])))
    rendered = "".join(parts)
    for index, value in enumerate(tokens):
        rendered = rendered.replace(f"\x00CODE{index}\x00", value)
    return rendered


def _split_table_row(line: str) -> list[str]:
    value = line.strip()
    if value.startswith("|"):
        value = value[1:]
    if value.endswith("|"):
        value = value[:-1]
    return [cell.strip() for cell in value.split("|")]


def _is_table_separator(line: str) -> bool:
    if "|" not in line:
        return False
    cells = _split_table_row(line)
    return bool(cells) and all(_TABLE_SEP_RE.match(cell) for cell in cells)


def _render_blocks(lines: list[str]) -> str:
    out: list[str] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        stripped = line.strip()
        if not stripped:
            index += 1
            continue

        fence = _FENCE_RE.match(line)
        if fence:
            marker = fence.group(1)
            language = re.sub(r"[^A-Za-z0-9_+.-]", "", fence.group(2))
            index += 1
            code_lines: list[str] = []
            while index < len(lines) and not lines[index].strip().startswith(marker):
                code_lines.append(lines[index])
                index += 1
            if index < len(lines):
                index += 1
            code = _escape("\n".join(code_lines))
            class_attr = f' class="language-{language}"' if language else ""
            out.append(f"<pre><code{class_attr}>{code}</code></pre>")
            continue

        heading = _HEADING_RE.match(line)
        if heading:
            level = len(heading.group(1))
            out.append(f"<h{level}>{_render_inline(heading.group(2).strip())}</h{level}>")
            index += 1
            continue

        if _HR_RE.match(line):
            out.append("<hr>")
            index += 1
            continue

        if line.lstrip().startswith(">"):
            quoted: list[str] = []
            while index < len(lines) and lines[index].lstrip().startswith(">"):
                value = lines[index].lstrip()[1:]
                if value.startswith(" "):
                    value = value[1:]
                quoted.append(value)
                index += 1
            out.append(f"<blockquote>{_render_blocks(quoted)}</blockquote>")
            continue

        if "|" in line and index + 1 < len(lines) and _is_table_separator(lines[index + 1]):
            headers = _split_table_row(line)
            index += 2
            rows: list[list[str]] = []
            while index < len(lines) and "|" in lines[index] and lines[index].strip():
                rows.append(_split_table_row(lines[index]))
                index += 1
            head_cells = "".join(
                f"<th>{_render_inline(cell)}</th>" for cell in headers
            )
            body_rows = []
            for row in rows:
                cells = row + [""] * max(0, len(headers) - len(row))
                body_rows.append(
                    "<tr>"
                    + "".join(
                        f"<td>{_render_inline(cell)}</td>"
                        for cell in cells[: len(headers)]
                    )
                    + "</tr>"
                )
            out.append(
                f"<table><thead><tr>{head_cells}</tr></thead>"
                f"<tbody>{''.join(body_rows)}</tbody></table>"
            )
            continue

        list_match = _LIST_RE.match(line)
        if list_match:
            ordered = list_match.group(1)[0].isdigit()
            tag = "ol" if ordered else "ul"
            items: list[str] = []
            while index < len(lines):
                item = _LIST_RE.match(lines[index])
                if not item or item.group(1)[0].isdigit() != ordered:
                    break
                items.append(f"<li>{_render_inline(item.group(2).strip())}</li>")
                index += 1
            out.append(f"<{tag}>{''.join(items)}</{tag}>")
            continue

        paragraph: list[str] = []
        while index < len(lines):
            current = lines[index]
            if not current.strip():
                break
            if (
                _FENCE_RE.match(current)
                or _HEADING_RE.match(current)
                or _HR_RE.match(current)
                or current.lstrip().startswith(">")
                or _LIST_RE.match(current)
                or (
                    "|" in current
                    and index + 1 < len(lines)
                    and _is_table_separator(lines[index + 1])
                )
            ):
                break
            paragraph.append(_render_inline(current.strip()))
            index += 1
        out.append(f"<p>{'<br>'.join(paragraph)}</p>")
    return "".join(out)


_URL_RE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)


def _strip_code_for_link_check(text: str) -> str:
    """移除代码块和行内代码，避免把代码里的 URL 当成可点击链接。"""
    kept: list[str] = []
    fence_marker: str | None = None
    for line in text.split("\n"):
        fence = _FENCE_RE.match(line)
        if fence_marker is None:
            if fence:
                fence_marker = fence.group(1)
                continue
            kept.append(line)
        elif line.strip().startswith(fence_marker):
            fence_marker = None
    return _INLINE_CODE_RE.sub("", "\n".join(kept))


def _has_link(text: str) -> bool:
    plain = _strip_code_for_link_check(text)
    return bool(_LINK_RE.search(plain) or _URL_RE.search(plain))


def needs_markdown_render(markdown_text: str, *, min_chars: int = 800) -> bool:
    """判断回复是否需要转成图片。

    仅长文（超过 ``min_chars`` 字符）、表格或围栏代码块转图；普通 Markdown
    格式（粗体/标题/列表等）不转图。含链接的回复保留原文文本，避免图片中的
    链接无法点击。
    """
    text = markdown_text.strip()
    if not text:
        return False
    if _has_link(text):
        return False
    if len(text) > min_chars:
        return True
    body = _render_blocks(
        text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    )
    return "<table>" in body or "<pre>" in body


def markdown_to_html(markdown_text: str, *, width: int = _IMAGE_WIDTH) -> str:
    """将 Markdown 转成自包含的安全 HTML 文档。"""
    body = _render_blocks(
        markdown_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    )
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<style>
* {{ box-sizing: border-box; }}
html, body {{ margin: 0; padding: 0; background: #ffffff; }}
body {{
  width: {width}px;
  font-family: "Microsoft YaHei", "PingFang SC", "Noto Sans CJK SC", "Segoe UI", sans-serif;
  color: #1f2328;
  font-size: 16px;
  line-height: 1.65;
}}
.card {{ padding: 20px 24px; overflow-wrap: anywhere; word-break: break-word; }}
h1, h2, h3, h4, h5, h6 {{ margin: 0.85em 0 0.45em; line-height: 1.35; }}
h1 {{ font-size: 26px; }} h2 {{ font-size: 22px; }} h3 {{ font-size: 19px; }}
h4, h5, h6 {{ font-size: 17px; }}
p {{ margin: 0.55em 0; }}
ul, ol {{ margin: 0.55em 0; padding-left: 1.6em; }}
li {{ margin: 0.25em 0; }}
blockquote {{
  margin: 0.7em 0; padding: 0.35em 0.9em;
  border-left: 4px solid #2f81f7; color: #57606a; background: #f6f8fa;
}}
blockquote p {{ margin: 0.35em 0; }}
code {{
  padding: 0.15em 0.35em; border-radius: 4px;
  background: #f0f2f5; font-family: Consolas, "SFMono-Regular", Menlo, monospace;
  font-size: 0.92em;
}}
pre {{
  margin: 0.7em 0; padding: 12px 14px; border-radius: 8px;
  background: #f6f8fa; overflow-x: auto; white-space: pre-wrap;
}}
pre code {{ padding: 0; background: transparent; font-size: 0.9em; }}
table {{ width: 100%; margin: 0.7em 0; border-collapse: collapse; font-size: 0.95em; }}
th, td {{ padding: 6px 10px; border: 1px solid #d0d7de; text-align: left; vertical-align: top; }}
th {{ background: #f6f8fa; }}
a {{ color: #0969da; text-decoration: none; }}
hr {{ border: 0; border-top: 1px solid #d0d7de; margin: 1em 0; }}
</style>
</head>
<body><main class="card">{body}</main></body>
</html>"""


async def render_markdown_image(
    markdown_text: str,
    *,
    width: int = _IMAGE_WIDTH,
    max_height: int = _MAX_IMAGE_HEIGHT,
) -> bytes | None:
    """将 Markdown 渲染为 PNG；Playwright 禁用或渲染失败时返回 None。"""
    if not markdown_text.strip():
        return None
    width = max(320, min(int(width), 1600))
    max_height = max(400, min(int(max_height), 20000))

    try:
        from plugins.playwright_utils import create_page, is_playwright_enabled

        if not is_playwright_enabled():
            return None
        page = await create_page(
            viewport_size={"width": width, "height": 100},
            load_cookie=False,
        )
        if page is None:
            return None
        try:
            await page.set_content(
                markdown_to_html(markdown_text, width=width),
                wait_until="load",
                timeout=10000,
            )
            page_height = await page.evaluate("document.documentElement.scrollHeight")
            target_height = max(1, min(int(page_height or 1), max_height))
            await page.set_viewport_size({"width": width, "height": target_height})
            return await page.screenshot(type="png", timeout=10000)
        except Exception as exc:  # noqa: BLE001 - 渲染失败回退文本
            logger.warning("渲染 Markdown 图片失败: {}: {}", type(exc).__name__, exc)
            return None
        finally:
            try:
                await page.context.close()
            except Exception as exc:  # noqa: BLE001 - 关闭失败不影响消息发送
                logger.debug("关闭 Markdown 渲染页面失败: {}", exc)
    except Exception as exc:  # noqa: BLE001 - 渲染模块异常时回退文本
        logger.warning("Markdown 图片渲染异常: {}: {}", type(exc).__name__, exc)
        return None
