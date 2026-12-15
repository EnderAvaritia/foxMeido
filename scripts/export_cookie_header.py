"""
从鉴赏家 Cookie 文件生成 requests 可用的 Cookie 请求头，并支持自动续期。

用途：
    服务器性能不足、无法运行 Playwright 时，用另一台能跑 Playwright 的机器完成
    一次登录（拿到长期刷新令牌 ``steamRefresh_steam``），之后即可靠纯 requests
    自动续期，供 ``pending`` 鉴赏家监控以 requests 方式长期运行。

两种续期方式：
    --refresh        纯 requests 刷新令牌续期（推荐，无需 Playwright）：
                     读取 Cookie 文件中的 ``steamRefresh_steam``，调用 Steam 的
                     finalizelogin → settoken 换取新的 ``steamLoginSecure`` /
                     ``sessionid``，按原格式写回文件并输出 Cookie 请求头。
    --browser-refresh 旧行为：用 Playwright 打开鉴赏家后台并写回 cookie（需浏览器）。

用法：
    python scripts/export_cookie_header.py                       # 仅从文件生成 header
    python scripts/export_cookie_header.py --refresh             # requests 刷新令牌续期
    python scripts/export_cookie_header.py --refresh --write-env
    python scripts/export_cookie_header.py --browser-refresh     # 用 Playwright 刷新
    python scripts/export_cookie_header.py --cookie-file data/cookies/curator_playwright.json

注意：
    - 输出的 Cookie 请求头包含登录态，请勿提交到仓库或发到公开群。
    - 自动续期依赖登录时捕获到的 ``steamRefresh_steam``；缺失时请重新运行
      ``python scripts/get_curator_cookies.py`` 完成一次 Playwright 登录。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any

# 确保能在项目根目录执行
_SCRIPT_DIR = Path(__file__).resolve().parent
_PROJECT_ROOT = _SCRIPT_DIR.parent
os.chdir(_PROJECT_ROOT)
sys.path.insert(0, str(_PROJECT_ROOT))

from plugins.env_utils import _read_dotenv, get_http_proxy  # noqa: E402
from plugins.playwright_utils import build_cookie_header  # noqa: E402
from plugins import steam_session_refresh as ssr  # noqa: E402

_STEAM_DOMAINS = ("steampowered.com", "steamcommunity.com")
_LOGIN_TITLES = ("sign in", "login", "welcome to steam")


def _resolve_path(raw: str) -> Path:
    path = Path(raw)
    return path if path.is_absolute() else _PROJECT_ROOT / path


def _curator_url() -> str:
    """从 .env 读取 CURATOR_ID / CURATOR_NAME 并构造后台地址。"""
    curator_id = _read_dotenv("CURATOR_ID")
    if not curator_id:
        raise SystemExit("错误：未配置 CURATOR_ID，无法刷新鉴赏家 cookie")
    name = _read_dotenv("CURATOR_NAME")
    if name:
        from urllib.parse import quote

        return f"https://store.steampowered.com/curator/{curator_id}-{quote(name)}/admin"
    return f"https://store.steampowered.com/curator/{curator_id}/admin"


def _load_cookie_source(path: Path) -> tuple[str, Any, str]:
    """读取 Cookie 文件，返回 ``(kind, cookies, header)``。

    kind 为 ``"json"``（Playwright 数组，cookies 为列表）或 ``"text"``
    （纯 Cookie 头 / cURL，cookies 为 None，header 为规范化结果）。
    """
    if not path.is_file():
        raise SystemExit(
            f"错误：cookie 文件不存在: {path}\n"
            "请先运行 python scripts/get_curator_cookies.py 获取")
    try:
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as e:
        raise SystemExit(f"错误：读取 cookie 文件失败: {path} ({e})")

    try:
        data = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        data = None
    if isinstance(data, list):
        return "json", data, build_cookie_header(data)

    try:
        header = ssr.extract_cookie(text)
        ssr.validate_cookie_header(header)
    except ssr.CookieHeaderError as e:
        raise SystemExit(f"错误：Cookie 文件内容不可用: {path} ({e})")
    if not header or "=" not in header:
        raise SystemExit(
            f"错误：cookie 文件既不是 JSON 数组，也不是有效 Cookie 文本: {path}")
    return "text", None, header


def _load_cookies(path: Path) -> list:
    """浏览器刷新专用：读取 Playwright 格式 JSON 数组。"""
    kind, cookies, _ = _load_cookie_source(path)
    if kind != "json":
        raise SystemExit(
            "错误：--browser-refresh 需要 Playwright 格式的 cookie JSON 数组，"
            f"当前文件不是 JSON: {path}")
    return cookies


def _is_login_page(title: str, url: str) -> bool:
    title_lower = title.strip().lower()
    if "login" in url.lower():
        return True
    return any(keyword in title_lower for keyword in _LOGIN_TITLES)


def browser_refresh_cookie_file(path: Path, url: str) -> list:
    """用 Playwright 打开鉴赏家后台，确认登录态有效后把刷新过的 cookie 写回文件。"""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        raise SystemExit(
            "错误：未安装 playwright。请运行：\n"
            "  pip install playwright && playwright install chromium")

    cookies = _load_cookies(path)
    proxy = get_http_proxy()
    ctx_kwargs = {"proxy": {"server": proxy}} if proxy else {}

    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(headless=True)
        except Exception as e:
            raise SystemExit(
                f"错误：Playwright 浏览器启动失败: {e}\n"
                "请确认已执行 playwright install chromium")
        try:
            context = browser.new_context(**ctx_kwargs)
            context.add_cookies(cookies)
            page = context.new_page()
            print(f"[refresh] 正在打开鉴赏家后台: {url}")
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
            title = page.title()
            if _is_login_page(title, page.url):
                raise SystemExit(
                    "错误：cookie 已过期（被重定向到登录页）。\n"
                    "请先运行 python scripts/get_curator_cookies.py 重新登录")
            new_cookies = context.cookies()
            ssr.atomic_write(
                path,
                json.dumps(new_cookies, ensure_ascii=False, indent=2) + "\n",
            )
            print(f"[refresh] 已写回 {len(new_cookies)} 个 cookie → {path}")
            return new_cookies
        finally:
            browser.close()


def token_refresh_cookie_file(path: Path) -> tuple[Any, str]:
    """用 requests + ``steamRefresh_steam`` 续期，并按原格式写回文件。

    Returns:
        ``(cookies, header)``：JSON 文件时 cookies 为更新后的列表，否则为 None；
        header 为合并后的 Cookie 请求头。
    """
    kind, cookies, header = _load_cookie_source(path)
    refresh_cookie = ssr.extract_refresh_cookie(header)
    if not refresh_cookie:
        raise SystemExit(
            "错误：Cookie 中缺少 steamRefresh_steam，无法自动续期。\n"
            "请重新运行 python scripts/get_curator_cookies.py 完成一次浏览器登录"
            "（脚本会自动捕获刷新令牌）。")

    proxy = get_http_proxy() or None
    try:
        result = ssr.refresh_store_session(refresh_cookie, proxy=proxy)
    except ssr.RefreshError as e:
        raise SystemExit(f"错误：自动续期失败：{e}")

    pairs = ssr.parse_cookie_header(result.cookie)
    access_cookie = pairs.get(ssr.STORE_COOKIE_NAME, "")
    if not access_cookie:
        raise SystemExit("错误：自动续期未返回新的 steamLoginSecure，请重新登录")
    sessionid = pairs.get("sessionid", "")
    merged = ssr.merge_store_cookie(
        header,
        access_cookie=access_cookie,
        sessionid=sessionid,
        refresh_cookie=result.refresh_cookie,
    )

    if kind == "json" and isinstance(cookies, list):
        updated = ssr.update_cookie_list(
            cookies,
            access_cookie=access_cookie,
            sessionid=sessionid,
            refresh_cookie=result.refresh_cookie,
            expires_at=result.expires_at,
        )
        ssr.atomic_write(
            path, json.dumps(updated, ensure_ascii=False, indent=2) + "\n")
        cookies = updated
    else:
        ssr.atomic_write(path, merged + "\n")
        cookies = None

    print(f"[refresh] 已用刷新令牌续期并写回 → {path}")
    expires_at = result.expires_at or ssr.cookie_expires_at(merged)
    _print_header_expiry(expires_at)
    return cookies, merged


def _print_header_expiry(expires_at: int) -> None:
    """打印访问令牌的过期时间。"""
    if expires_at <= 0:
        print("[expiry] 未能解析新令牌的过期时间（由 Steam 服务端决定失效）")
        return
    remaining = expires_at - time.time()
    if remaining <= 0:
        print("[expiry] 新令牌已过期（请立即重试）")
    else:
        print(f"[expiry] 新 steamLoginSecure 约 {remaining / 86400:.1f} 天后失效")


def _print_expiry(cookies: list[dict]) -> None:
    """打印 Steam 相关 cookie 中最早的过期时间，便于判断何时需要重跑。"""
    now = time.time()
    expiries: list[tuple[str, float]] = []
    for cookie in cookies:
        domain = str(cookie.get("domain", "")).lower()
        if not any(keyword in domain for keyword in _STEAM_DOMAINS):
            continue
        expires = cookie.get("expires")
        if isinstance(expires, (int, float)) and not isinstance(expires, bool) and expires > 0:
            expiries.append((str(cookie.get("name", "")), float(expires)))
    if not expiries:
        print("[expiry] 未找到带过期时间的 Steam cookie（session cookie 由服务端决定失效）")
        return
    name, expires = min(expiries, key=lambda item: item[1])
    remaining = expires - now
    if remaining <= 0:
        print(f"[expiry] {name} 已过期")
    else:
        print(f"[expiry] 最早过期的是 {name}，约 {remaining / 86400:.1f} 天后失效")


def _write_env(header: str) -> None:
    """把 Cookie 请求头写入项目根目录 .env 的 CURATOR_COOKIE。"""
    env_path = _PROJECT_ROOT / ".env"
    if not env_path.is_file():
        raise SystemExit(f"错误：未找到 {env_path}")
    text = env_path.read_text(encoding="utf-8")
    line = f"CURATOR_COOKIE={header}"
    pattern = re.compile(r"^\s*CURATOR_COOKIE\s*=.*$", re.MULTILINE)
    if pattern.search(text):
        text = pattern.sub(lambda _m: line, text, count=1)
    else:
        if not text.endswith("\n"):
            text += "\n"
        text += line + "\n"
    env_path.write_text(text, encoding="utf-8")
    print(f"[env] 已更新 {env_path} 的 CURATOR_COOKIE")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="从鉴赏家 Cookie 文件生成 requests 用的 Cookie 请求头（支持自动续期）")
    parser.add_argument(
        "--cookie-file",
        default="",
        help="Cookie 文件路径（JSON 数组或 Cookie 头文本；默认读取 CURATOR_COOKIE_FILE）")
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="用 steamRefresh_steam 通过 requests 自动续期并写回文件（推荐，无需 Playwright）")
    parser.add_argument(
        "--browser-refresh",
        action="store_true",
        help="旧行为：用 Playwright 打开鉴赏家后台刷新 cookie（需要浏览器）")
    parser.add_argument(
        "--write-env",
        action="store_true",
        help="把生成的 Cookie 请求头写入 .env 的 CURATOR_COOKIE")
    parser.add_argument(
        "--out",
        default="",
        help="可选：把 Cookie 请求头写入指定文件（例如交给服务器部署流程）")
    args = parser.parse_args()

    if args.refresh and args.browser_refresh:
        raise SystemExit("错误：--refresh 与 --browser-refresh 不能同时使用")

    raw_path = args.cookie_file or _read_dotenv("CURATOR_COOKIE_FILE")
    if not raw_path:
        raise SystemExit(
            "错误：未配置 CURATOR_COOKIE_FILE，请用 --cookie-file 指定 cookie 文件路径")
    cookie_path = _resolve_path(raw_path)

    cookies: Any = None
    if args.refresh:
        cookies, header = token_refresh_cookie_file(cookie_path)
    elif args.browser_refresh:
        cookies = browser_refresh_cookie_file(cookie_path, _curator_url())
        header = build_cookie_header(cookies)
    else:
        kind, cookies, header = _load_cookie_source(cookie_path)
        if kind != "json":
            cookies = None

    if not header:
        raise SystemExit(
            "错误：未能从 cookie 文件生成 Cookie 请求头（文件为空或缺少 Steam cookie）")

    if isinstance(cookies, list):
        _print_expiry(cookies)
    if args.out:
        out_path = _resolve_path(args.out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(header + "\n", encoding="utf-8")
        print(f"[out] 已写入 {out_path}")
    if args.write_env:
        _write_env(header)

    print()
    print("=" * 72)
    print("CURATOR_COOKIE=（复制下一行到服务器 .env；内含登录态，切勿泄露）")
    print(header)
    print("=" * 72)
    print()
    if args.refresh:
        print("提示：已自动续期。带有 steamRefresh_steam 的服务器可持续续期，"
              "无需再次手动更新。")
    elif args.browser_refresh:
        print("提示：已用 Playwright 刷新。若服务器无法运行 Playwright，"
              "可直接部署该 Cookie 头；此后可用 --refresh 自动续期。")
    else:
        print("提示：无 Playwright 的服务器可用 --refresh 以刷新令牌自动续期。")


if __name__ == "__main__":
    main()
