"""
llm.py - OpenAI-compatible 对话调用

负责组装消息、调用 /chat/completions、通过工具注册表执行工具调用、
截断回复，并在成功后写入会话历史。
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any

import httpx
from nonebot.log import logger

from plugins.env_utils import get_httpx_proxy
from plugins.protocol import FileAttachment

from .config import ChatConfig, LLMProfile
from .context import build_user_content
from .gate import clean_question
from .store import append_history, load_history
from .tools import ToolContext, ToolRegistry, ToolResult

# 单轮工具调用硬上限（配置缺失时的兜底）
_DEFAULT_MAX_TOOL_ROUNDS = 2
_DEFAULT_MAX_TOOL_CALLS = 4

# 瞬时错误自动重试：基础退避秒数（每次重试翻倍）
_RETRY_BACKOFF_SECONDS = 1.0
# 可重试的 HTTP 状态码：请求超时/限流/网关及 Cloudflare 5xx（如 522）
_RETRYABLE_STATUS_CODES = frozenset(
    {408, 429, 500, 502, 503, 504, 520, 521, 522, 523, 524, 525, 526, 527}
)


@dataclass
class ChatResult:
    """一次对话的结果：最终文本 + 附带图片 + 附带文件。"""

    text: str
    images: list[bytes] = field(default_factory=list)
    files: list[FileAttachment] = field(default_factory=list)


def build_messages(
    config: ChatConfig,
    history: list[dict[str, Any]],
    user_content: str | list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """组装发送给模型的消息列表。"""
    messages: list[dict[str, Any]] = []
    if config.system_prompt:
        messages.append({"role": "system", "content": config.system_prompt})
    messages.extend(history)
    messages.append({"role": "user", "content": user_content})
    return messages


def truncate_reply(reply: str, max_output: int) -> str:
    """按配置截断过长回复。"""
    if max_output > 0 and len(reply) > max_output:
        return reply[:max_output].rstrip() + "…"
    return reply


def extract_content(message: dict[str, Any]) -> str:
    """从 OpenAI-compatible message 中提取文本。"""
    content = message.get("content")
    if isinstance(content, list):
        content = "".join(
            str(part.get("text", "")) for part in content if isinstance(part, dict)
        )
    return str(content or "").strip()


def _load_paint_config() -> Any | None:
    """生图功能启用且配置完整时返回配置，否则返回 None。"""
    try:
        from plugins.paint.config import get_paint_config

        config = get_paint_config()
        return config if config.enabled and config.ready else None
    except Exception:  # noqa: BLE001 - 生图模块缺失或配置异常不影响普通对话
        return None


def _archive_tools_available() -> bool:
    """消息归档已启用时，AI 对话才暴露归档查询工具。"""
    try:
        from plugins.message_archive import get_archive_config

        return bool(get_archive_config().enabled)
    except Exception:  # noqa: BLE001 - 归档模块缺失或配置异常不影响普通对话
        return False


def _paint_tool_spec() -> dict[str, Any]:
    """AI 对话可用的生图工具定义（兼容旧调用）。"""
    return {
        "type": "function",
        "function": {
            "name": "generate_image",
            "description": (
                "根据提示词生成图片，并随本次回复直接发送到当前聊天。"
                "仅在用户明确要求画图、生图、配图时调用。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "prompt": {
                        "type": "string",
                        "description": "详细的图片生成提示词",
                    },
                    "size": {
                        "type": "string",
                        "description": "可选图片尺寸，格式 宽x高，例如 1024x1024",
                    },
                },
                "required": ["prompt"],
            },
        },
    }


async def _paint_handler(args: dict[str, Any], context: ToolContext) -> ToolResult:
    """执行生图工具调用。"""
    prompt = args.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return ToolResult("缺少 prompt 参数")
    size = args.get("size")
    if size is not None and not isinstance(size, str):
        size = None

    paint_config = _load_paint_config()
    if paint_config is None:
        return ToolResult("生图功能未启用或配置不完整")

    try:
        from plugins.paint.service import PaintError, generate_for_user

        data = await generate_for_user(paint_config, context.user_key, prompt, size)
    except PaintError as exc:
        return ToolResult(f"生图失败：{exc}")
    except Exception as exc:  # noqa: BLE001 - 不向模型暴露内部异常细节
        return ToolResult(f"生图失败：{type(exc).__name__}")

    return ToolResult(
        "图片已生成并会随本次回复发送。请用简短中文回复用户，不要编造图片链接。",
        [data],
    )


def build_tool_registry(
    user_key: str,
    *,
    session: str = "",
    config: ChatConfig | None = None,
    intent_text: str | None = None,
) -> ToolRegistry:
    """构建本次对话可用的工具注册表。

    ``intent_text`` 为 None 时注册全部工具（供工具执行路径使用）；
    传入用户消息文本时，仅按意图暴露需要的 web 工具，避免闲聊轮携带多余 schema。
    """
    timeout = config.tool_timeout_seconds if config is not None else 30.0
    registry = ToolRegistry(default_timeout=timeout)

    if _load_paint_config() is not None:
        spec = _paint_tool_spec()["function"]
        registry.register(
            spec["name"],
            spec["description"],
            spec["parameters"],
            _paint_handler,
        )

    steam_enabled = True if config is None else config.steam_tools_enabled
    if steam_enabled:
        try:
            from plugins.steam_tools import register_steam_tools
        except ImportError:
            register_steam_tools = None  # type: ignore[assignment]
        if register_steam_tools is not None:
            try:
                register_steam_tools(registry)
            except Exception as exc:  # noqa: BLE001 - Steam 工具注册失败不影响对话
                logger.warning("注册 Steam 工具失败: {}: {}", type(exc).__name__, exc)

    archive_enabled = (
        True if config is None else getattr(config, "archive_tools_enabled", True)
    )
    if archive_enabled and _archive_tools_available():
        try:
            from plugins.message_archive.tools import register_archive_tools

            register_archive_tools(registry)
        except Exception as exc:  # noqa: BLE001 - 归档工具注册失败不影响对话
            logger.warning("注册消息归档工具失败: {}: {}", type(exc).__name__, exc)

    try:
        from .files import register_file_tools

        register_file_tools(registry, config)
    except Exception as exc:  # noqa: BLE001 - 文件发送工具注册失败不影响对话
        logger.warning("注册文件发送工具失败: {}: {}", type(exc).__name__, exc)

    web_enabled = True if config is None else getattr(config, "web_tools_enabled", False)
    if web_enabled:
        try:
            from plugins.web.config import get_web_config
            from plugins.web.intent import detect_web_intent
            from plugins.web.tools import register_web_tools

            include_fetch = (
                True if config is None else getattr(config, "web_fetch_enabled", False)
            )
            include_search = (
                True if config is None else getattr(config, "web_search_enabled", False)
            )
            if intent_text is not None:
                intent = detect_web_intent(intent_text)
                include_fetch = include_fetch and intent.fetch
                include_search = include_search and intent.search
            register_web_tools(
                registry,
                config=get_web_config(),
                include_fetch=include_fetch,
                include_search=include_search,
            )
        except Exception as exc:  # noqa: BLE001 - web 工具注册失败不影响对话
            logger.warning("注册 web 工具失败: {}: {}", type(exc).__name__, exc)

    return registry


async def _run_tool(
    name: str,
    arguments: str,
    user_key: str,
    *,
    session: str = "",
    config: ChatConfig | None = None,
    bot: Any | None = None,
) -> ToolResult:
    """执行一次工具调用并返回完整结果。"""
    registry = build_tool_registry(user_key, session=session, config=config)
    return await registry.execute(
        name,
        arguments,
        ToolContext(
            user_key=user_key, session=session, bot=bot, config=config
        ),
    )


class _ToolExecution(tuple):
    """兼容旧 (text, image) 返回值的元组，同时携带模型图片与出站文件。"""

    model_images: list[str]
    files: list[FileAttachment]

    def __new__(
        cls,
        text: str,
        image: bytes | None,
        model_images: list[str] | None = None,
        files: list[FileAttachment] | None = None,
    ) -> "_ToolExecution":
        instance = super().__new__(cls, (text, image))
        instance.model_images = list(model_images or [])
        instance.files = list(files or [])
        return instance


async def _execute_tool(
    name: str,
    arguments: str,
    user_key: str,
    *,
    session: str = "",
    config: ChatConfig | None = None,
    bot: Any | None = None,
) -> tuple[str, bytes | None]:
    """执行一次工具调用，返回 (给模型的结果文本, 生成的图片二进制或 None)。"""
    result = await _run_tool(
        name,
        arguments,
        user_key,
        session=session,
        config=config,
        bot=bot,
    )
    return _ToolExecution(
        result.text,
        result.images[0] if result.images else None,
        result.model_images,
        result.files,
    )


async def call_llm(
    profile: ChatConfig | LLMProfile,
    messages: list[dict[str, Any]],
    *,
    tools: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """调用 OpenAI-compatible /chat/completions 接口，返回 assistant message。

    ``profile`` 可以是 ``LLMProfile``，也兼容直接传入 ``ChatConfig``。
    """
    label = getattr(profile, "name", "default")
    url = profile.api_base.rstrip("/") + "/chat/completions"
    headers = {
        "Authorization": f"Bearer {profile.api_key}",
        "Content-Type": "application/json",
    }
    payload: dict[str, Any] = {
        "model": profile.model,
        "messages": messages,
        "max_tokens": profile.max_tokens,
        "stream": False,
    }
    if tools:
        payload["tools"] = tools

    client_kwargs: dict[str, Any] = {"timeout": httpx.Timeout(profile.timeout)}
    proxy = get_httpx_proxy()
    if proxy:
        client_kwargs["proxy"] = proxy
    max_retries = max(0, int(getattr(profile, "max_retries", 0) or 0))
    async with httpx.AsyncClient(**client_kwargs) as client:
        response = None
        for attempt in range(max_retries + 1):
            try:
                response = await client.post(url, headers=headers, json=payload)
            except httpx.TimeoutException:
                # 读超时重试会成倍拉长等待，直接失败
                raise
            except httpx.TransportError as exc:
                if attempt >= max_retries:
                    raise
                delay = _RETRY_BACKOFF_SECONDS * (2 ** attempt)
                logger.warning(
                    "LLM[{}] 请求异常（第 {}/{} 次），{:.1f}s 后重试: {}: {}",
                    label,
                    attempt + 1,
                    max_retries + 1,
                    delay,
                    type(exc).__name__,
                    exc,
                )
                await asyncio.sleep(delay)
                continue
            if response.status_code < 400:
                break
            if (
                response.status_code not in _RETRYABLE_STATUS_CODES
                or attempt >= max_retries
            ):
                detail = response.text[:300]
                raise RuntimeError(
                    f"LLM[{label}] API 返回 {response.status_code}: {detail}"
                )
            delay = _RETRY_BACKOFF_SECONDS * (2 ** attempt)
            logger.warning(
                "LLM[{}] API 瞬时错误（第 {}/{} 次），{:.1f}s 后重试: HTTP {}: {}",
                label,
                attempt + 1,
                max_retries + 1,
                delay,
                response.status_code,
                response.text[:200],
            )
            await asyncio.sleep(delay)
        if response is None:
            raise RuntimeError(f"LLM[{label}] API 请求失败")
        data = response.json()

    try:
        message = data["choices"][0]["message"]
    except (KeyError, IndexError, TypeError) as exc:
        raise RuntimeError(f"LLM[{label}] API 返回格式异常") from exc
    if not isinstance(message, dict):
        raise RuntimeError(f"LLM[{label}] API 返回格式异常")
    return message


async def generate_reply(
    config: ChatConfig,
    session: str,
    speaker: str,
    question: str,
    *,
    user_key: str | None = None,
    quoted_text: str = "",
    file_context: str = "",
    file_summary: str = "",
    image_data_urls: list[str] | None = None,
    bot: Any | None = None,
) -> ChatResult:
    """生成一次回复（支持引用/图片/文件上下文与工具调用），并写入会话历史。"""
    if not config.ready:
        raise RuntimeError("AI 对话配置不完整：请设置 CHAT_API_KEY / CHAT_MODEL / CHAT_API_BASE")

    question = clean_question(question)
    if not question:
        raise ValueError("问题不能为空")

    try:
        history = await asyncio.to_thread(
            load_history, config.db_path, session, config.max_history
        )
    except Exception as exc:  # noqa: BLE001 - 历史读取失败不应阻断本次回答
        logger.warning("读取对话历史失败，按空历史继续: {}: {}", type(exc).__name__, exc)
        history = []

    user_content, stored_user_content = build_user_content(
        speaker,
        question,
        quoted_text=quoted_text,
        file_context=file_context,
        file_summary=file_summary,
        image_data_urls=image_data_urls,
    )
    messages: list[dict[str, Any]] = build_messages(config, history, user_content)

    effective_user_key = user_key or speaker or session
    intent_text = f"{question}\n{quoted_text}" if quoted_text else question
    registry = build_tool_registry(
        effective_user_key,
        session=session,
        config=config,
        intent_text=intent_text,
    )
    tools = registry.specs() if registry.has_tools() else None

    max_rounds = config.max_tool_rounds
    max_calls = config.max_tool_calls
    has_images = bool(image_data_urls)
    tools_available = bool(tools) and max_rounds > 0
    profile, allow_tools = config.select_profile(
        has_images=has_images,
        has_tools=tools_available,
    )
    if not allow_tools:
        tools = None
    logger.debug(
        "AI profile selected: name={} model={} images={} tools={}",
        profile.name,
        profile.model,
        has_images,
        bool(tools),
    )

    effective_rounds = max_rounds if tools else 0
    total_budget = effective_rounds * max_calls
    total_calls = 0
    images: list[bytes] = []
    files: list[FileAttachment] = []
    reply_text = ""
    inline_images_used = len(image_data_urls or [])

    for round_index in range(effective_rounds + 1):
        round_tools = tools if round_index < effective_rounds else None
        message = await call_llm(profile, messages, tools=round_tools)
        content = extract_content(message)
        tool_calls = message.get("tool_calls")
        if not isinstance(tool_calls, list) or not tool_calls:
            reply_text = content
            break

        # 最后一轮不再执行工具调用，避免无限循环占用预算
        if round_index >= effective_rounds:
            reply_text = content
            break

        messages.append(
            {
                "role": "assistant",
                "content": content,
                "tool_calls": tool_calls,
            }
        )
        round_tool_images: list[tuple[str, list[str]]] = []
        for call_index, call in enumerate(tool_calls):
            if not isinstance(call, dict):
                continue
            call_id = str(call.get("id") or "")
            function = call.get("function") if isinstance(call.get("function"), dict) else {}
            name = str(function.get("name") or "")
            arguments = function.get("arguments") or "{}"
            if not isinstance(arguments, str):
                arguments = json.dumps(arguments, ensure_ascii=False)

            if call_index >= max_calls or total_calls >= total_budget:
                result_text = "超过单轮工具调用上限，已跳过"
                image_data = None
                model_images: list[str] = []
                tool_files: list[FileAttachment] = []
            else:
                total_calls += 1
                try:
                    execution = await _execute_tool(
                        name,
                        arguments,
                        effective_user_key,
                        session=session,
                        config=config,
                        bot=bot,
                    )
                    result_text, image_data = execution
                    model_images = list(
                        getattr(execution, "model_images", []) or []
                    )
                    tool_files = list(getattr(execution, "files", []) or [])
                except Exception as exc:  # noqa: BLE001 - 单次工具异常不影响整轮回复
                    logger.warning(
                        "工具调用异常 name={} error={}: {}",
                        name,
                        type(exc).__name__,
                        exc,
                    )
                    result_text = f"工具执行失败（{type(exc).__name__}）"
                    image_data = None
                    model_images = []
                    tool_files = []

            if image_data:
                images.append(image_data)
            if tool_files:
                files.extend(tool_files)
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": result_text,
                }
            )
            if model_images:
                round_tool_images.append((name, model_images))
        for tool_name, model_images in round_tool_images:
            if not config.vision_enabled:
                continue
            remaining = max(0, config.vision_max_images - inline_images_used)
            if remaining <= 0:
                continue
            selected = model_images[:remaining]
            inline_images_used += len(selected)
            messages.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": f"[工具 {tool_name} 返回的图片，请结合图片回答用户]",
                        },
                        *[
                            {"type": "image_url", "image_url": {"url": url}}
                            for url in selected
                        ],
                    ],
                }
            )

    if not reply_text:
        if images:
            reply_text = "图片已生成。"
        elif files:
            reply_text = "文件已生成，请查收。"
        else:
            reply_text = "（没有返回内容）"
    reply_text = truncate_reply(reply_text, config.max_output)

    if reply_text:
        stored_assistant = reply_text
    elif files:
        stored_assistant = "（已生成文件）"
    elif images:
        stored_assistant = "（已生成图片）"
    else:
        stored_assistant = "（无回复）"
    try:
        await asyncio.to_thread(
            append_history,
            config.db_path,
            session,
            [("user", stored_user_content), ("assistant", stored_assistant)],
        )
    except Exception as exc:  # noqa: BLE001 - 历史写入失败不能丢弃已生成的回复
        logger.warning("保存对话历史失败（不影响本次回复）: {}: {}", type(exc).__name__, exc)

    return ChatResult(text=reply_text, images=images, files=files)
