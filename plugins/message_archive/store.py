"""store.py - 消息归档 SQLite + FTS5 存储。"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from contextlib import closing
from typing import Any

_MAX_STORED_ROWS = 200_000
_SCHEMA_LOCK = threading.Lock()
_INITIALIZED_PATHS: set[str] = set()
_FTS_AVAILABLE: dict[str, bool] = {}
_MESSAGE_COLUMNS = (
    "m.id, m.chat_id, m.peer_id, m.chat_type, m.message_id, "
    "m.user_id, m.nickname, m.content, m.created_at"
)


def _ensure_fts(conn: sqlite3.Connection) -> bool:
    """创建 FTS5 虚表与同步触发器；当前 SQLite 不支持时返回 False。"""
    created = False
    for tokenizer in ("trigram", "unicode61"):
        try:
            conn.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts "
                f"USING fts5(content, nickname, tokenize='{tokenizer}')"
            )
            created = True
            break
        except sqlite3.OperationalError:
            continue
    if not created:
        return False

    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
            INSERT INTO messages_fts(rowid, content, nickname)
            VALUES (new.id, new.content, new.nickname);
        END
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
            DELETE FROM messages_fts WHERE rowid = old.id;
        END
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS messages_au AFTER UPDATE ON messages BEGIN
            DELETE FROM messages_fts WHERE rowid = old.id;
            INSERT INTO messages_fts(rowid, content, nickname)
            VALUES (new.id, new.content, new.nickname);
        END
        """
    )
    return True


def _connection(db_path: str) -> tuple[sqlite3.Connection, bool]:
    """打开归档数据库并确保一次 schema/FTS 初始化。"""
    path = os.path.abspath(db_path)
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(path, timeout=5)
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        with _SCHEMA_LOCK:
            if path not in _INITIALIZED_PATHS:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS messages (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        chat_id TEXT NOT NULL,
                        peer_id INTEGER NOT NULL,
                        chat_type TEXT NOT NULL,
                        message_id INTEGER,
                        user_id INTEGER NOT NULL,
                        nickname TEXT NOT NULL,
                        content TEXT NOT NULL,
                        created_at REAL NOT NULL,
                        segments_json TEXT
                    )
                    """
                )
                columns = {
                    str(row[1])
                    for row in conn.execute("PRAGMA table_info(messages)").fetchall()
                }
                if "segments_json" not in columns:
                    conn.execute("ALTER TABLE messages ADD COLUMN segments_json TEXT")
                conn.execute(
                    "CREATE INDEX IF NOT EXISTS idx_messages_chat_time "
                    "ON messages(chat_id, created_at DESC)"
                )
                conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_messages_dedupe "
                    "ON messages(chat_id, message_id) "
                    "WHERE message_id IS NOT NULL"
                )
                fts_ok = _ensure_fts(conn)
                conn.commit()
                _INITIALIZED_PATHS.add(path)
                _FTS_AVAILABLE[path] = fts_ok
    except Exception:
        conn.close()
        raise
    return conn, _FTS_AVAILABLE.get(path, False)


def append_message(
    db_path: str,
    *,
    chat_id: str,
    chat_type: str,
    peer_id: int,
    message_id: int | None,
    user_id: int,
    nickname: str,
    content: str,
    timestamp: float | None = None,
    segments: list[dict[str, Any]] | None = None,
) -> bool:
    """追加一条归档消息；平台消息 ID 重复时忽略，返回是否真正写入。"""
    content = (content or "").strip()
    if not content:
        return False
    segments_json = (
        json.dumps(segments, ensure_ascii=False, separators=(",", ":"))
        if segments
        else None
    )
    conn, _ = _connection(db_path)
    with closing(conn):
        cursor = conn.execute(
            """
            INSERT OR IGNORE INTO messages (
                chat_id, peer_id, chat_type, message_id,
                user_id, nickname, content, created_at, segments_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                chat_id,
                int(peer_id),
                chat_type,
                message_id,
                int(user_id),
                nickname or str(user_id),
                content,
                time.time() if timestamp is None else float(timestamp),
                segments_json,
            ),
        )
        inserted = cursor.rowcount > 0
        if inserted and cursor.lastrowid and cursor.lastrowid % 500 == 0:
            conn.execute(
                """
                DELETE FROM messages WHERE id NOT IN (
                    SELECT id FROM messages ORDER BY id DESC LIMIT ?
                )
                """,
                (_MAX_STORED_ROWS,),
            )
        conn.commit()
        return inserted


def _row_to_dict(row: sqlite3.Row | tuple[Any, ...], columns: list[str]) -> dict[str, Any]:
    return dict(zip(columns, row))


def _select_columns(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...]) -> list[dict[str, Any]]:
    cursor = conn.execute(sql, params)
    columns = [item[0] for item in cursor.description or []]
    return [_row_to_dict(row, columns) for row in cursor.fetchall()]


def _fts_match_query(query: str) -> str:
    terms = [part for part in query.split() if part]
    return " ".join('"' + term.replace('"', '""') + '"' for term in terms)


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _search_fts(
    conn: sqlite3.Connection,
    chat_id: str,
    query: str,
    limit: int,
) -> list[dict[str, Any]]:
    match_query = _fts_match_query(query)
    if not match_query:
        return []
    sql = f"""
        SELECT {_MESSAGE_COLUMNS},
               snippet(messages_fts, 0, '[', ']', '…', 12) AS snippet
        FROM messages_fts
        JOIN messages m ON m.id = messages_fts.rowid
        WHERE messages_fts MATCH ? AND m.chat_id = ?
        ORDER BY bm25(messages_fts), m.created_at DESC
        LIMIT ?
    """
    return _select_columns(conn, sql, (match_query, chat_id, limit))


def _search_like(
    conn: sqlite3.Connection,
    chat_id: str,
    query: str,
    limit: int,
) -> list[dict[str, Any]]:
    pattern = f"%{_escape_like(query)}%"
    sql = f"""
        SELECT {_MESSAGE_COLUMNS}, m.content AS snippet
        FROM messages m
        WHERE m.chat_id = ?
          AND (m.content LIKE ? ESCAPE '\\' OR m.nickname LIKE ? ESCAPE '\\')
        ORDER BY m.created_at DESC, m.id DESC
        LIMIT ?
    """
    return _select_columns(conn, sql, (chat_id, pattern, pattern, limit))


def search_messages(
    db_path: str,
    chat_id: str,
    query: str,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """在当前会话内搜索归档消息；FTS5 无结果/不可用时回退 LIKE。"""
    query = (query or "").strip()
    if not query:
        return []
    limit = max(1, int(limit))
    conn, fts_ok = _connection(db_path)
    with closing(conn):
        rows: list[dict[str, Any]] = []
        if fts_ok:
            try:
                rows = _search_fts(conn, chat_id, query, limit)
            except sqlite3.Error:
                rows = []
        if not rows:
            rows = _search_like(conn, chat_id, query, limit)
        return rows


def list_recent_messages(
    db_path: str,
    chat_id: str,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """列出当前会话最近归档的消息。"""
    limit = max(1, int(limit))
    conn, _ = _connection(db_path)
    with closing(conn):
        sql = f"""
            SELECT {_MESSAGE_COLUMNS}, m.content AS snippet
            FROM messages m
            WHERE m.chat_id = ?
            ORDER BY m.created_at DESC, m.id DESC
            LIMIT ?
        """
        return _select_columns(conn, sql, (chat_id, limit))


def _parse_segments(raw: Any) -> list[dict[str, Any]]:
    try:
        value = json.loads(raw or "[]")
    except (TypeError, ValueError):
        return []
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, dict)]


def get_message_by_id(
    db_path: str,
    chat_id: str,
    message_id: int,
    *,
    include_segments: bool = False,
) -> dict[str, Any] | None:
    """在当前会话归档中按平台消息 ID 查找单条消息；找不到返回 None。"""
    conn, _ = _connection(db_path)
    with closing(conn):
        columns = _MESSAGE_COLUMNS + (", m.segments_json" if include_segments else "")
        sql = f"""
            SELECT {columns}
            FROM messages m
            WHERE m.chat_id = ? AND m.message_id = ?
            ORDER BY m.created_at DESC, m.id DESC
            LIMIT 1
        """
        rows = _select_columns(conn, sql, (chat_id, int(message_id)))
        if not rows:
            return None
        row = rows[0]
        if include_segments:
            row["segments"] = _parse_segments(row.pop("segments_json", None))
        return row


def find_recent_media_message(
    db_path: str,
    chat_id: str,
    *,
    user_id: int,
    before_time: float,
    after_time: float,
    limit: int = 20,
) -> dict[str, Any] | None:
    """返回当前会话、同一发送者在时间窗口内最新的带图片消息（含原始消息段）。"""
    limit = max(1, min(int(limit), 100))
    conn, _ = _connection(db_path)
    with closing(conn):
        sql = f"""
            SELECT {_MESSAGE_COLUMNS}, m.segments_json
            FROM messages m
            WHERE m.chat_id = ?
              AND m.user_id = ?
              AND m.created_at < ?
              AND m.created_at >= ?
              AND m.segments_json IS NOT NULL
              AND m.segments_json != ''
            ORDER BY m.created_at DESC, m.id DESC
            LIMIT ?
        """
        rows = _select_columns(
            conn,
            sql,
            (chat_id, int(user_id), float(before_time), float(after_time), limit),
        )
        for row in rows:
            segments = _parse_segments(row.pop("segments_json", None))
            if any(
                str(segment.get("type") or "") in ("image", "mface")
                for segment in segments
            ):
                row["segments"] = segments
                return row
        return None


def find_recent_file_message(
    db_path: str,
    chat_id: str,
    *,
    user_id: int,
    before_time: float,
    after_time: float,
    limit: int = 20,
) -> dict[str, Any] | None:
    """返回当前会话、同一发送者在时间窗口内最新的带文件消息（含原始消息段）。"""
    limit = max(1, min(int(limit), 100))
    conn, _ = _connection(db_path)
    with closing(conn):
        sql = f"""
            SELECT {_MESSAGE_COLUMNS}, m.segments_json
            FROM messages m
            WHERE m.chat_id = ?
              AND m.user_id = ?
              AND m.created_at < ?
              AND m.created_at >= ?
              AND m.segments_json IS NOT NULL
              AND m.segments_json != ''
            ORDER BY m.created_at DESC, m.id DESC
            LIMIT ?
        """
        rows = _select_columns(
            conn,
            sql,
            (chat_id, int(user_id), float(before_time), float(after_time), limit),
        )
        for row in rows:
            segments = _parse_segments(row.pop("segments_json", None))
            if any(
                str(segment.get("type") or "") == "file"
                for segment in segments
            ):
                row["segments"] = segments
                return row
        return None


def list_messages_between(
    db_path: str,
    chat_id: str,
    start: float,
    end: float,
    limit: int = 100,
    user: str = "",
) -> tuple[list[dict[str, Any]], int]:
    """列出当前会话在 [start, end) 时间范围内的消息（按时间正序）。

    超出 ``limit`` 时保留最新的 ``limit`` 条。``user`` 可按 QQ 号精确匹配
    或按昵称子串过滤。返回 ``(消息列表, 过滤后总条数)``。
    """
    limit = max(1, int(limit))
    conn, _ = _connection(db_path)
    with closing(conn):
        where = ["m.chat_id = ?", "m.created_at >= ?", "m.created_at < ?"]
        params: list[Any] = [chat_id, float(start), float(end)]
        user = (user or "").strip()
        if user:
            where.append(
                "(CAST(m.user_id AS TEXT) = ? OR m.nickname LIKE ? ESCAPE '\\')"
            )
            params.extend([user, f"%{_escape_like(user)}%"])
        where_sql = " AND ".join(where)

        total_row = conn.execute(
            f"SELECT count(*) FROM messages m WHERE {where_sql}", tuple(params)
        ).fetchone()
        total = int(total_row[0]) if total_row is not None else 0

        sql = f"""
            SELECT {_MESSAGE_COLUMNS}
            FROM messages m
            WHERE {where_sql}
            ORDER BY m.created_at DESC, m.id DESC
            LIMIT ?
        """
        rows = _select_columns(conn, sql, (*params, limit))
        rows.reverse()
        return rows, total
