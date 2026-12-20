"""files.py - 读取用户发送的文件，以及让 AI 生成文件随回复发送。

- 入站文件：从当前消息 / 引用消息的 ``file`` 段解析元数据，通过平台接口
  获取下载地址，下载到内存并提取文本内容（支持常见文本/代码、DOCX，
  安装 pypdf 后可读取 PDF）。不落盘保存用户文件。
- 出站文件：注册 ``chat_send_file`` 工具，把模型生成的文本文件封装为协议
  中立附件，由聊天处理器统一调用 ``plugins.protocol.send_file`` 上传。
"""

from __future__ import annotations

import asyncio
import base64
import io
import re
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urljoin
from xml.etree import ElementTree as ET

import httpx
from nonebot.log import logger

from plugins.env_utils import get_httpx_proxy
from plugins.net_utils import is_safe_public_url_async
from plugins.protocol import FileAttachment
from plugins.protocol.media import (
    event_segments,
    file_segments,
    is_milky_bot,
    reply_segments,
    segment_parts,
)

from .tools import ToolContext, ToolRegistry, ToolResult

_MAX_FILE_NAME_CHARS = 120
_MAX_REDIRECTS = 4
_MAX_FILE_URL_CHARS = 2048
_RECENT_FILE_LOOKBACK_SECONDS = 5 * 60
_RECENT_FILE_MESSAGE_LIMIT = 20
_INVALID_FILE_NAME_CHARS = re.compile(r'[\x00-\x1f\x7f<>:"/\\|?*]+')
_RECENT_FILE_QUERY_RE = re.compile(
    r"(?:"
    r"(?:这个|那个|刚才|刚刚|刚发|上一条|前面|之前).{0,10}"
    r"(?:文件|附件|文档|压缩包|表格|脚本|代码)"
    r"|(?:文件|附件|文档|压缩包|表格|脚本|代码).{0,10}"
    r"(?:看看|看下|看一下|读一下|读取|打开|分析|解析|总结|概括|检查|翻译|解释|提取|内容|里面|写了什么)"
    r"|(?:看看|看下|看一下|读一下|读取|打开|分析|解析|总结|检查|翻译|解释|提取)"
    r".{0,10}(?:文件|附件|文档|压缩包|表格|脚本|代码)"
    r"|(?:刚才|刚刚|刚|上一条|前面|之前).{0,8}(?:发的|传的)(?:那个|这个)"
    r"|(?:这个|那个)(?:文件|附件|文档)"
    r")",
    re.IGNORECASE,
)
_OUTGOING_EXTENSIONS = frozenset(
    {
        ".txt",
        ".md",
        ".markdown",
        ".py",
        ".pyw",
        ".json",
        ".jsonc",
        ".csv",
        ".tsv",
        ".yaml",
        ".yml",
        ".toml",
        ".ini",
        ".cfg",
        ".conf",
        ".xml",
        ".html",
        ".htm",
        ".css",
        ".scss",
        ".js",
        ".mjs",
        ".cjs",
        ".jsx",
        ".ts",
        ".tsx",
        ".java",
        ".kt",
        ".c",
        ".h",
        ".cc",
        ".cpp",
        ".hpp",
        ".cs",
        ".go",
        ".rs",
        ".rb",
        ".php",
        ".lua",
        ".sql",
        ".sh",
        ".bash",
        ".bat",
        ".cmd",
        ".ps1",
        ".log",
        ".text",
    }
)


@dataclass(frozen=True)
class LoadedFile:
    """一个已下载并尝试解析的用户文件。"""

    name: str
    size: int
    text: str = ""
    error: str = ""


def _display_file_name(value: Any) -> str:
    """把任意来源的文件名清理成适合展示的 basename。"""
    raw = str(value or "").replace("\\", "/").split("/")[-1].strip()
    raw = _INVALID_FILE_NAME_CHARS.sub("", raw).strip(" .")
    if len(raw) > _MAX_FILE_NAME_CHARS:
        suffix = Path(raw).suffix[:16]
        raw = raw[: _MAX_FILE_NAME_CHARS - len(suffix)] + suffix
    return raw or "file"


def _int_value(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    try:
        number = int(value)
    except (TypeError, ValueError):
        return 0
    return max(0, number)


def _http_url(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    value = value.strip()
    if len(value) > _MAX_FILE_URL_CHARS:
        return ""
    if value.startswith(("http://", "https://", "base64://")):
        return value
    return ""


def incoming_file_segments(event: Any) -> list[dict[str, Any]]:
    """提取当前消息及引用消息中的文件段（去重保序）。"""
    result: list[dict[str, Any]] = []
    seen: set[tuple[str, ...]] = set()
    for segment in [
        *file_segments(event_segments(event)),
        *file_segments(reply_segments(event)),
    ]:
        _, data = segment_parts(segment)
        key = tuple(
            str(data.get(field) or "")
            for field in ("file_id", "id", "file", "file_name", "name")
        )
        if key in seen:
            continue
        seen.add(key)
        result.append(segment)
    return result


def _file_meta(segment: Any) -> dict[str, Any]:
    _, data = segment_parts(segment)
    name = ""
    for field in ("file_name", "name", "file"):
        value = data.get(field)
        if isinstance(value, str) and value.strip():
            if not value.strip().startswith(("http://", "https://", "base64://")):
                name = value.strip()
                break
    return {
        "name": _display_file_name(name),
        "size": _int_value(data.get("file_size") or data.get("size")),
        "file_id": str(data.get("file_id") or data.get("id") or ""),
        "file_hash": str(data.get("file_hash") or data.get("hash") or ""),
        "data": data,
    }


def _direct_file_urls(data: dict[str, Any]) -> list[str]:
    urls: list[str] = []
    for field in (
        "temp_url",
        "url",
        "download_url",
        "download_uri",
        "uri",
        "file",
    ):
        url = _http_url(data.get(field))
        if url and url not in urls:
            urls.append(url)
    return urls


def _platform_source(value: Any) -> str:
    """把平台接口返回值转成下载源：HTTP(S) / base64 / 平台本地路径。"""
    if not isinstance(value, str):
        return ""
    raw = value.strip()
    if not raw:
        return ""
    url = _http_url(raw)
    if url:
        return url
    # NapCat 的 get_file 在没有直链时会返回本地文件路径；只接受平台接口
    # 返回的绝对路径，不接受消息段里用户可控的 path 字段。
    if len(raw) <= _MAX_FILE_URL_CHARS and Path(raw).is_absolute():
        return raw
    return ""


def _urls_from_result(value: Any) -> list[str]:
    urls: list[str] = []
    candidates: list[Any] = []
    if isinstance(value, str):
        candidates.append(value)
    elif isinstance(value, dict):
        for field in (
            "url",
            "file",
            "path",
            "download_url",
            "download_uri",
            "temp_url",
        ):
            candidates.append(value.get(field))
        if isinstance(value.get("base64"), str) and value["base64"]:
            candidates.append("base64://" + value["base64"])
    else:
        for attr in ("url", "file", "path", "download_url", "download_uri", "temp_url"):
            candidates.append(getattr(value, attr, None))
        raw_base64 = getattr(value, "base64", None)
        if isinstance(raw_base64, str) and raw_base64:
            candidates.append("base64://" + raw_base64)
    for candidate in candidates:
        url = _platform_source(candidate)
        if url and url not in urls:
            urls.append(url)
    return urls


async def _onebot_call(bot: Any, api: str, **data: Any) -> Any:
    call_api = getattr(bot, "call_api", None)
    if callable(call_api):
        return await call_api(api, **data)
    method = getattr(bot, api, None)
    if callable(method):
        return await method(**data)
    raise RuntimeError(f"Bot 不支持 {api}")


async def resolve_file_download_sources(
    bot: Any,
    chat: Any,
    segment: Any,
) -> list[str]:
    """返回一个文件段的可下载地址列表（消息段直链 + 平台接口回退）。"""
    meta = _file_meta(segment)
    data = meta["data"]
    urls = _direct_file_urls(data)
    if bot is None:
        return urls

    file_id = meta["file_id"]
    group_id = int(getattr(chat, "peer_id", 0) or 0)
    scene = str(getattr(chat, "scene", "") or "")

    if is_milky_bot(bot):
        if file_id and scene == "group":
            getter = getattr(bot, "get_group_file_download_url", None)
            if callable(getter):
                try:
                    result = await getter(group_id=group_id, file_id=file_id)
                    for url in _urls_from_result(result):
                        if url not in urls:
                            urls.append(url)
                except Exception as exc:  # noqa: BLE001 - 回退其他方式
                    logger.warning(
                        "获取 Milky 群文件下载链接失败 file_id={}: {}: {}",
                        file_id,
                        type(exc).__name__,
                        exc,
                    )
        elif file_id and meta["file_hash"]:
            getter = getattr(bot, "get_private_file_download_url", None)
            if callable(getter):
                try:
                    result = await getter(
                        user_id=group_id,
                        file_id=file_id,
                        file_hash=meta["file_hash"],
                        is_self_send=False,
                    )
                    for url in _urls_from_result(result):
                        if url not in urls:
                            urls.append(url)
                except Exception as exc:  # noqa: BLE001 - 回退其他方式
                    logger.warning(
                        "获取 Milky 私聊文件下载链接失败 file_id={}: {}: {}",
                        file_id,
                        type(exc).__name__,
                        exc,
                    )
        return urls

    # OneBot V11：不同实现提供 get_file / get_group_file_url / get_private_file_url。
    file_value = data.get("file")
    file_ref = file_id or (
        file_value.strip()
        if isinstance(file_value, str)
        and file_value.strip()
        and not file_value.strip().startswith(("http://", "https://", "base64://"))
        else ""
    )
    attempts: list[tuple[str, dict[str, Any]]] = []
    if file_id:
        attempts.append(("get_file", {"file_id": file_id}))
    elif file_ref:
        attempts.append(("get_file", {"file": file_ref}))
    if scene == "group" and group_id and file_id:
        # 标准 OneBot 使用 group_id；NapCat 文档为 group，两种都尝试。
        attempts.append(
            ("get_group_file_url", {"group_id": group_id, "file_id": file_id})
        )
        attempts.append(
            ("get_group_file_url", {"group": str(group_id), "file_id": file_id})
        )
    if scene == "private" and file_id:
        attempts.append(("get_private_file_url", {"file_id": file_id}))
    for api, kwargs in attempts:
        try:
            result = await _onebot_call(bot, api, **kwargs)
        except Exception as exc:  # noqa: BLE001 - 尝试下一个平台接口
            logger.debug(
                "OneBot 获取文件链接接口不可用 api={} file_id={}: {}: {}",
                api,
                file_id,
                type(exc).__name__,
                exc,
            )
            continue
        for url in _urls_from_result(result):
            if url not in urls:
                urls.append(url)
        if urls:
            break
    return urls


def _client_kwargs(timeout: float) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "timeout": timeout,
        "follow_redirects": False,
    }
    proxy = get_httpx_proxy()
    if proxy:
        kwargs["proxy"] = proxy
        kwargs["verify"] = False
    return kwargs


async def _fetch_file_bytes(url: str, *, max_bytes: int, timeout: float) -> bytes | None:
    if url.startswith("base64://"):
        try:
            data = base64.b64decode(url[len("base64://") :], validate=True)
        except Exception:  # noqa: BLE001 - 非法 base64 按下载失败处理
            return None
        return data if 0 < len(data) <= max_bytes else None
    if not url.startswith(("http://", "https://")):
        # 仅平台 get_file 接口返回的本地路径会走到这里。
        path = Path(url)
        if not path.is_absolute() or not path.is_file():
            return None
        try:
            if path.stat().st_size > max_bytes:
                return None
            data = await asyncio.to_thread(path.read_bytes)
        except OSError:
            return None
        return data if 0 < len(data) <= max_bytes else None

    current_url = url
    try:
        async with httpx.AsyncClient(**_client_kwargs(timeout)) as client:
            for _ in range(_MAX_REDIRECTS + 1):
                if not await is_safe_public_url_async(current_url):
                    logger.warning("跳过不安全的文件地址")
                    return None
                async with client.stream("GET", current_url) as response:
                    status = response.status_code
                    if status in (301, 302, 303, 307, 308):
                        location = response.headers.get("location")
                        if not location:
                            return None
                        next_url = urljoin(current_url, location.strip())
                        if next_url == current_url:
                            return None
                        current_url = next_url
                        continue
                    if not 200 <= status < 300:
                        return None
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in response.aiter_bytes():
                        total += len(chunk)
                        if total > max_bytes:
                            return None
                        chunks.append(chunk)
                data = b"".join(chunks)
                return data or None
    except Exception as exc:  # noqa: BLE001 - 单个文件下载失败不影响整轮回复
        logger.warning("下载用户文件失败: {}: {}", type(exc).__name__, exc)
        return None
    return None


def _decode_text(data: bytes) -> str:
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        try:
            return data.decode("utf-16")
        except UnicodeDecodeError:
            pass
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            text = data.decode(encoding)
        except UnicodeDecodeError:
            continue
        if "\x00" not in text[:4096]:
            return text
    raise UnicodeDecodeError("utf-8", data, 0, len(data), "无法识别文本编码")


def _extract_docx(data: bytes) -> str:
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        xml = archive.read("word/document.xml")
    root = ET.fromstring(xml)
    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    paragraphs: list[str] = []
    for paragraph in root.iter(f"{ns}p"):
        parts: list[str] = []
        for node in paragraph.iter():
            if node.tag == f"{ns}t":
                parts.append(node.text or "")
            elif node.tag == f"{ns}tab":
                parts.append("\t")
            elif node.tag == f"{ns}br":
                parts.append("\n")
        paragraphs.append("".join(parts))
    return "\n".join(paragraphs).strip()


def _extract_pdf(data: bytes) -> tuple[str, str]:
    try:
        from pypdf import PdfReader  # type: ignore[import-not-found]
    except ImportError:
        return "", "暂不支持读取 PDF（服务器未安装 pypdf）"
    try:
        reader = PdfReader(io.BytesIO(data))
        pages = [(page.extract_text() or "").strip() for page in reader.pages]
    except Exception as exc:  # noqa: BLE001 - 解析失败反馈给模型
        return "", f"PDF 解析失败（{type(exc).__name__}）"
    text = "\n\n".join(page for page in pages if page).strip()
    return (text, "") if text else ("", "PDF 中没有可提取的文字")


def extract_text_from_file(name: str, data: bytes) -> tuple[str, str]:
    """把文件字节解析为文本；返回 ``(text, error)``。"""
    lower = name.lower()
    if data.startswith(b"%PDF-") or lower.endswith(".pdf"):
        return _extract_pdf(data)
    if lower.endswith(".docx"):
        try:
            text = _extract_docx(data)
        except Exception as exc:  # noqa: BLE001 - 损坏的 DOCX 不阻断对话
            return "", f"DOCX 解析失败（{type(exc).__name__}）"
        return (text, "") if text else ("", "DOCX 中没有可提取的文字")
    if b"\x00" in data[:4096]:
        return "", "二进制文件暂不支持读取"
    try:
        return _decode_text(data), ""
    except UnicodeDecodeError:
        return "", "无法识别为文本文件（可能为二进制或不支持的编码）"


def recent_file_query(text: str) -> bool:
    """判断无文件消息是否像是在追问最近发送的文件。"""
    cleaned = (text or "").strip()
    return bool(cleaned and _RECENT_FILE_QUERY_RE.search(cleaned))


async def _load_segments_files(
    bot: Any,
    chat: Any,
    segments: list[Any],
    *,
    max_files: int,
    max_bytes: int,
    max_chars: int,
    timeout: float,
) -> tuple[str, str]:
    files = file_segments(segments)
    if not files:
        return "", ""

    selected = files[: max(1, max_files)]
    loaded: list[LoadedFile] = []
    for segment in selected:
        meta = _file_meta(segment)
        name = meta["name"]
        size = meta["size"]
        if size and size > max_bytes:
            loaded.append(
                LoadedFile(
                    name,
                    size,
                    error=f"文件超过大小限制（上限 {max_bytes} 字节）",
                )
            )
            continue
        try:
            sources = await resolve_file_download_sources(bot, chat, segment)
        except Exception as exc:  # noqa: BLE001 - 单文件解析失败不影响其他文件
            logger.warning(
                "解析文件下载地址失败 name={}: {}: {}",
                name,
                type(exc).__name__,
                exc,
            )
            sources = []
        data: bytes | None = None
        for source in sources:
            data = await _fetch_file_bytes(
                source, max_bytes=max_bytes, timeout=timeout
            )
            if data is not None:
                break
        if data is None:
            loaded.append(
                LoadedFile(name, size, error="文件下载失败或链接已失效")
            )
            continue
        text, error = extract_text_from_file(name, data)
        loaded.append(LoadedFile(name, len(data), text=text, error=error))

    context = format_file_context(loaded, max_chars=max_chars)
    names = "、".join(item.name for item in loaded)
    if len(files) > len(selected):
        names += " 等"
    summary = f"[附带 {len(loaded)} 个文件: {names}]"
    return context, summary


async def load_incoming_files(
    bot: Any,
    event: Any,
    chat: Any,
    *,
    max_files: int = 2,
    max_bytes: int = 2 * 1024 * 1024,
    max_chars: int = 12000,
    timeout: float = 15.0,
) -> tuple[str, str]:
    """读取当前/引用消息中的文件，返回 (模型上下文, 历史摘要)。"""
    return await _load_segments_files(
        bot,
        chat,
        incoming_file_segments(event),
        max_files=max_files,
        max_bytes=max_bytes,
        max_chars=max_chars,
        timeout=timeout,
    )


async def load_recent_file_contexts(
    bot: Any,
    *,
    chat: Any,
    chat_id: str,
    user_id: int,
    question: str,
    before_time: float | None = None,
    max_files: int = 2,
    max_bytes: int = 2 * 1024 * 1024,
    max_chars: int = 12000,
    timeout: float = 15.0,
) -> tuple[str, str]:
    """未携带文件时，从归档找回同一发送者近期发送的文件。"""
    if not recent_file_query(question):
        return "", ""
    try:
        from plugins.message_archive import get_archive_config
        from plugins.message_archive.store import find_recent_file_message
    except Exception:  # noqa: BLE001 - 归档模块缺失时跳过
        return "", ""
    config = get_archive_config()
    if not config.enabled:
        logger.info(
            "近期文件追问未处理：消息归档未启用 (chat_id={}, user_id={})",
            chat_id,
            user_id,
        )
        return "", ""
    cutoff = time.time() + 1.0 if before_time is None else float(before_time)
    try:
        row = await asyncio.to_thread(
            find_recent_file_message,
            config.db_path,
            chat_id,
            user_id=int(user_id),
            before_time=cutoff,
            after_time=cutoff - _RECENT_FILE_LOOKBACK_SECONDS,
            limit=_RECENT_FILE_MESSAGE_LIMIT,
        )
    except Exception as exc:  # noqa: BLE001 - 查询失败不影响当前回复
        logger.warning("查找近期文件消息失败: {}: {}", type(exc).__name__, exc)
        return "", ""
    if not row:
        logger.info(
            "未找到近期文件归档消息 (chat_id={}, user_id={}, window={}s)",
            chat_id,
            user_id,
            _RECENT_FILE_LOOKBACK_SECONDS,
        )
        return "", ""
    context, summary = await _load_segments_files(
        bot,
        chat,
        list(row.get("segments") or []),
        max_files=max_files,
        max_bytes=max_bytes,
        max_chars=max_chars,
        timeout=timeout,
    )
    if not context:
        return "", ""
    message_id = row.get("message_id")
    note = (
        f"[文件来自用户刚才发送的历史消息 #{message_id}]"
        if message_id is not None
        else "[文件来自用户刚才发送的历史消息]"
    )
    return f"{note}\n{context}", summary


def format_file_context(files: list[LoadedFile], *, max_chars: int = 12000) -> str:
    """把已解析文件格式化为模型可读文本，并限制总字符数。"""
    if not files:
        return ""
    remaining = max(1, int(max_chars))
    blocks: list[str] = []
    for index, item in enumerate(files, start=1):
        header = f"[文件 {index}: {item.name}（{item.size} 字节）]"
        if item.error:
            blocks.append(f"{header}\n无法读取：{item.error}\n[文件 {index} 结束]")
            continue
        if remaining <= 0:
            blocks.append(
                f"{header}\n（已达到总字符数上限 {max_chars}，未包含该文件内容）\n"
                f"[文件 {index} 结束]"
            )
            continue
        text = item.text
        truncated = len(text) > remaining
        body = text[:remaining]
        remaining -= len(body)
        if truncated:
            body += f"\n…（文件内容已截断，单轮最多读取 {max_chars} 字符）"
        blocks.append(f"{header}\n{body}\n[文件 {index} 结束]")
    return "\n\n".join(blocks)


def sanitize_outgoing_file_name(raw: Any) -> str:
    """清理 AI 生成文件的名称；只允许常见文本文件扩展名。"""
    value = str(raw or "").strip()
    if not value:
        raise ValueError("缺少 file_name 参数")
    name = _display_file_name(value)
    if "." not in name:
        name += ".txt"
    suffix = Path(name).suffix.lower()
    if suffix not in _OUTGOING_EXTENSIONS:
        raise ValueError(
            f"不支持发送 {suffix or '无扩展名'} 文件，仅支持常见文本/代码文件"
        )
    if len(name.encode("utf-8")) > 200:
        raise ValueError("文件名过长")
    return name


async def _send_file_handler(
    args: dict[str, Any], context: ToolContext
) -> ToolResult:
    raw_name = args.get("file_name")
    content = args.get("content")
    if not isinstance(raw_name, str) or not raw_name.strip():
        return ToolResult("缺少 file_name 参数")
    if not isinstance(content, str) or not content:
        return ToolResult("缺少 content 参数")
    try:
        name = sanitize_outgoing_file_name(raw_name)
    except ValueError as exc:
        return ToolResult(str(exc))

    data = content.encode("utf-8")
    max_bytes = 256 * 1024
    if context.config is not None:
        max_bytes = int(
            getattr(context.config, "file_send_max_bytes", max_bytes) or max_bytes
        )
    if len(data) > max_bytes:
        return ToolResult(
            f"文件内容过大（{len(data)} 字节），单文件上限为 {max_bytes} 字节"
        )
    return ToolResult(
        "文件已创建，将随本次回复发送给用户。请简短回复用户，不要重复粘贴文件全文。",
        files=[FileAttachment(name=name, data=data)],
    )


def register_file_tools(registry: ToolRegistry, config: Any) -> None:
    """向工具注册表注册 AI 生成并发送文件的工具。"""
    if config is None or not getattr(config, "file_send_enabled", False):
        return
    registry.register(
        "chat_send_file",
        (
            "创建一个文本文件（如 .py 脚本、.txt、.md、.json 等）并作为 QQ 文件"
            "发送到当前聊天。用户要求写代码/脚本并把文件发给他、导出文本或内容较长"
            "适合文件发送时调用。只能发送文本内容，不能发送图片或二进制文件。"
        ),
        {
            "type": "object",
            "properties": {
                "file_name": {
                    "type": "string",
                    "description": "文件名，包含扩展名，例如 hello.py、notes.md",
                },
                "content": {
                    "type": "string",
                    "description": "文件的完整文本内容",
                },
            },
            "required": ["file_name", "content"],
        },
        _send_file_handler,
    )
