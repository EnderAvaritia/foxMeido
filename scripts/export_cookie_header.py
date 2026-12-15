"""
从 Playwright 格式 cookie JSON 生成 requests 可用的 Cookie 请求头。

用途：
    服务器性能不足、无法运行 Playwright 时，用另一台能跑 Playwright 的机器
    生成 ``CURATOR_COOKIE``（Cookie 请求头），供 ``pending`` 鉴赏家监控以
    requests 方式运行。

流程（推荐）：
    1. 在能运行 Playwright 的机器上执行：
           python scripts/export_cookie_header.py --refresh
       （用现有 CURATOR_COOKIE_FILE 打开鉴赏家后台，确认未过期后把刷新过的
        cookie 写回文件，并输出 Cookie 请求头）
    2. 把输出的 Cookie 请求头复制到服务器的 .env：
           CURATOR_COOKIE=<输出的整行>
       或直接在本机执行 --write-env 自动更新本地 .env。

用法：
    python scripts/export_cookie_header.py                  # 仅从文件生成 header
    python scripts/export_cookie_header.py --refresh        # 先用 Playwright 刷新文件
    python scripts/export_cookie_header.py --refresh --write-env
    python scripts/export_cookie_header.py --cookie-file data/cookies/curator_playwright.json

注意：
    - 输出的 Cookie 请求头包含登录态，请勿提交到仓库或发到公开群。
    - cookie 无法永久续期；有效期由 Steam 服务端决定。建议定期重跑本脚本，
      或让能运行 Playwright 的机器持续运行 bot（抓取成功后会自动写回 cookie 文件）。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path

# 确保能在项目根目录执行
_SCRIPT_DIR = Path(__file__).resolve().parent
_PROJECT_ROOT = _SCRIPT_DIR.parent
os.chdir(_PROJECT_ROOT)
sys.path.insert(0, str(_PROJECT_ROOT))

from plugins.env_utils import _read_dotenv, get_http_proxy  # noqa: E402
from plugins.playwright_utils import build_cookie_header  # noqa: E402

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


def _load_cookies(path: Path) -> list:
    if not path.is_file():
        raise SystemExit(
            f"错误：cookie 文件不存在: {path}\n"
            "请先运行 python scripts/get_curator_cookies.py 获取")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise SystemExit(f"错误：读取 cookie 文件失败: {path} ({e})")
    if not isinstance(data, list):
        raise SystemExit(f"错误：cookie 文件格式不正确（需要 JSON 数组）: {path}")
    return data


def _is_login_page(title: str, url: str) -> bool:
    title_lower = title.strip().lower()
    if "login" in url.lower():
        return True
    return any(keyword in title_lower for keyword in _LOGIN_TITLES)


def refresh_cookie_file(path: Path, url: str) -> list:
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
            path.write_text(
                json.dumps(new_cookies, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            print(f"[refresh] 已写回 {len(new_cookies)} 个 cookie → {path}")
            return new_cookies
        finally:
            browser.close()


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
        description="从 Playwright cookie JSON 生成 requests 用的 Cookie 请求头")
    parser.add_argument(
        "--cookie-file",
        default="",
        help="Playwright 格式 cookie JSON 路径（默认读取 CURATOR_COOKIE_FILE）")
    parser.add_argument(
        "--refresh",
        action="store_true",
        help="先用 Playwright 打开鉴赏家后台并写回刷新后的 cookie")
    parser.add_argument(
        "--write-env",
        action="store_true",
        help="把生成的 Cookie 请求头写入 .env 的 CURATOR_COOKIE")
    parser.add_argument(
        "--out",
        default="",
        help="可选：把 Cookie 请求头写入指定文件（例如交给服务器部署流程）")
    args = parser.parse_args()

    raw_path = args.cookie_file or _read_dotenv("CURATOR_COOKIE_FILE")
    if not raw_path:
        raise SystemExit(
            "错误：未配置 CURATOR_COOKIE_FILE，请用 --cookie-file 指定 cookie JSON 路径")
    cookie_path = _resolve_path(raw_path)

    if args.refresh:
        cookies = refresh_cookie_file(cookie_path, _curator_url())
    else:
        cookies = _load_cookies(cookie_path)

    header = build_cookie_header(cookies)
    if not header:
        raise SystemExit(
            "错误：未能从 cookie 文件生成 Cookie 请求头（文件为空或缺少 Steam cookie）")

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
    print("提示：无 Playwright 的服务器无法自行续期，请在 cookie 过期前重跑本脚本。")


if __name__ == "__main__":
    main()
