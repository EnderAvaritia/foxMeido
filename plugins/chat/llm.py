"""
llm.py - OpenAI-compatible 对话调用

负责组装消息、调用 /chat/completions、截断回复，并在成功后写入会话历史。
"""

from __future__ import annotations

import asyncio
from typing import Any

import httpx

from .config import ChatConfig
from .gate import clean_question
from .store import append_history, load_history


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


def _extract_content(data: Any) -> str:
    """从 OpenAI-compatible 响应中提取文本。"""
    try:
        content = data["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError) as exc:
        raise RuntimeError("LLM API 返回格式异常") from exc

    if isinstance(content, list):
        content = "".join(
            str(part.get("text", "")) for part in content if isinstance(part, dict)
        )
    return str(content or "").strip()


async def call_llm(config: ChatConfig, messages: list[dict[str, str]]) -> str:
    """调用 OpenAI-compatible /chat/completions 接口。"""
    url = config.api_base.rstrip("/") + "/chat/completions"
    headers = {
        "Authorization": f"Bearer {config.api_key}",
        "Content-Type": "application/json",
    }
    payload = {
        "model": config.model,
        "messages": messages,
        "max_tokens": config.max_tokens,
        "stream": False,
    }

    async with httpx.AsyncClient(timeout=httpx.Timeout(config.timeout)) as client:
        response = await client.post(url, headers=headers, json=payload)
        if response.status_code >= 400:
            detail = response.text[:300]
            raise RuntimeError(f"LLM API 返回 {response.status_code}: {detail}")
        data = response.json()

    content = _extract_content(data)
    if not content:
        raise RuntimeError("LLM 返回了空回复")
    return content


async def generate_reply(
    config: ChatConfig,
    session: str,
    speaker: str,
    question: str,
) -> str:
    """生成一次回复，并在成功后写入会话历史。"""
    if not config.ready:
        raise RuntimeError("AI 对话配置不完整：请设置 CHAT_API_KEY / CHAT_MODEL / CHAT_API_BASE")

    question = clean_question(question)
    if not question:
        raise ValueError("问题不能为空")

    history = await asyncio.to_thread(
        load_history, config.db_path, session, config.max_history
    )
    user_content = f"{speaker}: {question}" if speaker else question
    messages = build_messages(config, history, user_content)

    reply = truncate_reply(await call_llm(config, messages), config.max_output)
    await asyncio.to_thread(
        append_history,
        config.db_path,
        session,
        [("user", user_content), ("assistant", reply)],
    )
    return reply
