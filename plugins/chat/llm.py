"""
llm.py - OpenAI-compatible 对话调用

负责组装消息、调用 /chat/completions、处理生图工具调用、截断回复，
并在成功后写入会话历史。
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from typing import Any

import httpx

from .config import ChatConfig
from .gate import clean_question
from .store import append_history, load_history

# 单轮对话最多允许的工具调用轮次（之后强制请求最终文本）
_MAX_TOOL_ROUNDS = 2


@dataclass
class ChatResult:
    """一次对话的结果：最终文本 + 附带图片。"""

    text: str
    images: list[bytes] = field(default_factory=list)


def build_messages(
    config: ChatConfig,
    history: list[dict[str, str]],
    user_content: str,
) -> list[dict[str, str]]:
    """组装发送给模型的消息列表。"""
    messages: list[dict[str, str]] = []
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


def _paint_tool_spec() -> dict[str, Any]:
    """AI 对话可用的生图工具定义。"""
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


async def _execute_tool(
    name: str,
    arguments: str,
    user_key: str,
) -> tuple[str, bytes | None]:
    """执行一次工具调用，返回 (给模型的结果文本, 生成的图片二进制或 None)。"""
    if name != "generate_image":
        return f"未知工具：{name}", None

    try:
        args = json.loads(arguments or "{}")
    except json.JSONDecodeError:
        return "工具参数不是合法 JSON", None
    if not isinstance(args, dict):
        return "工具参数必须是 JSON 对象", None

    prompt = args.get("prompt")
    if not isinstance(prompt, str) or not prompt.strip():
        return "缺少 prompt 参数", None
    size = args.get("size")
    if size is not None and not isinstance(size, str):
        size = None

    paint_config = _load_paint_config()
    if paint_config is None:
        return "生图功能未启用或配置不完整", None

    try:
        from plugins.paint.service import PaintError, generate_for_user

        data = await generate_for_user(paint_config, user_key, prompt, size)
    except PaintError as exc:
        return f"生图失败：{exc}", None
    except Exception as exc:  # noqa: BLE001 - 不向模型暴露内部异常细节
        return f"生图失败：{type(exc).__name__}", None

    return (
        "图片已生成并会随本次回复发送。请用简短中文回复用户，不要编造图片链接。",
        data,
    )


async def call_llm(
    config: ChatConfig,
    messages: list[dict[str, Any]],
    *,
    tools: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """调用 OpenAI-compatible /chat/completions 接口，返回 assistant message。"""
    url = config.api_base.rstrip("/") + "/chat/completions"
    headers = {
        "Authorization": f"Bearer {config.api_key}",
        "Content-Type": "application/json",
    }
    payload: dict[str, Any] = {
        "model": config.model,
        "messages": messages,
        "max_tokens": config.max_tokens,
        "stream": False,
    }
    if tools:
        payload["tools"] = tools

    async with httpx.AsyncClient(timeout=httpx.Timeout(config.timeout)) as client:
        response = await client.post(url, headers=headers, json=payload)
        if response.status_code >= 400:
            detail = response.text[:300]
            raise RuntimeError(f"LLM API 返回 {response.status_code}: {detail}")
        data = response.json()

    try:
        message = data["choices"][0]["message"]
    except (KeyError, IndexError, TypeError) as exc:
        raise RuntimeError("LLM API 返回格式异常") from exc
    if not isinstance(message, dict):
        raise RuntimeError("LLM API 返回格式异常")
    return message


async def generate_reply(
    config: ChatConfig,
    session: str,
    speaker: str,
    question: str,
    *,
    user_key: str | None = None,
) -> ChatResult:
    """生成一次回复（支持生图工具调用），并在成功后写入会话历史。"""
    if not config.ready:
        raise RuntimeError("AI 对话配置不完整：请设置 CHAT_API_KEY / CHAT_MODEL / CHAT_API_BASE")

    question = clean_question(question)
    if not question:
        raise ValueError("问题不能为空")

    history = await asyncio.to_thread(
        load_history, config.db_path, session, config.max_history
    )
    user_content = f"{speaker}: {question}" if speaker else question
    messages: list[dict[str, Any]] = build_messages(config, history, user_content)

    paint_config = _load_paint_config()
    tools: list[dict[str, Any]] | None = (
        [_paint_tool_spec()] if paint_config is not None else None
    )
    effective_user_key = user_key or speaker or session
    images: list[bytes] = []
    reply_text = ""

    for round_index in range(_MAX_TOOL_ROUNDS + 1):
        round_tools = tools if round_index < _MAX_TOOL_ROUNDS else None
        message = await call_llm(config, messages, tools=round_tools)
        content = extract_content(message)
        tool_calls = message.get("tool_calls")
        if not isinstance(tool_calls, list) or not tool_calls:
            reply_text = content
            break

        messages.append(
            {
                "role": "assistant",
                "content": content,
                "tool_calls": tool_calls,
            }
        )
        for call in tool_calls:
            if not isinstance(call, dict):
                continue
            call_id = str(call.get("id") or "")
            function = call.get("function") if isinstance(call.get("function"), dict) else {}
            name = str(function.get("name") or "")
            arguments = function.get("arguments") or "{}"
            if not isinstance(arguments, str):
                arguments = json.dumps(arguments, ensure_ascii=False)
            result_text, image_data = await _execute_tool(
                name, arguments, effective_user_key
            )
            if image_data:
                images.append(image_data)
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": result_text,
                }
            )

    if not reply_text:
        reply_text = "图片已生成。" if images else "（没有返回内容）"
    reply_text = truncate_reply(reply_text, config.max_output)

    stored_assistant = reply_text or ("（已生成图片）" if images else "（无回复）")
    await asyncio.to_thread(
        append_history,
        config.db_path,
        session,
        [("user", user_content), ("assistant", stored_assistant)],
    )
    return ChatResult(text=reply_text, images=images)
