"""
_chat_core.py - 群聊 @ 兜底 AI 对话核心（不注册 NoneBot matcher，便于测试）

配置（.env）：
    CHAT_ENABLED          是否启用（默认 false）
    CHAT_API_BASE         OpenAI-compatible API 地址（默认 https://api.openai.com/v1）
    CHAT_API_KEY          API Key（启用时必填）
    CHAT_MODEL            模型名（默认 gpt-4o-mini）
    CHAT_SYSTEM_PROMPT    系统提示词
    CHAT_MAX_HISTORY      携带的历史消息条数（默认 12）
    CHAT_TIMEOUT          单次请求超时秒数（默认 60）
    CHAT_MAX_OUTPUT       回复最大字符数（默认 2000，<=0 不截断）
    CHAT_MAX_TOKENS       单次回复最大 token 数（默认 1024）
    CHAT_ALLOW_GROUPS     允许的群号，逗号分隔（留空 = 所有群）
    CHAT_DB_PATH          对话历史 SQLite 路径（默认 data/db/chat.db）
"""

from __future__ import annotations

import asyncio
import os
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from typing import Any

import httpx

from plugins.env_utils import _env_bool, _read_dotenv
from plugins.protocol import receive

# 项目根目录：此文件位于 plugins/，往上级 1 层
_PROJECT_ROOT: str = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

DEFAULT_API_BASE = "https://api.openai.com/v1"
DEFAULT_MODEL = "gpt-4o-mini"
DEFAULT_SYSTEM_PROMPT = (
    "你是一个运行在 QQ 群里的 AI 助手。请用简洁、自然的中文回答，直接解决问题；"
    "不确定的内容如实说明，不要编造。"
)

# 单个会话最多保留的历史行数（避免 SQLite 无限增长）
_MAX_STORED_ROWS_PER_SESSION = 200


@dataclass(frozen=True)
class ChatConfig:
    """AI 对话配置快照。"""

    enabled: bool
    api_base: str
    api_key: str
    model: str
    system_prompt: str
    max_history: int
    timeout: float
    max_output: int
    max_tokens: int
    allow_groups: frozenset[int]
    db_path: str

    @property
    def ready(self) -> bool:
        """配置是否完整到可以发起请求。"""
        return bool(self.api_base and self.api_key and self.model)


def _int_env(key: str, default: int, *, minimum: int = 0) -> int:
    """读取整数配置；非法值回退默认值。"""
    raw = _read_dotenv(key)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(value, minimum)


def _float_env(key: str, default: float, *, minimum: float = 0.1) -> float:
    """读取浮点配置；非法值回退默认值。"""
    raw = _read_dotenv(key)
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return max(value, minimum)


def _parse_group_ids(raw: str) -> frozenset[int]:
    """解析逗号/空格分隔的群号列表。"""
    result: set[int] = set()
    for part in re.split(r"[,，\s]+", raw.strip()):
        part = part.strip()
        if part.isdigit():
            result.add(int(part))
    return frozenset(result)


def get_chat_config() -> ChatConfig:
    """每次调用时从环境变量 / .env 读取配置。"""
    db_path = _read_dotenv("CHAT_DB_PATH") or os.path.join("data", "db", "chat.db")
    if not os.path.isabs(db_path):
        db_path = os.path.join(_PROJECT_ROOT, db_path)

    return ChatConfig(
        enabled=_env_bool("CHAT_ENABLED", "false"),
        api_base=(_read_dotenv("CHAT_API_BASE") or DEFAULT_API_BASE).strip(),
        api_key=_read_dotenv("CHAT_API_KEY").strip(),
        model=(_read_dotenv("CHAT_MODEL") or DEFAULT_MODEL).strip(),
        system_prompt=_read_dotenv("CHAT_SYSTEM_PROMPT") or DEFAULT_SYSTEM_PROMPT,
        max_history=_int_env("CHAT_MAX_HISTORY", 12),
        timeout=_float_env("CHAT_TIMEOUT", 60.0),
        max_output=_int_env("CHAT_MAX_OUTPUT", 2000),
        max_tokens=_int_env("CHAT_MAX_TOKENS", 1024, minimum=1),
        allow_groups=_parse_group_ids(_read_dotenv("CHAT_ALLOW_GROUPS")),
        db_path=db_path,
    )


def clean_question(raw: str) -> str:
    """清理用户问题文本（去掉首尾空白）。"""
    return (raw or "").strip()


def eligible_for_chat(event: Any, config: ChatConfig) -> bool:
    """判断事件是否应进入 AI 对话：群聊 + @机器人 + 有文本 + 已启用且在允许名单内。"""
    if not config.enabled:
        return False

    received = receive(event)
    if received is None or not received.is_group:
        return False

    is_tome = getattr(event, "is_tome", None)
    if not callable(is_tome) or not is_tome():
        return False

    if config.allow_groups and received.group_id not in config.allow_groups:
        return False

    return bool(clean_question(received.text))


def _connection(db_path: str) -> sqlite3.Connection:
    """打开（并初始化）对话历史数据库。"""
    parent = os.path.dirname(db_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(db_path, timeout=5)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS chat_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            created_at REAL NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_chat_messages_session "
        "ON chat_messages(session, id)"
    )
    return conn


def load_history(db_path: str, session: str, limit: int) -> list[dict[str, str]]:
    """读取会话最近 limit 条历史消息（按时间正序返回）。"""
    if limit <= 0:
        return []
    with closing(_connection(db_path)) as conn:
        rows = conn.execute(
            """
            SELECT role, content FROM (
                SELECT id, role, content FROM chat_messages
                WHERE session = ?
                ORDER BY id DESC
                LIMIT ?
            ) ORDER BY id ASC
            """,
            (session, limit),
        ).fetchall()
    return [{"role": role, "content": content} for role, content in rows]


def append_history(db_path: str, session: str, entries: list[tuple[str, str]]) -> None:
    """追加一轮消息，并裁剪超出上限的旧记录。"""
    if not entries:
        return
    with closing(_connection(db_path)) as conn:
        conn.executemany(
            "INSERT INTO chat_messages (session, role, content, created_at) "
            "VALUES (?, ?, ?, strftime('%s', 'now'))",
            [(session, role, content) for role, content in entries],
        )
        conn.execute(
            """
            DELETE FROM chat_messages
            WHERE session = ? AND id NOT IN (
                SELECT id FROM chat_messages
                WHERE session = ?
                ORDER BY id DESC
                LIMIT ?
            )
            """,
            (session, session, _MAX_STORED_ROWS_PER_SESSION),
        )
        conn.commit()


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
