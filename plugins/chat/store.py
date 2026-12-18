"""
store.py - AI 对话历史存储

独立 SQLite 文件（默认 data/db/chat.db），不依赖 plugins/db 业务数据库。
按会话键（如 group-123456）隔离，每会话最多保留最近 200 条记录。
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import closing

# 单个会话最多保留的历史行数（避免 SQLite 无限增长）
_MAX_STORED_ROWS_PER_SESSION = 200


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
