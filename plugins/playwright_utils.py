"""
playwright_utils.py - 共享 Playwright 工具

集中管理 Playwright 浏览器/页面创建逻辑，避免 5+ 个文件中重复 init_playwright。
各调用方自行管理模块级缓存，支持可选视口尺寸。

全局缓存 browser（浏览器进程），但每次截图创建新 page 以避免并发冲突。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from datetime import datetime

import requests
from bs4 import BeautifulSoup
from playwright.async_api import async_playwright
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeout

from plugins.env_utils import get_http_proxy, get_proxies, _read_dotenv
from plugins.error_logger import log_error
from plugins.steam_session_refresh import (
    CookieHeaderError,
    extract_cookie as _extract_cookie_text,
    validate_cookie_header as _validate_cookie_header,
)

# Playwright Cookie JSON 中视为"Steam 相关"的域名关键字（用于转 Cookie 请求头）
_STEAM_COOKIE_DOMAINS = ("steampowered.com", "steamcommunity.com")

# 全局浏览器实例（模块级缓存，只启动一次）
_playwright = None
_browser = None
_browser_lock: asyncio.Lock | None = None
_shutdown_registered = False

# Playwright Cookie 文件路径（懒加载）
_cookie_file_path: str | None = None
# 无头模式缓存（懒加载）
_headless_cache: bool | None = None
# Playwright 启用状态缓存（懒加载）
_playwright_enabled_cache: bool | None = None


def _get_cookie_file_path() -> str:
    """读取 PLAYWRIGHT_COOKIE_FILE（os.environ → .env 兜底，兼容 ``KEY = value``）。"""
    global _cookie_file_path
    if _cookie_file_path is not None:
        return _cookie_file_path
    _cookie_file_path = _read_dotenv("PLAYWRIGHT_COOKIE_FILE")
    return _cookie_file_path


def _cookie_domain_priority(domain: str) -> int:
    """返回 Cookie 域在 store 优先策略下的优先级（数值越大越优先）。

    Steam 会按域下发不同的 ``steamLoginSecure``：鉴赏家后台
    ``curator/{id}/admin/*`` 只认 store 作用域的值，若按“后者覆盖”取值可能
    取到 community / login 域的令牌，导致后台被重定向到公开页。
    """
    domain = str(domain or "").lower()
    if "store.steampowered.com" in domain:
        return 3
    if domain in (".steampowered.com", "steampowered.com"):
        return 2
    if "steampowered.com" in domain:
        return 1
    return 0


def build_cookie_header(
    cookies: list[dict],
    domain_keywords: tuple[str, ...] = _STEAM_COOKIE_DOMAINS,
) -> str:
    """
    将 Playwright cookie JSON（``list[dict]``）转换为 requests 用的 Cookie 请求头。

    规则：
    - name / value 必须为非空字符串，否则跳过；
    - 只保留 ``domain``（小写，可带前缀 "."）命中任一关键字（子串匹配）的 cookie；
      ``domain_keywords`` 为空时保留全部；
    - 跳过已过期的 cookie（``expires`` 为正数且早于当前时间）；
      ``expires`` 缺失 / -1 / 0 视为 session cookie，保留；
    - 同名 cookie 按域优先级择值：``store.steampowered.com`` 最高，其次
      ``.steampowered.com`` / ``steampowered.com``，再次其他 ``*steampowered.com``；
      同优先级内后者覆盖前者。输出顺序按名称首次出现的先后。

    Returns:
        str: 形如 ``"name1=value1; name2=value2"`` 的 Cookie 头；无可用项返回空串。
    """
    best: dict[str, tuple[int, str]] = {}
    now = time.time()
    for cookie in cookies:
        if not isinstance(cookie, dict):
            continue
        name = cookie.get("name")
        value = cookie.get("value")
        if not isinstance(name, str) or not name:
            continue
        if not isinstance(value, str) or not value:
            continue
        if domain_keywords:
            domain = str(cookie.get("domain", "")).lower()
            if not any(keyword in domain for keyword in domain_keywords):
                continue
        else:
            domain = str(cookie.get("domain", ""))
        expires = cookie.get("expires")
        if isinstance(expires, (int, float)) and not isinstance(expires, bool):
            if expires > 0 and expires < now:
                # 已过期
                continue
        priority = _cookie_domain_priority(domain)
        current = best.get(name)
        # 同优先级时值更新为最后一次出现，位置保持首次插入的先后
        if current is None or priority >= current[0]:
            best[name] = (priority, value)
    return "; ".join(f"{name}={value}" for name, (_, value) in best.items())


def cookie_file_to_header(
    rel_path: str | None = None,
    domain_keywords: tuple[str, ...] = _STEAM_COOKIE_DOMAINS,
) -> str:
    """
    读取 Cookie 文件并转换为 requests 用的 Cookie 请求头。

    支持两种文件格式：

    - Playwright 风格 JSON 数组：按域优先级转换（原行为）；
    - 纯文本 Cookie 请求头：直接当作 Cookie 文本，兼容 ``Cookie:`` 前缀与
      cURL 形式，规范化并校验后返回。

    Args:
        rel_path: Cookie 文件路径。相对路径按项目根目录解析，绝对路径按原样使用；
                  为 None/空时使用 PLAYWRIGHT_COOKIE_FILE。
        domain_keywords: 只保留 domain 命中这些关键字的 cookie（空表示全部）。

    Returns:
        str: Cookie 请求头；路径缺失 / 文件不存在 / 内容无效时返回空串
        （只记录错误日志，不抛异常）。
    """
    path = rel_path or _get_cookie_file_path()
    if not path:
        log_error("cookie_file_to_header", "未配置 Cookie 文件路径", exc_info=False)
        return ""
    fpath = path if os.path.isabs(path) else os.path.join(_project_root(), path)
    if not os.path.isfile(fpath):
        log_error("cookie_file_to_header", f"Cookie 文件不存在: {fpath}", exc_info=False)
        return ""
    try:
        with open(fpath, "r", encoding="utf-8-sig") as f:
            text = f.read()
    except (OSError, UnicodeDecodeError) as e:
        log_error("cookie_file_to_header", f"读取 Cookie 文件失败: {fpath} {e}")
        return ""

    # 先尝试 JSON 数组（Playwright 格式），失败则按纯文本 Cookie 头处理
    try:
        cookies = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        cookies = None
    if isinstance(cookies, list):
        return build_cookie_header(cookies, domain_keywords)

    try:
        header = _extract_cookie_text(text)
        _validate_cookie_header(header)
    except CookieHeaderError as e:
        log_error("cookie_file_to_header", f"Cookie 文本不可用: {fpath} {e}")
        return ""
    if not header or "=" not in header:
        log_error(
            "cookie_file_to_header",
            f"Cookie 文件既不是 JSON 数组，也不是有效 Cookie 文本: {fpath}",
            exc_info=False,
        )
        return ""
    return header


def get_headless() -> bool:
    """
    读取 PLAYWRIGHT_HEADLESS（os.environ → .env 兜底，兼容 ``KEY = value``）。
    默认 True（无头模式），设为 false 可看到浏览器窗口用于调试。
    """
    global _headless_cache
    if _headless_cache is not None:
        return _headless_cache
    raw = _read_dotenv("PLAYWRIGHT_HEADLESS")
    _headless_cache = raw.strip().lower() not in ("false", "0", "no")
    return _headless_cache


def is_playwright_enabled() -> bool:
    """
    读取 PLAYWRIGHT_ENABLED（os.environ → .env 兜底，兼容 ``KEY = value``）。
    默认 True（启用 Playwright 截图）。
    设为 false 时，所有功能改用 requests / API 回落，不再启动浏览器。
    """
    global _playwright_enabled_cache
    if _playwright_enabled_cache is not None:
        return _playwright_enabled_cache
    raw = _read_dotenv("PLAYWRIGHT_ENABLED")
    _playwright_enabled_cache = raw.strip().lower() not in ("false", "0", "no")
    return _playwright_enabled_cache


def _project_root() -> str:
    """获取项目根目录（此文件位于 plugins/ 下，往上级 1 层）。"""
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _get_log_dir() -> str:
    """获取日志目录（与 error_logger 一致）。"""
    logs_dir = os.path.join(_project_root(), "log")
    os.makedirs(logs_dir, exist_ok=True)
    return logs_dir


async def _save_failure_screenshot(page, label: str) -> str | None:
    """
    截图失败时，尝试保存当前页面可见内容用于调试。

    保存到 ``logs/failed_screenshot_<label>_<时间戳>.png``。
    page 必须仍是可用状态（未关闭）。

    Args:
        page: Playwright page 实例（仍在打开状态）。
        label: 标识来源，如 ``"take_app_screenshot"`` / ``"id"``。

    Returns:
        str | None: 保存的文件路径，失败则 None。
    """
    try:
        fallback_bytes = await page.screenshot(timeout=15000)
        now = datetime.now()
        ts = now.strftime("%Y%m%d_%H%M%S")
        fname = f"failed_screenshot_{label}_{ts}_{now.microsecond:06d}.png"
        fpath = os.path.join(_get_log_dir(), fname)

        def _write() -> None:
            with open(fpath, "wb") as f:
                f.write(fallback_bytes)

        await asyncio.to_thread(_write)
        log_error("_save_failure_screenshot", f"失败快照已保存: {fpath}", exc_info=False)
        return fpath
    except Exception as e2:
        log_error("_save_failure_screenshot", f"保存失败截图也出错了: {e2}")
        return None


async def load_cookie_file(context) -> None:
    """
    从 JSON 文件加载 Playwright cookie 到指定 context。

    JSON 格式为数组，每项需包含 name / value / domain / path，
    可选 httpOnly / secure / sameSite / expires。
    参考 data/cookies/steam_playwright.json.example。

    如果未配置 PLAYWRIGHT_COOKIE_FILE 或文件不存在，静默跳过。
    """
    cookie_file = _get_cookie_file_path()
    if not cookie_file:
        return
    fpath = os.path.join(_project_root(), cookie_file)
    if not os.path.isfile(fpath):
        log_error("load_cookie_file", f"Cookie 文件不存在: {fpath}", exc_info=False)
        return
    try:
        with open(fpath, "r", encoding="utf-8") as f:
            cookies = json.load(f)
        if not isinstance(cookies, list):
            log_error("load_cookie_file", f"Cookie 文件格式错误：需要 JSON 数组，得到 {type(cookies).__name__}")
            return
        await context.add_cookies(cookies)
        print(f"[playwright] 已加载 {len(cookies)} 个 cookie")
    except json.JSONDecodeError as e:
        log_error("load_cookie_file", f"Cookie 文件 JSON 解析失败: {e}")
    except Exception as e:
        log_error("load_cookie_file", f"Cookie 加载异常: {e}")


def _get_browser_lock() -> asyncio.Lock:
    """惰性获取浏览器启动锁（避免并发首次启动竞态）。"""
    global _browser_lock
    if _browser_lock is None:
        _browser_lock = asyncio.Lock()
    return _browser_lock


def _register_shutdown_once() -> None:
    """注册进程关闭时清理浏览器。"""
    global _shutdown_registered
    if _shutdown_registered:
        return
    try:
        from nonebot import get_driver

        get_driver().on_shutdown(close_browser)
        _shutdown_registered = True
    except Exception:  # noqa: BLE001 - 测试或脚本环境没有 NoneBot driver
        pass


async def close_browser() -> None:
    """关闭全局浏览器与 Playwright 进程，并清空缓存。"""
    global _playwright, _browser
    lock = _get_browser_lock()
    async with lock:
        browser, playwright = _browser, _playwright
        _browser = None
        _playwright = None
    if browser is not None:
        try:
            await browser.close()
        except Exception as exc:  # noqa: BLE001 - 关闭失败只记录
            log_error("close_browser", f"关闭浏览器失败: {exc}", exc_info=False)
    if playwright is not None:
        try:
            await playwright.stop()
        except Exception as exc:  # noqa: BLE001
            log_error("close_browser", f"停止 Playwright 失败: {exc}", exc_info=False)


async def ensure_browser():
    """确保浏览器已启动（全局缓存 + 并发安全，多次调用只启动一次）。"""
    global _playwright, _browser
    if not is_playwright_enabled():
        # 全局杀开关：禁用时绝不启动浏览器（create_context / create_page 也会因此返回 None）
        return False
    if _browser is not None:
        try:
            if _browser.is_connected():
                return True
        except Exception:  # noqa: BLE001 - 兼容 fake browser
            return True
        _browser = None

    lock = _get_browser_lock()
    async with lock:
        if _browser is not None:
            try:
                if _browser.is_connected():
                    return True
            except Exception:  # noqa: BLE001
                return True
            _browser = None
        try:
            _playwright = await async_playwright().start()
            _browser = await _playwright.chromium.launch(headless=get_headless())
            _register_shutdown_once()
            return True
        except Exception as e:
            log_error("ensure_browser", f"浏览器启动失败: {e}")
            if _playwright is not None:
                try:
                    await _playwright.stop()
                except Exception:  # noqa: BLE001
                    pass
            _playwright = None
            _browser = None
            return False


async def create_context(
    viewport_size: dict | None = None,
    cookie_file: str | None = None,
    load_cookie: bool = True,
) -> object | None:
    """
    从全局浏览器创建一个独立上下文（含代理配置），可选加载指定 cookie 文件。

    调用方负责关闭 context（``await context.close()``）。
    并发安全 —— 各请求使用不同 context 实例。

    Args:
        viewport_size: 可选视口尺寸。
        cookie_file: 可选的 cookie 文件相对路径（项目根目录相对）。
                     不设则按 PLAYWRIGHT_COOKIE_FILE 加载。
        load_cookie: 是否加载 cookie。锁区兜底截图需要匿名访问美区页时
                     传 False，避免账号所属区域把页面拉回不可见区域。

    Returns:
        BrowserContext | None
    """
    if not await ensure_browser():
        return None
    try:
        ctx_kwargs = {}
        proxy = get_http_proxy()
        if proxy:
            ctx_kwargs["proxy"] = {"server": proxy}
        context = await _browser.new_context(**ctx_kwargs)
        if load_cookie:
            if cookie_file:
                await _load_cookie_from_file(context, cookie_file)
            else:
                await load_cookie_file(context)
        return context
    except Exception as e:
        log_error("create_context", f"上下文创建失败: {e}")
        return None


async def _load_cookie_from_file(context, rel_path: str) -> None:
    """从指定相对路径加载 cookie JSON 到 context。"""
    fpath = os.path.join(_project_root(), rel_path)
    if not os.path.isfile(fpath):
        log_error("_load_cookie_from_file", f"Cookie 文件不存在: {fpath}", exc_info=False)
        return
    try:
        with open(fpath, "r", encoding="utf-8") as f:
            cookies = json.load(f)
        if not isinstance(cookies, list):
            log_error("_load_cookie_from_file",
                      f"Cookie 文件格式错误：需要 JSON 数组，得到 {type(cookies).__name__}")
            return
        await context.add_cookies(cookies)
        print(f"[playwright] 已加载 {len(cookies)} 个 cookie（{rel_path}）")
    except json.JSONDecodeError as e:
        log_error("_load_cookie_from_file", f"Cookie 文件 JSON 解析失败: {e}")
    except Exception as e:
        log_error("_load_cookie_from_file", f"Cookie 加载异常: {e}")


async def create_page(viewport_size: dict | None = None, load_cookie: bool = True):
    """
    从全局浏览器创建一个新页面（含代理配置）。

    每次调用返回独立 page，用完请调用方关闭。
    并发安全 —— 各请求使用不同 page 实例。

    Args:
        viewport_size: 可选视口尺寸，例如 {"width": 800, "height": 19200}。
        load_cookie: 是否加载 cookie。锁区兜底截图需要匿名访问美区页时
                     传 False，避免账号所属区域把页面拉回不可见区域。

    Returns:
        page | None
    """
    if not await ensure_browser():
        return None
    try:
        ctx_kwargs = {}
        proxy = get_http_proxy()
        if proxy:
            ctx_kwargs["proxy"] = {"server": proxy}
        context = await _browser.new_context(**ctx_kwargs)
        if load_cookie:
            await load_cookie_file(context)
        page = await context.new_page()
        if viewport_size:
            await page.set_viewport_size(viewport_size)
        return page
    except Exception as e:
        log_error("create_page", f"页面创建失败: {e}")
        return None


async def create_browser_page(
    viewport_size: dict | None = None,
) -> tuple:
    """
    创建 Playwright 浏览器和页面实例（旧接口，保留兼容）。

    建议新代码直接用 ensure_browser() + create_page()。

    Args:
        viewport_size: 可选视口尺寸，例如 {"width": 800, "height": 19200}。

    Returns:
        (browser, page) 元组。失败时返回 (None, None)。
    """
    try:
        if not await ensure_browser():
            return None, None
        page = await create_page(viewport_size)
        if page is None:
            return None, None
        return _browser, page
    except Exception as e:
        log_error("create_browser_page", f"初始化失败: {e}")
        return None, None


async def _navigate_with_age_gate(
    page,
    url: str,
    wait_after_nav: float = 0,
    wait_after_age_gate: float = 0,
) -> bool:
    """
    导航到 URL 并处理 Steam 年龄验证。

    Args:
        page: Playwright page 实例。
        url: 目标 URL。
        wait_after_nav: 导航后额外等待时间（秒），用于页面渲染。
        wait_after_age_gate: 年龄验证后额外等待时间（秒）。

    Returns:
        True 表示成功，False 表示页面不存在/跳转失败。
    """
    print(f"[screenshot] 开始导航: {url}")
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=60000)
    except Exception as e:
        log_error("_navigate_with_age_gate", f"页面跳转失败: {url} {e}")
        return False

    print("[screenshot] 导航完成")
    if wait_after_nav:
        await page.wait_for_timeout(wait_after_nav)

    try:
        title = await page.title()
        print(f"[screenshot] 页面标题: {title}")
        if title == "Welcome to Steam":
            return False

        if await page.query_selector('//a[@id="view_product_page_btn"]'):
            print("[screenshot] 年龄验证")
            await page.click('//select[@name="ageYear"]')
            await page.select_option('//select[@name="ageYear"]', '1900')
            await page.click('//a[@id="view_product_page_btn"]')
            if wait_after_age_gate:
                await page.wait_for_timeout(wait_after_age_gate)
    except Exception as e:
        log_error("_navigate_with_age_gate", f"页面处理异常: {url} {e}")
        return False

    return True


async def _screenshot_element(page, xpath: str) -> bytes | None:
    """
    截取页面中指定 XPath 元素的截图。

    若元素截图失败，自动尝试保存当前页面的完整快照到 logs/ 以便调试。
    """
    try:
        return await page.locator(f'xpath={xpath}').screenshot()
    except PlaywrightTimeout:
        log_error("_screenshot_element", f"元素截图超时: {xpath}")
        await _save_failure_screenshot(page, "screenshot_element_timeout")
        return None
    except PlaywrightError as e:
        msg = e.message if hasattr(e, 'message') else str(e)
        log_error("_screenshot_element", f"元素截图失败: {msg}")
        await _save_failure_screenshot(page, "screenshot_element_error")
        return None


async def take_app_screenshot(appid: str) -> bytes | None:
    """
    Steam 游戏详情页截图（glance_ctn 区域）。

    自动处理年龄验证，失败/不存在返回 None。
    并发安全 —— 每次调用创建独立 page。

    锁区兜底：默认区域（带 cookie）页面拿不到 glance_ctn 时，
    改用匿名 + cc=us 的美区页面重试一次，让国区未上架的游戏也能截到详情。

    当 PLAYWRIGHT_ENABLED=false 时，跳过 Playwright，
    直接改用 Steam Store API 截图作为回落。
    """
    print(f"[screenshot] take_app_screenshot: appid={appid}")
    if not is_playwright_enabled():
        from plugins.steam_utils import get_header_image_bytes

        return await asyncio.to_thread(get_header_image_bytes, appid)
    if not await ensure_browser():
        return None

    # 候选 URL：先默认区域（带登录 cookie），失败后美区匿名兜底
    candidates: list[tuple[str, bool]] = [
        (f"https://store.steampowered.com/app/{appid}/_/?l=schinese", True),
        (f"https://store.steampowered.com/app/{appid}/_/?cc=us&l=schinese", False),
    ]
    for index, (url, load_cookie) in enumerate(candidates):
        is_last = index == len(candidates) - 1
        if load_cookie:
            print(f"[screenshot] 尝试默认区域: {url}")
        else:
            print(f"[screenshot] 默认区域未截到，改用美区匿名兜底: {url}")
        page = await create_page(load_cookie=load_cookie)
        if not page:
            continue
        try:
            if not await _navigate_with_age_gate(page, url):
                if is_last:
                    await _save_failure_screenshot(page, f"take_app_screenshot_{appid}")
                continue
            # 先探测元素是否存在，避免"页面可开但无价格区（锁区）"误报截图失败
            glance_ctn = page.locator('xpath=//div[@class="glance_ctn"]')
            if await glance_ctn.count() == 0:
                if is_last:
                    await _save_failure_screenshot(page, f"take_app_screenshot_{appid}")
                continue
            print("[screenshot] 开始截图 glance_ctn")
            pic = await _screenshot_element(page, '//div[@class="glance_ctn"]')
            if pic is not None:
                return pic
        finally:
            await page.context.close()
            print("[screenshot] 页面已关闭")
    return None


# 发行商页面游戏区选择器（按优先级尝试，附各自等待超时/毫秒）。
#
# Steam 已把发行商页面从旧的 #RecommendationsRows 布局迁移到 content-hub
# 新布局：游戏渲染进 .SaleBackgroundCtn 内的 SaleSection_* 区块，由
# saleaction/ajaxgetsaledynamicappquery 异步加载（旧选择器已全部失效）。
# 因此优先等待新布局，再回退旧布局，最后兜底到页面内容总容器。
_PUBLISHER_GAME_SELECTORS: list[tuple[str, int]] = [
    ('xpath=//div[contains(@class,"SaleBackgroundCtn")]', 15000),
    ('xpath=//div[@id="RecommendationsRows"]', 4000),
    ('xpath=//div[@id="responsive_page_template_content"]', 4000),
]


async def _wait_for_images_loaded(
    locator,
    timeout_ms: int = 12000,
    settle_ms: int = 1200,
    empty_grace_ms: int = 4000,
) -> None:
    """
    等待元素内的图片加载完成并趋于稳定（尽力而为，超时即返回）。

    Steam content-hub 的游戏胶囊是异步渲染的：容器一可见时内部往往一张
    图片都没有，稍后才挂载 ``img`` 并发起加载。若仅等待元素可见就截图，
    封面图会是空白。此函数轮询容器内图片的 ``(总数, 已完成数)``，当该
    签名稳定 ``settle_ms`` 后返回；始终为 0 张时最多等 ``empty_grace_ms``。
    """
    deadline = time.monotonic() + timeout_ms / 1000
    prev_sig: tuple[int, int] | None = None
    stable_since = time.monotonic()
    while time.monotonic() < deadline:
        try:
            stats = await locator.evaluate(
                "el => { const imgs = [...el.querySelectorAll('img')];"
                " return { total: imgs.length,"
                " done: imgs.filter(i => i.complete && i.naturalWidth > 0).length }; }"
            )
        except PlaywrightError:
            return
        sig = (stats["total"], stats["done"])
        now = time.monotonic()
        if sig != prev_sig:
            prev_sig = sig
            stable_since = now
        elif sig[0] > 0 and (now - stable_since) * 1000 >= settle_ms:
            return
        elif sig[0] == 0 and (now - stable_since) * 1000 >= empty_grace_ms:
            return
        await asyncio.sleep(0.4)


async def _screenshot_first_visible(
    page,
    selectors: list[tuple[str, int]],
) -> bytes | None:
    """
    依次尝试一组 ``(selector, timeout_ms)``，返回第一个可见元素区域的截图。

    每个选择器使用各自的等待超时，避免已失效的旧选择器白白耗尽默认 30s。
    命中后先等待容器内图片加载稳定，避免截到空封面。全部未命中或截图失败
    返回 None。
    """
    last_msg = "未提供选择器"
    for selector, timeout_ms in selectors:
        try:
            locator = page.locator(selector).first
            await locator.wait_for(state="visible", timeout=timeout_ms)
            await _wait_for_images_loaded(locator)
            return await locator.screenshot(timeout=15000)
        except PlaywrightTimeout:
            last_msg = f"等待超时: {selector}"
            continue
        except PlaywrightError as e:
            last_msg = f"截图失败: {selector} ({getattr(e, 'message', e)})"
            continue
    log_error("_screenshot_first_visible", f"所有选择器均未命中，最后错误: {last_msg}", exc_info=False)
    return None


def _publisher_cover_fallback(url: str) -> bytes | None:
    """
    Playwright 禁用时，用 requests 抓取发行商页面并从游戏链接提取封面图。

    解析页面中 ``/app/<appid>`` 链接，去重保序后最多取 5 个候选，
    依次调用 Steam Store API 下载 header_image（``get_header_image_bytes``），
    返回第一个成功的字节数据。

    Returns:
        bytes | None: 封面图字节，全部失败返回 None。
    """
    print("[screenshot] PLAYWRIGHT_ENABLED=false，改用 requests 抓取发行商页面封面")
    try:
        proxies = get_proxies()
        headers = {
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) "
                           "Chrome/120.0.0.0 Safari/537.36"),
        }
        resp = requests.get(url, headers=headers, timeout=30, proxies=proxies,
                            verify=not bool(proxies))
        resp.raise_for_status()
        soup = BeautifulSoup(resp.text, "html.parser")

        appids: list[str] = []
        seen: set[str] = set()
        for a in soup.select('a[href*="/app/"]'):
            href = a.get("href")
            if not isinstance(href, str):
                continue
            m = re.search(r"(?:app/)(\d+)", href)
            if not m:
                continue
            appid = m.group(1)
            if appid in seen:
                continue
            seen.add(appid)
            appids.append(appid)
            if len(appids) >= 5:
                break

        # 延迟导入避免循环依赖（steam_utils 也依赖 env_utils/error_logger）
        from plugins.steam_utils import get_header_image_bytes
        for appid in appids:
            data = get_header_image_bytes(appid)
            if data:
                print(f"[screenshot] requests 封面回落命中: appid={appid}")
                return data
        return None
    except Exception as e:
        log_error("_publisher_cover_fallback", f"抓取发行商页面封面失败: {url} {e}")
        return None


async def take_publisher_screenshot(url: str) -> bytes | None:
    """
    Steam 发行商页面截图（游戏区）。

    兼容 Steam 的新旧两种页面布局：优先截取新版 content-hub 游戏区
    （.SaleBackgroundCtn），再回退旧的 #RecommendationsRows，最后兜底到
    内容总容器；全部未命中时改为整页截图，尽量保证仍有内容返回。

    自动处理年龄验证，失败/无效返回 None。
    并发安全 —— 每次调用创建独立 page。

    当 PLAYWRIGHT_ENABLED=false 时，跳过 Playwright，
    改用 requests 抓取发行商页面并从游戏链接提取封面图（``_publisher_cover_fallback``），
    失败返回 None。
    """
    if not is_playwright_enabled():
        # requests 回落含多次网络请求，放到线程里避免阻塞事件循环
        return await asyncio.to_thread(_publisher_cover_fallback, url)
    if not await ensure_browser():
        # Playwright 已启用但浏览器不可用（如未执行 playwright install）
        log_error("take_publisher_screenshot", "浏览器启动失败，改用 requests 封面回落", exc_info=False)
        return await asyncio.to_thread(_publisher_cover_fallback, url)
    page = await create_page(viewport_size={"width": 800, "height": 19200})
    if not page:
        log_error("take_publisher_screenshot", "页面创建失败，改用 requests 封面回落", exc_info=False)
        return await asyncio.to_thread(_publisher_cover_fallback, url)
    try:
        if not await _navigate_with_age_gate(page, url):
            await _save_failure_screenshot(page, "take_publisher_screenshot")
            return await asyncio.to_thread(_publisher_cover_fallback, url)
        data = await _screenshot_first_visible(page, _PUBLISHER_GAME_SELECTORS)
        if data:
            return data
        # 兜底：游戏区选择器全部未命中时整页截图，避免静默返回空
        log_error("take_publisher_screenshot", "游戏区未命中，回退整页截图", exc_info=False)
        try:
            return await page.screenshot(full_page=True, timeout=20000)
        except PlaywrightError as e:
            log_error("take_publisher_screenshot", f"整页截图失败: {getattr(e, 'message', e)}")
            await _save_failure_screenshot(page, "take_publisher_screenshot")
            return await asyncio.to_thread(_publisher_cover_fallback, url)
    finally:
        await page.context.close()


def publisher_screenshot_failure_message(title: str) -> str:
    """
    发行商页面截图失败时的用户提示（供命令版/自动版共用）。

    区分两种原因：Playwright 被显式禁用（PLAYWRIGHT_ENABLED=false，非故障），
    与页面加载超时/结构变化导致的真实截图失败。
    """
    if not is_playwright_enabled():
        return (f"{title}\n⚠️ Playwright 已禁用（PLAYWRIGHT_ENABLED=false），"
                "且 requests 封面回落失败，请稍后重试或启用 Playwright")
    return f"{title}\n⚠️ 页面截图失败（可能加载超时或页面结构变化），请稍后重试"
