"""
Steam 鉴赏家待处理副本监控 - NoneBot2 插件

定时抓取鉴赏家后台 pending 页面，检测新增的游戏副本邀请，
通过 QQ 群消息推送通知（可选同时推送 ntfy）。

用法：
  pending              — 手动触发检查，结果发到当前群
  pending test         — 发送测试推送
  pending <appid>      — 查询已入库游戏详情（含创作者留言，只读）
  pending <关键字>      — 在游戏名/创作者留言中搜索（只读）

配置（.env）：
  CURATOR_COOKIE        — Steam 鉴赏家后台 Cookie（与商店页面 cookie 不同）
  CURATOR_ID             — 鉴赏家 ID
  CURATOR_NAME           — 鉴赏家名称（可选，默认 "鉴赏家"）
  CURATOR_ENABLED       — 是否启用每日定时检查（默认 false）
  CURATOR_NOTIFY_GROUP   — 每日定时推送的目标群号（可选）
  CURATOR_NOTIFY_USER    — 每日定时推送的目标 QQ 号（可选，与 GROUP 可同时设置）
  CURATOR_CHECK_TIME     — 每日定时检查时间，格式 HH:MM（默认 09:00），
                         多个时间用逗号分隔，如 "09:00,15:00,21:00"
  CURATOR_NTFY_TOPIC     — ntfy topic（可选，设了则额外推送到 ntfy）
  CURATOR_COOKIE_REFRESH — 是否用 steamRefresh_steam 自动续期（默认 true）
  CURATOR_COOKIE_REFRESH_BEFORE_HOURS — 访问令牌剩余不足 N 小时即续期（默认 12）
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

from nonebot import require, on_startswith
from nonebot.plugin import on_command
from nonebot.log import logger
from nonebot.exception import FinishedException

from plugins.env_utils import get_proxies, get_http_proxy
from plugins.db import get_backend
from plugins import config as db_cfg
from plugins.message_reaction import reaction_cleanup
from plugins.playwright_utils import (
    ensure_browser,
    create_context,
    is_playwright_enabled,
    cookie_file_to_header,
)
from plugins import steam_session_refresh as ssr
from plugins.protocol import SendError, receive, send_group, send_private
from plugins.steam_utils import extract_appids

backend = get_backend()

require("nonebot_plugin_apscheduler")
from nonebot_plugin_apscheduler import scheduler  # noqa: E402


# ── 常量 ──────────────────────────────────────────────────────────
BASE_DIR = Path(__file__).resolve().parent.parent
DB_PATH = BASE_DIR / "data" / "db" / "curator_state.db"
# 仅使用 CURATOR_COOKIE（header）部署时，把刷新后的 Cookie 头落到此旁路文件，
# 便于下次启动继续使用（data/db 已 gitignore）。
COOKIE_HEADER_SIDECAR = BASE_DIR / "data" / "db" / "curator_cookie_header.txt"
CST = timezone(timedelta(hours=8))
_INIT_SENTINEL = "2000-01-01 00:00:00"

# ── 自定义异常 ──────────────────────────────────────────────────
class CookieExpiredError(Exception):
    """CURATOR_COOKIE / CURATOR_COOKIE_FILE 已过期，需要重新获取。"""
    pass


# ── 默认 ──────────────────────────────────────────────────────────
curator_cmd = on_startswith("pending", ignorecase=False, priority=20, block=True)


# ── 数据结构 ──────────────────────────────────────────────────────
@dataclass
class PendingGame:
    app_id: str
    name: str
    copies: int
    expiration: str
    creator_message: str = ""


@dataclass
class CheckResult:
    total_pending: int
    games: list[PendingGame]
    new_games: list[PendingGame]
    updated_games: list[PendingGame]
    today_games: list[PendingGame] | None = None
    error: str | None = None
    baseline: bool = False


# ── 配置读取 ──────────────────────────────────────────────────────
_CURATOR_NAME_CACHE: str | None = None


def _read_dotenv(key: str) -> str:
    """从 os.environ 或 .env 文件读配置（使用 env_utils 的读取方式）。"""
    from plugins.env_utils import _read_dotenv as _env_read
    return _env_read(key)


def _resolve_curator_name(curator_id: str) -> str:
    """获取鉴赏家显示名称：优先 CURATOR_NAME，未设则从 Steam 页面自动抓取。"""
    global _CURATOR_NAME_CACHE
    if _CURATOR_NAME_CACHE is not None:
        return _CURATOR_NAME_CACHE

    env_name = _read_dotenv("CURATOR_NAME")
    if env_name:
        _CURATOR_NAME_CACHE = env_name
        return env_name

    # 自动探测：访问 curator 页面，从 HTML 或重定向 URL 提取名字
    try:
        from urllib.parse import unquote
        proxies = get_proxies()
        url = f"https://store.steampowered.com/curator/{curator_id}/"
        resp = requests.get(
            url, proxies=proxies, timeout=10,
            allow_redirects=True,
            verify=not bool(proxies),
        )

        # 方式一：从 HTML 中取 <a href="/curator/{id}-...">显示名</a>
        # 注意同一个 href 可能对应多个 a 标签（响应式菜单），找第一个有文字的
        soup = BeautifulSoup(resp.text, "html.parser")
        for a in soup.find_all("a", href=re.compile(rf"/curator/{curator_id}-")):
            text = a.get_text(strip=True)
            if text:
                _CURATOR_NAME_CACHE = text
                logger.info("鉴赏家名字自动探测（HTML）: %s", text)
                return text

        # 方式二：从重定向 URL 提取
        m = re.search(r"/curator/\d+-(.+?)(?:/|$)", resp.url)
        if m:
            name = unquote(m.group(1))
            _CURATOR_NAME_CACHE = name
            logger.info("鉴赏家名字自动探测（URL）: %s", name)
            return name
    except Exception as e:
        logger.warning("鉴赏家名字自动探测失败: %s", e)

    _CURATOR_NAME_CACHE = "鉴赏家"
    return _CURATOR_NAME_CACHE


def get_config() -> dict[str, Any]:
    """读取插件所需的所有配置项。"""
    cookie = _read_dotenv("CURATOR_COOKIE")
    cookie_file = _read_dotenv("CURATOR_COOKIE_FILE")
    curator_id = _read_dotenv("CURATOR_ID")
    curator_name = _resolve_curator_name(curator_id)
    notify_group = _read_dotenv("CURATOR_NOTIFY_GROUP")
    notify_user = _read_dotenv("CURATOR_NOTIFY_USER")
    check_time = _read_dotenv("CURATOR_CHECK_TIME") or "09:00"
    ntfy_topic = _read_dotenv("CURATOR_NTFY_TOPIC")
    enabled = _read_dotenv("CURATOR_ENABLED") in ("true", "1", "yes")
    sync_remain = _read_dotenv("CURATOR_SYNC_REMAIN") in ("true", "1", "yes")
    # 自动续期：默认开启；提前 N 小时刷新（默认 12 小时）
    refresh_raw = _read_dotenv("CURATOR_COOKIE_REFRESH").strip().lower()
    cookie_refresh = refresh_raw not in ("false", "0", "no")
    before_raw = _read_dotenv("CURATOR_COOKIE_REFRESH_BEFORE_HOURS")
    try:
        cookie_refresh_before_hours = int(before_raw) if before_raw else 12
    except ValueError:
        logger.warning("CURATOR_COOKIE_REFRESH_BEFORE_HOURS 非整数，回退为 12")
        cookie_refresh_before_hours = 12

    return {
        "cookie": cookie,
        "cookie_file": cookie_file,
        "curator_id": curator_id,
        "curator_name": curator_name,
        "notify_group": notify_group,
        "notify_user": notify_user,
        "check_time": check_time,
        "ntfy_topic": ntfy_topic,
        "enabled": enabled,
        "sync_remain": sync_remain,
        "cookie_refresh": cookie_refresh,
        "cookie_refresh_before_hours": cookie_refresh_before_hours,
    }


async def get_config_async() -> dict[str, Any]:
    """在线程中读取配置，避免同步探测鉴赏家名称时阻塞事件循环。"""
    return await asyncio.to_thread(get_config)


def is_configured() -> bool:
    """检查配置是否足以运行（CURATOR_COOKIE_FILE 或 CURATOR_COOKIE 任一 + CURATOR_ID）。"""
    cfg = get_config()
    has_auth = bool(cfg["cookie_file"]) or bool(cfg["cookie"])
    return has_auth and bool(cfg["curator_id"])


# ── Cookie 解析 ──────────────────────────────────────────────────
def parse_cookie(cookie_str: str) -> dict[str, str]:
    """将 'key=value; key=value' 格式的 Cookie 字符串解析为 dict。"""
    result: dict[str, str] = {}
    for part in cookie_str.split(";"):
        part = part.strip()
        if "=" in part:
            key, _, val = part.partition("=")
            key = key.strip()
            val = val.strip()
            if key:
                result[key] = val
    return result


# ── Cookie 头解析 / 自动续期 ─────────────────────────────────────
def _cookie_file_path(cfg: dict[str, Any]) -> Path | None:
    """把配置中的 CURATOR_COOKIE_FILE 解析为绝对路径（相对项目根目录）。"""
    raw = cfg.get("cookie_file") or ""
    if not raw:
        return None
    path = Path(raw)
    return path if path.is_absolute() else BASE_DIR / path


def _resolve_cookie_header(cfg: dict[str, Any]) -> str:
    """按优先级解析出当前应使用的 Cookie 头。

    优先级：``CURATOR_COOKIE_FILE``（JSON 数组或纯文本头，自动续期会写回此处）
    → 运行时旁路文件 ``data/db/curator_cookie_header.txt``（仅 header 部署时
    保存上次自动续期结果）→ ``CURATOR_COOKIE``。无法解析时返回空串。
    """
    cookie_file = cfg.get("cookie_file") or ""
    if cookie_file:
        header = cookie_file_to_header(cookie_file)
        if header:
            return header

    if COOKIE_HEADER_SIDECAR.is_file():
        try:
            text = COOKIE_HEADER_SIDECAR.read_text(encoding="utf-8")
            header = ssr.extract_cookie(text)
            if header:
                return header
        except OSError as e:
            logger.warning("读取 Cookie 头旁路文件失败（已忽略）: %s", e)

    raw = cfg.get("cookie") or ""
    if raw:
        return ssr.extract_cookie(raw)
    return ""


def _needs_refresh(header: str, before_hours: int) -> bool:
    """判断访问令牌是否已过期或将在 ``before_hours`` 小时内过期。

    JWT 缺失 / 无法解析 ``exp`` 时视为需要刷新（由后续流程决定能否刷新）。
    """
    expires_at = ssr.cookie_expires_at(header)
    if expires_at <= 0:
        return True
    remaining = expires_at - datetime.now(timezone.utc).timestamp()
    return remaining <= max(0, before_hours) * 3600


def _persist_merged_cookie(cfg: dict[str, Any], merged: str) -> None:
    """把刷新后的 Cookie 头持久化回文件（JSON 数组或纯文本），或写入旁路文件。

    - 配置了 ``CURATOR_COOKIE_FILE``：写回该文件。JSON 数组只更新相关项并保留
      其余内容与数组格式；纯文本则整体写回。
    - 未配置文件：写入运行旁路文件（尽力设置 0600 权限）。

    失败只记录警告，不影响本次请求使用内存中的新 Cookie 头。
    """
    pairs = ssr.parse_cookie_header(merged)
    access_cookie = pairs.get(ssr.STORE_COOKIE_NAME, "")
    if not access_cookie:
        # 没有新访问令牌，绝不覆盖已有有效文件
        return
    sessionid = pairs.get("sessionid", "")
    refresh_cookie = pairs.get(ssr.REFRESH_COOKIE_NAME, "")
    expires_at = ssr.jwt_expires_at(access_cookie)

    cookie_path = _cookie_file_path(cfg)
    if cookie_path is not None:
        original = ""
        if cookie_path.is_file():
            try:
                original = cookie_path.read_text(encoding="utf-8")
            except OSError:
                original = ""
        updated: list[Any] | None = None
        if original:
            try:
                data = json.loads(original)
            except (json.JSONDecodeError, ValueError):
                data = None
            if isinstance(data, list):
                updated = ssr.update_cookie_list(
                    data,
                    access_cookie=access_cookie,
                    sessionid=sessionid,
                    refresh_cookie=refresh_cookie,
                    expires_at=expires_at,
                )
        if updated is not None:
            text = json.dumps(updated, ensure_ascii=False, indent=2) + "\n"
        else:
            text = merged + "\n"
        try:
            ssr.atomic_write(cookie_path, text)
            logger.info("已写回续期后的 Cookie 文件: %s", cookie_path)
        except OSError as e:
            logger.warning("写回 Cookie 文件失败（已忽略）: %s", e)
        return

    try:
        ssr.atomic_write(COOKIE_HEADER_SIDECAR, merged + "\n", mode=0o600)
        logger.info("已写回续期后的 Cookie 头旁路文件: %s", COOKIE_HEADER_SIDECAR)
    except OSError as e:
        logger.warning("写回 Cookie 头旁路文件失败（已忽略）: %s", e)


def _refresh_curator_cookie(
    cfg: dict[str, Any], header: str, *, force: bool = False
) -> str:
    """尝试用 ``steamRefresh_steam`` 自动续期商店访问令牌。

    刷新未启用、缺少刷新令牌或刷新失败时返回原 header（调用方据此回退）；
    成功后合并并持久化，返回新的合并 Cookie 头。日志与异常均不含令牌值。
    """
    if not cfg.get("cookie_refresh", True):
        return header
    refresh_cookie = ssr.extract_refresh_cookie(header)
    if not refresh_cookie:
        return header

    proxy = get_http_proxy() or None
    try:
        result = ssr.refresh_store_session(refresh_cookie, proxy=proxy)
    except ssr.RefreshError as e:
        logger.warning("鉴赏家 Cookie 自动续期失败: %s", e)
        return header
    except Exception as e:  # noqa: BLE001 - 续期失败不应中断 pending 主流程
        logger.warning("鉴赏家 Cookie 自动续期异常: %s", e)
        return header

    result_pairs = ssr.parse_cookie_header(result.cookie)
    access_cookie = result_pairs.get(ssr.STORE_COOKIE_NAME, "")
    if not access_cookie:
        logger.warning("鉴赏家 Cookie 自动续期未返回新令牌，保留旧 Cookie")
        return header
    returned_sessionid = result_pairs.get("sessionid", "")
    merged = ssr.merge_store_cookie(
        header,
        access_cookie=access_cookie,
        sessionid=returned_sessionid,
        refresh_cookie=result.refresh_cookie,
    )
    _persist_merged_cookie(cfg, merged)
    logger.info("鉴赏家 Cookie 自动续期成功（force=%s）", force)
    return merged


# ── SQLite 状态管理 ──────────────────────────────────────────────
def _get_db() -> sqlite3.Connection:
    """获取 SQLite 连接（线程安全：每个连接独立）。"""
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


def _init_db() -> None:
    """确保数据库和表存在。"""
    conn = _get_db()
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS seen_games (
                app_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                copies INTEGER NOT NULL DEFAULT 1,
                updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
                first_seen_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
            )
        """)
        # 兼容旧表：补 first_seen_at 列
        try:
            conn.execute("ALTER TABLE seen_games ADD COLUMN first_seen_at TEXT")
            conn.execute("UPDATE seen_games SET first_seen_at = '2000-01-01 00:00:00' WHERE first_seen_at IS NULL")
        except sqlite3.OperationalError:
            pass  # 列已存在
        # 兼容旧表：补 creator_message 列
        try:
            conn.execute("ALTER TABLE seen_games ADD COLUMN creator_message TEXT")
        except sqlite3.OperationalError:
            pass  # 列已存在
        conn.execute("""
            CREATE TABLE IF NOT EXISTS meta (
                key TEXT PRIMARY KEY,
                value TEXT
            )
        """)
        # 兼容旧库：已有 seen_games 数据视为已初始化，避免自动基线误重置
        has_meta = conn.execute("SELECT 1 FROM meta WHERE key='initialized'").fetchone()
        if not has_meta:
            n = conn.execute("SELECT count(*) FROM seen_games").fetchone()[0]
            if n > 0:
                conn.execute("INSERT INTO meta(key, value) VALUES('initialized', '1')")
        conn.commit()
    finally:
        conn.close()


def _is_initialized() -> bool:
    """是否已建立过基线（用于区分首次运行）。"""
    conn = _get_db()
    try:
        row = conn.execute("SELECT value FROM meta WHERE key='initialized'").fetchone()
        if row and str(row[0]) == "1":
            return True
        # 兜底：已有 seen 数据也视为已初始化
        n = conn.execute("SELECT count(*) FROM seen_games").fetchone()[0]
        return n > 0
    finally:
        conn.close()


def _mark_initialized() -> None:
    """记录已建立基线。"""
    conn = _get_db()
    try:
        conn.execute(
            "INSERT INTO meta(key, value) VALUES('initialized', '1') "
            "ON CONFLICT(key) DO UPDATE SET value='1'"
        )
        conn.commit()
    finally:
        conn.close()


def load_seen_games() -> dict[str, dict[str, Any]]:
    """从 SQLite 加载已见游戏。{app_id: {name, copies, creator_message, first_seen_at, updated_at}}"""
    conn = _get_db()
    try:
        rows = conn.execute(
            "SELECT app_id, name, copies, creator_message, first_seen_at, updated_at "
            "FROM seen_games"
        ).fetchall()
        return {
            row[0]: {
                "name": row[1],
                "copies": row[2],
                "creator_message": row[3] or "",
                "first_seen_at": row[4],
                "updated_at": row[5],
            }
            for row in rows
        }
    finally:
        conn.close()


def get_game_record(app_id: str) -> dict[str, Any] | None:
    """按 appid 查询单条已入库记录（只读，不联网）。"""
    conn = _get_db()
    try:
        row = conn.execute(
            "SELECT app_id, name, copies, creator_message, first_seen_at, updated_at "
            "FROM seen_games WHERE app_id = ?",
            (app_id,),
        ).fetchone()
        if row is None:
            return None
        return {
            "app_id": row[0],
            "name": row[1],
            "copies": row[2],
            "creator_message": row[3] or "",
            "first_seen_at": row[4],
            "updated_at": row[5],
        }
    finally:
        conn.close()


def _escape_like(text: str) -> str:
    """转义 LIKE 通配符（配合 ESCAPE '\\' 使用）。"""
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def search_game_records(keyword: str, limit: int = 8) -> list[dict[str, Any]]:
    """在游戏名和创作者留言中搜索（只读），名称命中优先。"""
    pattern = f"%{_escape_like(keyword)}%"
    conn = _get_db()
    try:
        rows = conn.execute(
            """
            SELECT app_id, name, copies, creator_message, first_seen_at, updated_at,
                   CASE WHEN name LIKE ? ESCAPE '\\' THEN 0 ELSE 1 END AS name_rank
            FROM seen_games
            WHERE name LIKE ? ESCAPE '\\'
               OR COALESCE(creator_message, '') LIKE ? ESCAPE '\\'
            ORDER BY name_rank ASC, first_seen_at DESC
            LIMIT ?
            """,
            (pattern, pattern, pattern, limit),
        ).fetchall()
        return [
            {
                "app_id": row[0],
                "name": row[1],
                "copies": row[2],
                "creator_message": row[3] or "",
                "first_seen_at": row[4],
                "updated_at": row[5],
            }
            for row in rows
        ]
    finally:
        conn.close()


def load_today_ids() -> set[str]:
    """从 SQLite 加载今天首次入库的游戏 app_id 集合。"""
    conn = _get_db()
    try:
        today = datetime.now(CST).strftime("%Y-%m-%d")
        rows = conn.execute(
            "SELECT app_id FROM seen_games WHERE date(first_seen_at) = ?",
            (today,),
        ).fetchall()
        return {r[0] for r in rows}
    finally:
        conn.close()


def save_seen_games(
    games: list[PendingGame],
    first_seen_at: str | None = None,
    overwrite_first_seen: bool = False,
) -> None:
    """将当前游戏列表写入 SQLite。首次入库记录 first_seen_at，后续仅更新名称和副本数。

    first_seen_at: 覆盖写入的首次入库时间（基线初始化时传入历史时间）。
    overwrite_first_seen: True 时冲突也更新 first_seen_at（手动 init 重置用）。
    """
    conn = _get_db()
    try:
        now = datetime.now(CST).strftime("%Y-%m-%d %H:%M:%S")
        fs = first_seen_at or now
        for g in games:
            if overwrite_first_seen:
                conn.execute("""
                    INSERT INTO seen_games (app_id, name, copies, creator_message, first_seen_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(app_id) DO UPDATE SET
                        name=excluded.name,
                        copies=excluded.copies,
                        creator_message=COALESCE(NULLIF(excluded.creator_message, ''), seen_games.creator_message),
                        updated_at=excluded.updated_at,
                        first_seen_at=excluded.first_seen_at
                """, (g.app_id, g.name, g.copies, g.creator_message, fs, now))
            else:
                conn.execute("""
                    INSERT INTO seen_games (app_id, name, copies, creator_message, first_seen_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(app_id) DO UPDATE SET
                        name=excluded.name,
                        copies=excluded.copies,
                        creator_message=COALESCE(NULLIF(excluded.creator_message, ''), seen_games.creator_message),
                        updated_at=excluded.updated_at
                """, (g.app_id, g.name, g.copies, g.creator_message, fs, now))
        conn.commit()
    finally:
        conn.close()


def sync_to_remain(new_games: list[PendingGame]) -> None:
    """将新增的游戏同步到 remain 表（跟随 DB_BACKEND 后端）。"""
    if db_cfg.BACKEND == "noco" and not db_cfg.REMAIN_TABLE_ID:
        logger.info("NOCO_REMAIN_TABLE 未配置，跳过 remain 同步")
        return
    for g in new_games:
        payload = {
            "gameId": int(g.app_id),
            "gameName": g.name,
            "totalCount": g.copies,
            "getedCount": 0,
            "canBeClaimed": g.copies,
        }
        result = backend.create_record("remain", payload)
        if "error" not in result:
            logger.info("remain 同步成功: %s (appid=%s, copies=%d)", g.name, g.app_id, g.copies)
        else:
            logger.warning("remain 同步失败: %s - %s", g.name, result["error"])


# ── 中文数字解析 ────────────────────────────────────────────────
_CHINESE_DIGITS = {
    "零": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
    "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
}


def _parse_copies(text: str) -> int:
    """从 '您收到了 X 个副本' 中提取数量。"""
    m = re.search(r"收到了\s*(\d+)\s*个副本", text)
    if m:
        return int(m.group(1))
    m = re.search(r"收到了\s*(一|二|两|三|四|五|六|七|八|九|零)\s*个副本", text)
    if m:
        return _CHINESE_DIGITS.get(m.group(1), 0)
    return 0


# ── Steam 页面抓取 ────────────────────────────────────────────────
def build_url(curator_id: str, curator_name: str) -> str:
    """构造 pending 页面 AJAX URL（只用 ID，名字仅作 fallback）。"""
    return (f"https://store.steampowered.com/curator/"
            f"{curator_id}/admin/pending?ajax=1")


async def fetch_pending_html(curator_id: str, curator_name: str,
                              cookie_str: str, cookie_file: str) -> str:
    """
    抓取 pending 页面，返回 HTML 文本。

    Cookie 头由 :func:`_resolve_cookie_header` 统一解析（旁路文件 → CURATOR_COOKIE
    → CURATOR_COOKIE_FILE）。若开启了自动续期且访问令牌临近过期，会先用
    ``steamRefresh_steam`` 通过 requests 续期；requests 请求被判定为登录页时，
    再强制续期并重试一次。

    启用 Playwright 且配置了 CURATOR_COOKIE_FILE 时优先用 Playwright（session
    维持更久）；禁用 Playwright 或浏览器不可用时回落到 requests。
    """
    url = build_url(curator_id, curator_name)
    cfg = await get_config_async()
    before_hours = int(cfg.get("cookie_refresh_before_hours", 12) or 0)

    header = await asyncio.to_thread(_resolve_cookie_header, cfg)
    if not header:
        # 兼容极端情况：配置未落到 get_config 时退回调用方传入值
        header = ssr.extract_cookie(cookie_str) if cookie_str else (
            cookie_file_to_header(cookie_file) if cookie_file else "")

    if cfg.get("cookie_refresh", True) and header and _needs_refresh(header, before_hours):
        header = await asyncio.to_thread(_refresh_curator_cookie, cfg, header)

    if not is_playwright_enabled():
        if not header:
            raise RuntimeError(
                "PLAYWRIGHT_ENABLED=false 且无法获取可用 Cookie："
                "请配置 CURATOR_COOKIE，或确保 CURATOR_COOKIE_FILE 存在且为合法 "
                "cookie JSON / Cookie 头文本")
        return await asyncio.to_thread(
            _fetch_pending_with_requests_retry, url, header, cfg
        )

    if cookie_file:
        try:
            return await _fetch_pending_with_playwright(url, cookie_file)
        except CookieExpiredError:
            raise
        except RuntimeError as e:
            # Playwright 已启用但实际不可用（浏览器未安装/启动失败/页面加载异常）
            # 时自动回落到 requests，避免监控因环境问题整体失效。
            fallback = header or (
                ssr.extract_cookie(cookie_str) if cookie_str else "")
            if not fallback:
                raise RuntimeError(
                    f"{e}；且无法获取 Cookie 用于 requests 回落："
                    "请运行 playwright install chromium，"
                    "或配置 CURATOR_COOKIE") from e
            return await asyncio.to_thread(
                _fetch_pending_with_requests_retry, url, fallback, cfg
            )
    return await asyncio.to_thread(
        _fetch_pending_with_requests_retry, url, header, cfg
    )


# ── Playwright 路径 ──────────────────────────────────────────────
_LOGIN_TITLES = {"sign in", "login", "welcome to steam"}


async def _fetch_pending_with_playwright(url: str, cookie_file: str) -> str:
    """通过 Playwright 加载 pending 页面，自动使用 cookie 文件维持登录态。"""
    if not await ensure_browser():
        raise RuntimeError("浏览器启动失败")

    context = await create_context(cookie_file=cookie_file)
    if context is None:
        raise RuntimeError("创建浏览器上下文失败")

    page = await context.new_page()
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=30000)

        # 过期检测：检查页面标题是否为登录页
        title = await page.title()
        title_lower = title.strip().lower()
        for keyword in _LOGIN_TITLES:
            if keyword in title_lower:
                raise CookieExpiredError(
                    "CURATOR_COOKIE_FILE 已过期（检测到登录页），"
                    "请重新运行 python scripts/get_curator_cookies.py")

        # 额外检测：URL 是否被重定向到登录页
        current_url = page.url
        if "login" in current_url.lower():
            raise CookieExpiredError(
                "CURATOR_COOKIE_FILE 已过期（被重定向到登录页），"
                "请重新运行 python scripts/get_curator_cookies.py")

        html = await page.content()
        await _save_refreshed_cookies(context, cookie_file)
        return html

    except CookieExpiredError:
        raise
    except Exception as e:
        logger.error(f"Playwright 抓取 pending 页面失败: {e}")
        raise RuntimeError(f"Playwright 抓取 pending 页面失败: {e}") from e
    finally:
        await context.close()


async def _save_refreshed_cookies(context, cookie_file: str) -> None:
    """
    把 Playwright 会话刷新后的 cookie 写回 CURATOR_COOKIE_FILE。

    Steam 访问页面时会轮换 sessionid / steamLoginSecure；写回文件可让具备
    Playwright 的机器上 cookie 持续保鲜。无 Playwright 的服务器仍需用
    ``scripts/export_cookie_header.py --refresh`` 在别处生成后更新 CURATOR_COOKIE。
    """
    try:
        cookies = await context.cookies()
        if not cookies:
            return
        fpath = Path(cookie_file)
        if not fpath.is_absolute():
            fpath = BASE_DIR / fpath
        content = json.dumps(cookies, ensure_ascii=False, indent=2)
        await asyncio.to_thread(fpath.write_text, content, encoding="utf-8")
        logger.info("已刷新并写回 cookie 文件: %s（%d 个）", fpath, len(cookies))
    except Exception as e:
        logger.warning("写回 cookie 文件失败（已忽略）: %s", e)


# ── requests 降级路径 ────────────────────────────────────────────
def _fetch_pending_with_requests_retry(
    url: str, cookie_str: str, cfg: dict[str, Any]
) -> str:
    """requests 抓取；遇到登录页时强制续期一次并重试一次。

    续期不可用或失败时重新抛出原始 :class:`CookieExpiredError`，交由上层给出
    重新登录提示。
    """
    try:
        return _fetch_pending_with_requests(url, cookie_str)
    except CookieExpiredError as exc:
        if not cfg.get("cookie_refresh", True):
            raise
        refreshed = _refresh_curator_cookie(cfg, cookie_str, force=True)
        if not refreshed or refreshed == cookie_str:
            raise exc
        return _fetch_pending_with_requests(url, refreshed)


def _build_pending_session(url: str, cookie_str: str) -> requests.Session:
    """创建带 Cookie 罐的 Session，Cookie 值来自解析后的 Cookie 头。

    Steam 的鉴赏家后台会先 302 回同一 URL，同时用 Set-Cookie 轮换
    ``steamCountry`` / ``browserid`` 等 Cookie。必须用 Cookie 罐（而非固定
    ``Cookie`` 请求头），redirect 时才能带上更新后的 Cookie；否则第二次请求
    会被重定向到公开鉴赏家页面，解析不到任何待处理游戏。
    """
    session = requests.Session()
    domain = urlparse(url).hostname or "store.steampowered.com"
    for name, value in ssr.parse_cookie_header(cookie_str).items():
        session.cookies.set(name, value, domain=domain, path="/")
    return session


def _fetch_pending_with_requests(url: str, cookie_str: str) -> str:
    """通过 requests 加载 pending 页面（带 Cookie 罐，自动接收 Set-Cookie）。"""
    proxies = get_proxies()
    session = _build_pending_session(url, cookie_str)
    session.headers.update({
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:150.0) "
                       "Gecko/20100101 Firefox/150.0"),
        "Accept": "text/html, */*; q=0.01",
        "Accept-Language": "en-US,en;q=0.9",
        "X-Requested-With": "XMLHttpRequest",
        "Referer": url.replace("?ajax=1", ""),
    })

    try:
        resp = session.get(url, proxies=proxies, timeout=30,
                           verify=not bool(proxies))
        resp.raise_for_status()

        # 过期检测：检查响应是否包含登录页特征
        text_lower = resp.text.lower()
        if _is_login_page(text_lower):
            raise CookieExpiredError(
                "鉴赏家 Cookie 已过期（检测到登录页）。若已包含 steamRefresh_steam，"
                "自动续期可能失败；请重新运行 python scripts/get_curator_cookies.py "
                "获取新 Cookie")

        return resp.text
    finally:
        session.close()


def _is_login_page(html_lower: str) -> bool:
    """检测 HTML 是否属于 Steam 登录页面（而非正常 pending 页面）。"""
    # 登录页特征：title 或 URL 包含登录关键词
    for keyword in _LOGIN_TITLES:
        if keyword in html_lower:
            return True
    # 额外的: pending 页面包含 sessionid 在正常内容中，登录页没有
    if "login" in html_lower and "pending" not in html_lower:
        return True
    return False


# ── HTML 解析 ─────────────────────────────────────────────────────
def parse_pending_page(html: str) -> CheckResult:
    """解析 pending 页面 HTML，提取游戏列表和总数。"""
    soup = BeautifulSoup(html, "html.parser")
    games: list[PendingGame] = []

    # 待处理总数
    total_pending = 0
    pending_stat = soup.select_one(".pending_stat")
    if pending_stat:
        stat_text = pending_stat.get_text(strip=True)
        match = re.search(r"(\d+)", stat_text)
        if match:
            total_pending = int(match.group(1))

    # 解析每个游戏卡片
    offer_divs = soup.select("div[id^='app-ctn-']")
    for div in offer_divs:
        app_id = div["id"].replace("app-ctn-", "")

        name_el = div.select_one(".app_name")
        name = name_el.get_text(strip=True) if name_el else "未知"

        copies = 0
        name_ctn = div.select_one(".app_name_ctn")
        if name_ctn:
            full_text = name_ctn.get_text("\n", strip=True)
            copies = _parse_copies(full_text)

        expiration = ""
        if name_ctn:
            spans = name_ctn.find_all("span")
            for span in spans:
                text = span.get_text(strip=True)
                if "过期" in text or "expire" in text.lower():
                    expiration = text
                    break

        creator_message = ""
        creator_el = div.select_one(".creator_message")
        if creator_el:
            for node in list(creator_el.find_all(string=True)):
                raw = str(node)
                stripped = raw.strip()
                if stripped != raw:
                    if stripped:
                        node.replace_with(stripped)
                    else:
                        node.extract()
            for br in creator_el.find_all("br"):
                br.replace_with("\n")
            creator_message = re.sub(r"\n{3,}", "\n\n", creator_el.get_text()).strip()

        games.append(PendingGame(
            app_id=app_id, name=name, copies=copies, expiration=expiration,
            creator_message=creator_message,
        ))

    return CheckResult(total_pending=total_pending, games=games,
                       new_games=[], updated_games=[])


# ── 变化检测 ──────────────────────────────────────────────────────
def detect_changes(
    games: list[PendingGame],
    seen: dict[str, dict[str, Any]],
    track_copies: bool = False,
) -> tuple[list[PendingGame], list[PendingGame]]:
    """与已见状态比对，返回 (新增的, 份数变化的)。"""
    new: list[PendingGame] = []
    updated: list[PendingGame] = []
    for game in games:
        entry = seen.get(game.app_id)
        if entry is None:
            new.append(game)
            continue
        if track_copies:
            prev = entry.get("copies", 0)
            if prev != game.copies:
                updated.append(game)
    return new, updated


# ── 执行检查 ──────────────────────────────────────────────────────
async def run_check(*, init: bool = False) -> CheckResult:
    """执行一次完整的检查流程。"""
    cfg = await get_config_async()
    html = await fetch_pending_html(
        cfg["curator_id"], cfg["curator_name"], cfg["cookie"], cfg["cookie_file"])
    result = parse_pending_page(html)

    first_run = not await asyncio.to_thread(_is_initialized)
    if init or first_run:
        await asyncio.to_thread(
            save_seen_games,
            result.games,
            first_seen_at=_INIT_SENTINEL,
            overwrite_first_seen=init,
        )
        await asyncio.to_thread(_mark_initialized)
        # remain 同步沿用现有开关（CURATOR_SYNC_REMAIN）
        if result.games and cfg.get("sync_remain"):
            await asyncio.to_thread(sync_to_remain, result.games)
        result.new_games = []
        result.updated_games = []
        result.today_games = []
        result.baseline = True
        logger.info(
            "鉴赏家基线初始化（%s）: 游戏 %d 款已设为历史, remain 同步=%s",
            "manual init" if init else "first run",
            len(result.games),
            bool(cfg.get("sync_remain")),
        )
        return result

    seen = await asyncio.to_thread(load_seen_games)
    result.new_games, result.updated_games = detect_changes(
        result.games, seen, track_copies=False)

    # 更新 SQLite 状态，然后读取入库总数
    await asyncio.to_thread(save_seen_games, result.games)
    total_in_db = len(await asyncio.to_thread(load_seen_games))

    # 新游戏同步到 NocoDB remain 表
    if result.new_games and cfg.get("sync_remain"):
        await asyncio.to_thread(sync_to_remain, result.new_games)

    # 收集今天所有新到游戏（使用当前拉取的副本数量）
    today_ids = await asyncio.to_thread(load_today_ids)
    result.today_games = [g for g in result.games if g.app_id in today_ids]

    # 可选 ntfy 推送
    if result.new_games or result.updated_games:
        await asyncio.to_thread(maybe_ntfy, result, cfg["curator_name"])

    if not result.games:
        logger.info(
            "鉴赏家检查完成: 待处理 {}, 游戏 {} 款, 新增 {}, 累计 {}\n探测结果为空",
            result.total_pending, len(result.games), len(result.new_games),
            total_in_db,
        )
    elif result.new_games:
        logger.info(
            "鉴赏家检查完成: 待处理 {}, 游戏 {} 款, 新增 {}, 累计 {}\n最新: {}",
            result.total_pending, len(result.games), len(result.new_games),
            total_in_db, result.new_games[0].name,
        )
    else:
        logger.info(
            "鉴赏家检查完成: 待处理 {}, 游戏 {} 款, 新增 {}, 累计 {}\n无新增",
            result.total_pending, len(result.games), len(result.new_games),
            total_in_db,
        )
    return result


# ── ntfy 推送（可选）─────────────────────────────────────────────
def send_ntfy(title: str, message: str, topic: str) -> bool:
    """通过 ntfy.sh 发送推送通知。返回是否成功。"""
    payload = {
        "topic": topic,
        "title": title,
        "message": message,
        "tags": ["steam", "new"],
        "priority": 4,
    }
    headers = {"Content-Type": "application/json"}
    proxies = get_proxies()
    try:
        resp = requests.post(
            "https://ntfy.sh",
            data=json.dumps(payload),
            headers=headers,
            proxies=proxies,
            timeout=15,
            verify=not bool(proxies),
        )
        resp.raise_for_status()
        logger.info("ntfy 推送成功: %s", title)
        return True
    except requests.RequestException as e:
        logger.error("ntfy 推送失败: %s", e)
        return False


def maybe_ntfy(result: CheckResult, curator_name: str) -> None:
    """如果有 ntfy topic 配置，推送变化通知。"""
    topic = get_config().get("ntfy_topic", "")
    if not topic:
        return
    lines: list[str] = []
    for g in result.new_games:
        lines.append(f"[新增] {g.name} - {g.copies} 个副本")
    for g in result.updated_games:
        lines.append(f"[更新] {g.name} - {g.copies} 个副本")
    if not lines:
        return

    body = "\n".join(lines)
    if len(body.encode("utf-8")) > 1800:
        body = "\n".join(lines[:5])
        rest = len(lines) - 5
        if rest > 0:
            body += f"\n... 及其他 {rest} 款游戏"

    send_ntfy(
        title=f"{curator_name} 待处理副本更新",
        message=body,
        topic=topic,
    )


# ── 格式化消息 ────────────────────────────────────────────────────
def format_result(result: CheckResult, curator_name: str) -> str:
    """将检查结果格式化为 QQ 消息文本。"""
    if result.baseline:
        return (
            f"✅ 初始化完成：{curator_name}\n"
            f"已抓取 {len(result.games)} 款游戏并设为历史基线，"
            f"不再计入「今日新到」，后续只推送真正的新到游戏"
        )
    lines: list[str] = []

    if result.new_games:
        lines.append(f"📦 {curator_name} 新增待处理副本：")
        for g in result.new_games:
            lines.append(f"  🆕 {g.name}（{g.app_id}）（{g.copies} 个副本）")
        lines.append("")

    # 今日新到游戏（含本次新增，使用当前副本数）
    if result.today_games:
        lines.append(f"📋 {curator_name} 今日新到游戏：")
        for g in result.today_games:
            lines.append(f"  📅 {g.name}（{g.app_id}）（{g.copies} 个副本）")
        lines.append("")

    if result.updated_games:
        lines.append(f"🔄 {curator_name} 副本数更新：")
        for g in result.updated_games:
            lines.append(f"  🔄 {g.name}（{g.app_id}）（{g.copies} 个副本）")
        lines.append("")

    if not result.new_games and not result.updated_games and not result.today_games:
        lines.append(f"✅ {curator_name} 无新增待处理副本")
    else:
        lines.append(f"💡 共 {result.total_pending} 款游戏待处理")

    return "\n".join(lines)


# ── 查询结果格式化（只读）──────────────────────────────────────
_MAX_MESSAGE_LEN = 4000
_TRUNCATE_SUFFIX = "…（内容过长已截断）"


def _truncate(text: str, limit: int = _MAX_MESSAGE_LEN) -> str:
    """超出长度上限时截断并追加提示。"""
    if len(text) <= limit:
        return text
    return text[: limit - len(_TRUNCATE_SUFFIX)] + _TRUNCATE_SUFFIX


def format_record_detail(rec: dict[str, Any]) -> str:
    """格式化单条入库记录详情（含完整创作者留言）。"""
    message = (rec.get("creator_message") or "").strip()
    message_block = (
        f"👤 来自创作者：\n{message}"
        if message else "👤 来自创作者：（无记录）"
    )
    first_seen = rec.get("first_seen_at")
    if not first_seen:
        first_seen_label = "（未知）"
    elif str(first_seen).startswith("2000-01-01"):
        first_seen_label = "历史基线"
    else:
        first_seen_label = str(first_seen)
    text = (
        f"🎮 {rec.get('name', '未知')}（{rec.get('app_id', '')}）\n"
        f"📦 副本：{rec.get('copies', 0)}\n"
        f"📅 首次入库：{first_seen_label}\n"
        f"{message_block}"
    )
    return _truncate(text)


def _message_snippet(message: str, keyword: str, width: int = 80) -> str:
    """生成单行留言摘要；命中关键字时以关键字为中心截取。"""
    text = re.sub(r"\s+", " ", message).strip()
    if not text:
        return "（无创作者留言）"
    idx = text.lower().find(keyword.lower())
    if idx < 0:
        snippet = text[:width]
        return snippet + ("…" if len(text) > width else "")
    start = max(idx - width // 2, 0)
    end = min(start + width, len(text))
    start = max(end - width, 0)
    prefix = "…" if start > 0 else ""
    suffix = "…" if end < len(text) else ""
    return f"{prefix}{text[start:end]}{suffix}"


def format_search_results(keyword: str, rows: list[dict[str, Any]]) -> str:
    """格式化搜索结果（0 条 / 1 条详情 / 多条摘要列表）。"""
    if not rows:
        return f"❌ 未找到包含「{keyword}」的记录"
    if len(rows) == 1:
        return format_record_detail(rows[0])

    shown = rows[:8]
    lines = [f"🔍 包含「{keyword}」的入库记录："]
    for rec in shown:
        lines.append(f"  🎮 {rec.get('name', '未知')}（{rec.get('app_id', '')}）")
        lines.append(f"    {_message_snippet(rec.get('creator_message') or '', keyword)}")
    lines.append("💡 用 pending <appid> 查看完整内容")
    if len(rows) > len(shown):
        lines.append(f"… 另有 {len(rows) - len(shown)} 条未显示")
    return _truncate("\n".join(lines))


# ── 发送消息 ──────────────────────────────────────────────────────
def _split_ids(raw: str) -> list[str]:
    """将逗号分隔的 QQ 号/群号字符串拆分为列表（自动去空格、忽略空项）。"""
    return [part.strip() for part in raw.split(",") if part.strip()]


async def send_to_group(group_id: str, message: str) -> None:
    """向指定 QQ 群发送消息。"""
    try:
        if not await send_group(int(group_id), message):
            logger.warning(f"没有可用 Bot 发送群消息 (group={group_id})")
    except (TypeError, ValueError) as e:
        logger.error(f"发送群消息失败 (group={group_id}): 群号格式错误: {e}")
    except SendError as e:
        logger.error(f"发送群消息失败 (group={group_id}): {e}")


async def send_to_user(user_id: str, message: str) -> None:
    """向指定 QQ 用户发送私聊消息。"""
    try:
        if not await send_private(int(user_id), message):
            logger.warning(f"没有可用 Bot 发送私聊消息 (user={user_id})")
    except (TypeError, ValueError) as e:
        logger.error(f"发送私聊消息失败 (user={user_id}): QQ 号格式错误: {e}")
    except SendError as e:
        logger.error(f"发送私聊消息失败 (user={user_id}): {e}")


# ── 手动命令 ──────────────────────────────────────────────────────
@curator_cmd.handle()
async def handle_curator(bot, event):
    cleanup = await reaction_cleanup(bot, event)

    # 解析参数
    raw_msg = receive(event).text
    args = raw_msg.strip().split()
    sub = args[1].lower() if len(args) > 1 else ""
    is_test = sub == "test"
    is_init = sub == "init"
    is_force = is_init and len(args) > 2 and args[2].lower() == "force"
    arg_text = raw_msg.strip().split(None, 1)[1].strip() if len(args) > 1 else ""
    is_query = bool(arg_text) and sub not in ("init", "test")

    # 只读查询：不联网、不写库，未配置 cookie 也可用
    if is_query:
        try:
            # 按 idAuto 规则解析：支持多个商店链接/纯 appid，忽略普通关键字。
            appids = extract_appids(arg_text)
            if appids:
                details: list[str] = []
                missing: list[str] = []
                for appid in appids:
                    rec = await asyncio.to_thread(get_game_record, appid)
                    if rec is None:
                        missing.append(appid)
                    else:
                        details.append(format_record_detail(rec))
                if missing:
                    lines = [
                        f"❌ 未找到 appid {', '.join(missing)} 的入库记录"
                        "（只查询已入库数据，不会联网抓取，可先发送 pending 抓取一次）"
                    ]
                    if details:
                        lines.append("\n".join(details))
                    if cleanup: await cleanup()
                    await curator_cmd.finish("\n\n".join(lines))
                if cleanup: await cleanup()
                await curator_cmd.finish("\n".join(details))
            rows = await asyncio.to_thread(search_game_records, arg_text)
            if cleanup: await cleanup()
            await curator_cmd.finish(format_search_results(arg_text, rows))
        except FinishedException:
            raise
        except Exception as e:
            logger.exception("查询异常")
            if cleanup: await cleanup()
            await curator_cmd.finish(f"❌ 查询异常: {e}")

    if not await asyncio.to_thread(is_configured):
        if cleanup: await cleanup()
        await curator_cmd.finish("⚠️ 未配置 CURATOR_COOKIE_FILE 或 CURATOR_COOKIE，请先设置 .env")

    if is_init:
        if await asyncio.to_thread(_is_initialized) and not is_force:
            if cleanup: await cleanup()
            await curator_cmd.finish(
                "⚠️ 数据库已有记录，疑似非首次初始化。\n"
                "若确要重新建立基线（会把当前待处理游戏全部设为历史），"
                "请使用 pending init force",
            )
        try:
            result = await run_check(init=True)
            cfg = await get_config_async()
            if cleanup: await cleanup()
            await curator_cmd.finish(
                format_result(result, cfg["curator_name"]))
        except CookieExpiredError as e:
            if cleanup: await cleanup()
            await curator_cmd.finish(f"❌ {e}")
        except requests.RequestException as e:
            if cleanup: await cleanup()
            await curator_cmd.finish(f"❌ 网络请求失败: {e}")
        except FinishedException:
            raise
        except Exception as e:
            logger.exception("初始化异常")
            if cleanup: await cleanup()
            await curator_cmd.finish(f"❌ 初始化异常: {e}")

    if is_test:
        cfg = await get_config_async()
        # QQ 测试消息
        test_msg = (
            f"🧪 测试推送\n"
            f"鉴赏家: {cfg['curator_name']}\n"
            f"此消息表示推送配置正常"
        )
        await curator_cmd.send(test_msg)

        # ntfy 测试（如果有配置）
        ntfy_topic = cfg.get("ntfy_topic", "")
        if ntfy_topic:
            ok = await asyncio.to_thread(
                send_ntfy,
                "🧪 测试推送",
                f"鉴赏家 {cfg['curator_name']} 测试消息",
                ntfy_topic,
            )
            if cleanup: await cleanup()
            await curator_cmd.finish(
                f"ntfy 推送{'✅ 成功' if ok else '❌ 失败'}",
            )
        else:
            if cleanup: await cleanup()
            await curator_cmd.finish("ntfy 未配置，仅发送了 QQ 消息")

    # 执行检查（不再发"正在检查"，✅表情即为响应）
    try:
        result = await run_check()
        cfg = await get_config_async()
        msg = format_result(result, cfg["curator_name"])
        if cleanup: await cleanup()
        await curator_cmd.finish(msg)
    except CookieExpiredError as e:
        if cleanup: await cleanup()
        await curator_cmd.finish(f"❌ {e}")
    except requests.RequestException as e:
        if cleanup: await cleanup()
        await curator_cmd.finish(f"❌ 网络请求失败: {e}")
    except FinishedException:
        raise
    except Exception as e:
        logger.exception("检查异常")
        if cleanup: await cleanup()
        await curator_cmd.finish(f"❌ 检查异常: {e}")


# ── 定时任务：每日推送 ────────────────────────────────────────────
def _parse_check_time(time_str: str) -> list[tuple[int, int]]:
    """
    解析 'HH:MM' 或 'HH:MM,HH:MM' 格式的时间字符串。
    返回 [(hour, minute), ...] 列表。
    """
    result: list[tuple[int, int]] = []
    for part in time_str.split(","):
        part = part.strip()
        if not part:
            continue
        segments = part.split(":")
        hour = int(segments[0])
        minute = int(segments[1]) if len(segments) > 1 else 0
        result.append((hour, minute))
    return result or [(9, 0)]


async def scheduled_check():
    """定时任务：每日检查待处理副本并推送到指定群/用户。"""
    cfg = await get_config_async()
    notify_group = cfg["notify_group"]
    notify_user = cfg["notify_user"]

    if not notify_group and not notify_user:
        logger.info("CURATOR_NOTIFY_GROUP 和 CURATOR_NOTIFY_USER 均未配置，跳过定时推送")
        return

    if not await asyncio.to_thread(is_configured):
        logger.info("CURATOR_COOKIE 或 CURATOR_ID 未配置，跳过定时推送")
        return

    logger.info("定时检查：开始执行")
    try:
        result = await run_check()
        if result.baseline:
            logger.info("首跑基线初始化完成，跳过推送")
            return
        if not result.new_games and not result.updated_games and not result.today_games:
            logger.info("无变化且无今日新到游戏，跳过推送")
            return
        msg = format_result(result, cfg["curator_name"])
        for group_id in _split_ids(notify_group):
            await send_to_group(group_id, msg)
        for user_id in _split_ids(notify_user):
            await send_to_user(user_id, msg)
    except Exception as e:
        logger.exception(f"定时检查异常: {e}")
        err_msg = f"❌ 鉴赏家副本检查异常: {e}"
        for group_id in _split_ids(notify_group):
            await send_to_group(group_id, err_msg)
        for user_id in _split_ids(notify_user):
            await send_to_user(user_id, err_msg)


# ── 插件初始化 ────────────────────────────────────────────────────
_init_db()

# 注册定时任务（仅在启用时）
_cfg = get_config()
if not is_playwright_enabled():
    logger.info(
        "PLAYWRIGHT_ENABLED=false，pending 将使用 requests 模式"
        "（CURATOR_COOKIE / CURATOR_COOKIE_FILE；含 steamRefresh_steam 时自动续期）"
    )
if _cfg["enabled"]:
    check_times = _parse_check_time(_cfg["check_time"])
    for hour, minute in check_times:
        job_id = f"curator_daily_check_{hour:02d}_{minute:02d}"
        scheduler.add_job(
            scheduled_check,
            "cron",
            hour=hour,
            minute=minute,
            id=job_id,
            replace_existing=True,
            misfire_grace_time=300,
        )
    time_str = ", ".join(f"{h:02d}:{m:02d}" for h, m in check_times)
    logger.info(f"鉴赏家监控已注册，定时检查时间: {time_str}")
else:
    logger.info("鉴赏家监控未启用（CURATOR_ENABLED=false），仅支持手动 pending 命令")
