"""Steam 网页会话自动刷新（requests + 标准库，无 nonebot / playwright 依赖）。

Steam 登录后浏览器会保留两类 Cookie：

- ``steamLoginSecure``：按域名签发的短期访问令牌（JWT），过期后需重新获取；
- ``steamRefresh_steam``：写在 ``login.steampowered.com`` 下的长期刷新令牌，
  可用于换取新的、按域名签发的访问令牌。

对于无法运行 Playwright 的服务器，只要 Cookie 文件里带有一次登录时捕获的
``steamRefresh_steam``，本模块即可用纯 ``requests`` 调用 Steam 的
``finalizelogin`` / ``settoken`` 接口换取新的 ``steamLoginSecure`` 与
``sessionid``，并合并回现有 Cookie 头。导入模块不会触网，所有请求都发生在
显式调用 :func:`refresh_store_session` 时。

Cookie 与令牌属于敏感凭据，日志与异常消息中不会包含它们的值。
"""

from __future__ import annotations

import base64
import json
import os
import re
import secrets
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from urllib.parse import unquote

import requests

# 长期刷新令牌 Cookie 名称（login.steampowered.com 域）
REFRESH_COOKIE_NAME = "steamRefresh_steam"
# 短期访问令牌 Cookie 名称（store.steampowered.com 域）
STORE_COOKIE_NAME = "steamLoginSecure"
# 登录服务与商店域名
LOGIN_ORIGIN = "https://login.steampowered.com"
STORE_ORIGIN = "https://store.steampowered.com"

# 请求使用的浏览器 UA（与 foxMeido 其他 requests 抓取保持一致）
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:138.0) "
    "Gecko/20100101 Firefox/138.0"
)

# 表示需要人类重新登录的 EResult（令牌失效、被撤销、账号需验证等）
TERMINAL_ERESULTS = frozenset({15, 17, 18, 21, 26, 27})

# Set-Cookie 响应头中的 name=value 片段
_SET_COOKIE_RE = re.compile(r"(?:^|[,;]\s*)([^=;,\s]+)=([^;,\s]*)")
# Steam Cookie 值中的 "||" 分隔符（可能是 URL 编码后的 %7C%7C）
_LOGIN_VALUE_SEPARATOR = "||"

# 行首的 "Cookie:" 前缀（大小写不敏感）
_COOKIE_PREFIX_RE = re.compile(r"^\s*cookie\s*:\s*", re.I)
# 请求头块中的 Cookie 行；多行文本取最后一条
_COOKIE_HEADER_LINE_RE = re.compile(r"(?im)^[ \t]*cookie[ \t]*:[ \t]*([^\r\n]+)")
# cURL 的 -H/--header（值是 "Cookie: ..."）与 -b/--cookie（值就是 Cookie）
_CURL_COOKIE_RE = re.compile(
    r"(-H|--header|-b|--cookie)\s+(['\"])(.*?)\2", re.S | re.I
)
# shell 中反斜杠换行的续行写法，常见于 "Copy as cURL"
_LINE_CONTINUATION_RE = re.compile(r"\\\r?\n")


class CookieHeaderError(ValueError):
    """Cookie 文本无法安全放入 HTTP 请求头（含非 ASCII 字符或换行）。"""


class RefreshError(RuntimeError):
    """会话刷新失败。

    Attributes:
        needs_login: 是否必须由人类重新登录才能恢复。
        eresult: Steam 返回的 EResult（未知时为空）。
        reason: 机器可读的失败原因（``"missing_refresh_token"`` /
            ``"terminal"`` / ``"network"`` / ``"malformed"``；其他情况为空串）。
    """

    def __init__(
        self,
        message: str,
        *,
        needs_login: bool = False,
        eresult: Optional[int] = None,
        reason: str = "",
    ) -> None:
        super().__init__(message)
        self.needs_login = needs_login
        self.eresult = eresult
        self.reason = reason


@dataclass(frozen=True)
class RefreshResult:
    """一次成功刷新得到的会话数据。"""

    cookie: str
    """合并后的 Store Cookie 头（含新的 steamLoginSecure 与 sessionid）。"""

    steamid: str
    """SteamID64。"""

    refresh_cookie: str
    """应持久化的 steamRefresh_steam 值（Steam 轮换后为新值）。"""

    expires_at: int
    """新 steamLoginSecure 的过期时间（Unix 秒；未知时为 0）。"""


# ── Cookie 文本解析与规范化 ─────────────────────────────────────
def parse_cookie_header(header: str) -> Dict[str, str]:
    """把 Cookie 头解析为名称到值的映射。

    按 ``;`` 切分，忽略没有 ``=`` 的片段；不进行 URL 解码；同名 Cookie
    后出现的值覆盖先出现的值。空输入返回空字典。
    """
    pairs: Dict[str, str] = {}
    for part in header.split(";"):
        piece = part.strip()
        if not piece or "=" not in piece:
            continue
        name, value = piece.split("=", 1)
        name = name.strip()
        if not name:
            continue
        pairs[name] = value
    return pairs


def build_cookie_header(pairs: Iterable[Tuple[str, str]]) -> str:
    """把名称/值序列拼成 Cookie 头，跳过名称为空的项，值原样保留。"""
    parts = [
        f"{name}={value}"
        for name, value in pairs
        if str(name or "").strip()
    ]
    return "; ".join(parts)


def normalize_cookie(raw: str) -> str:
    """把 Cookie 字符串规范化成单行 ``a=1; b=2`` 形式。

    兼容浏览器复制出来的常见噪声：``Cookie:`` 前缀、多行（每个 Cookie
    一行）、行尾多余分号、cURL 的反斜杠续行。不改变 ``name=value`` 本身。
    """
    text = raw.strip()
    prefix = _COOKIE_PREFIX_RE.match(text)
    if prefix:
        text = text[prefix.end():]
    text = _LINE_CONTINUATION_RE.sub("", text)
    pieces = [
        piece.strip()
        for piece in re.split(r"[;\r\n]+", text)
        if piece.strip()
    ]
    return "; ".join(pieces)


def _extract_curl_cookie(text: str) -> Optional[str]:
    """从 cURL 命令中提取 Cookie；找不到 Cookie 参数时返回 None。"""
    found: List[str] = []
    for match in _CURL_COOKIE_RE.finditer(text):
        flag = match.group(1).lower()
        value = match.group(3).strip()
        if value.lower().startswith("cookie:"):
            found.append(value[len("cookie:"):])
        elif flag in ("-b", "--cookie"):
            found.append(value)
    return "; ".join(found) if found else None


def extract_cookie(raw: str) -> str:
    """从纯 Cookie、浏览器请求头块或 cURL 命令中提取并规范化 Cookie。

    支持三种常见的浏览器粘贴形式：

    - 纯 Cookie 值：``a=1; b=2``
    - 单行或多行请求头块：``Cookie: a=1; b=2``（其余请求头会被忽略）
    - ``Copy as cURL``：``-H 'Cookie: ...'`` 或 ``-b '...'``
    """
    text = raw.lstrip("\ufeff").strip()
    if not text:
        return ""
    curl = _extract_curl_cookie(text)
    if curl is not None:
        return normalize_cookie(curl)
    header_lines = _COOKIE_HEADER_LINE_RE.findall(text)
    if header_lines:
        return normalize_cookie(header_lines[-1])
    return normalize_cookie(text)


def _describe_bad_cookie_chars(text: str) -> str:
    """列出文本中无法放入 HTTP 头的字符（最多 3 个，含位置与码点）。"""
    bad = []
    for index, char in enumerate(text):
        code = ord(char)
        # HTTP 头按 latin-1 编码，只允许可见 ASCII 与空格
        if code != 0x20 and not 0x21 <= code <= 0x7E:
            bad.append((index, char, code))
            if len(bad) >= 3:
                break
    return "、".join(
        f"第 {index + 1} 个字符 {char!r}（U+{code:04X}）"
        for index, char, code in bad
    )


def validate_cookie_header(cookie: str) -> None:
    """校验 Cookie 字符串能否安全放入 HTTP 请求头。

    ``requests`` / ``http.client`` 发送请求时会用 latin-1 编码 Cookie 头，
    一旦混入非 ASCII 字符（复制粘贴截断常见的 ``…``）或换行，就会抛出
    含义不明的 ``UnicodeEncodeError`` / ``ValueError``。这里提前校验并给出
    可操作的中文提示。

    Raises:
        CookieHeaderError: Cookie 含有无法放入 HTTP 头的字符。
    """
    bad = _describe_bad_cookie_chars(cookie)
    if bad:
        raise CookieHeaderError(
            f"Cookie 含无法放入 HTTP 请求头的字符：{bad}。"
            "若这些字符来自被截断的 Cookie（如结尾的省略号 '…'），"
            "缺失内容无法恢复，请重新完整复制 Cookie，"
            "或运行 `python scripts/get_curator_cookies.py` 重新生成。"
        )


def extract_refresh_cookie(header: str) -> str:
    """从原始 Cookie 文本中提取 ``steamRefresh_steam`` 的值。

    兼容浏览器复制的 ``Cookie:`` 前缀、请求头块与 cURL 形式，不发送任何
    网络请求。不存在时返回空串。
    """
    if not header:
        return ""
    normalized = extract_cookie(header)
    return parse_cookie_header(normalized).get(REFRESH_COOKIE_NAME, "").strip()


def _split_login_value(value: str) -> Tuple[str, str]:
    """把 Steam Cookie 值拆成 ``(steamid, jwt)``。

    Steam 的访问/刷新令牌通常是 ``<steamid64>%7C%7C<jwt>``；先做 URL 解码，
    再按 ``||`` 分割一次。没有分隔符时把整段当作 JWT。
    """
    text = unquote(str(value or "")).strip()
    if _LOGIN_VALUE_SEPARATOR in text:
        steamid, token = text.split(_LOGIN_VALUE_SEPARATOR, 1)
        return steamid.strip(), token.strip()
    return "", text


def split_refresh_cookie(value: str) -> Tuple[str, str]:
    """把 steamRefresh_steam 值拆成 (steamid, 原始 JWT)；无分隔符时 steamid 为空。"""
    return _split_login_value(value)


def jwt_expires_at(token: str) -> int:
    """读取 JWT 载荷中的 ``exp``。

    支持直接传入 JWT，也支持 ``<steamid>||<jwt>`` 形式的 Cookie 值。载荷使用
    base64url 编码，缺失的 padding 会自动补齐。任何解析失败都返回 0，绝不
    抛出异常。
    """
    try:
        _, jwt = _split_login_value(token)
        parts = jwt.split(".")
        if len(parts) < 2 or not parts[1]:
            return 0
        payload = parts[1].strip()
        payload += "=" * (-len(payload) % 4)
        decoded = base64.urlsafe_b64decode(payload.encode("ascii"))
        data = json.loads(decoded.decode("utf-8"))
        if not isinstance(data, dict):
            return 0
        exp = data.get("exp")
        if exp is None or isinstance(exp, bool):
            return 0
        return int(exp)
    except Exception:  # noqa: BLE001 - 契约要求解析失败绝不抛异常
        return 0


def cookie_expires_at(header: str, name: str = STORE_COOKIE_NAME) -> int:
    """读取 Cookie 头中指定 Cookie 的 JWT 过期时间。

    Cookie 缺失或无法解析时返回 0。
    """
    if not header:
        return 0
    normalized = extract_cookie(header)
    value = parse_cookie_header(normalized).get(name, "")
    if not value:
        return 0
    return jwt_expires_at(value)


def merge_store_cookie(
    header: str,
    *,
    access_cookie: str,
    sessionid: str = "",
    refresh_cookie: str = "",
) -> str:
    """把新的访问 Cookie 合并进现有 Cookie 头。

    保持现有 Cookie 的顺序：``steamLoginSecure`` 原位替换，``sessionid`` 与
    ``steamRefresh_steam`` 在提供时原位替换；缺失则追加到末尾；其余 Cookie
    原样保留。

    Raises:
        ValueError: ``access_cookie`` 为空。
    """
    if not access_cookie:
        raise ValueError("access_cookie 不能为空")

    merged: List[Tuple[str, str]] = []
    access_replaced = False
    sessionid_replaced = False
    refresh_replaced = False
    for part in header.split(";"):
        piece = part.strip()
        if not piece or "=" not in piece:
            continue
        name, value = piece.split("=", 1)
        name = name.strip()
        if not name:
            continue
        if name == STORE_COOKIE_NAME:
            merged.append((name, access_cookie))
            access_replaced = True
        elif name == "sessionid" and sessionid:
            merged.append((name, sessionid))
            sessionid_replaced = True
        elif name == REFRESH_COOKIE_NAME and refresh_cookie:
            merged.append((name, refresh_cookie))
            refresh_replaced = True
        else:
            merged.append((name, value))

    if not access_replaced:
        merged.append((STORE_COOKIE_NAME, access_cookie))
    if sessionid and not sessionid_replaced:
        merged.append(("sessionid", sessionid))
    if refresh_cookie and not refresh_replaced:
        merged.append((REFRESH_COOKIE_NAME, refresh_cookie))
    return build_cookie_header(merged)


# ── Cookie 文件读写（JSON 数组 / 纯文本头）───────────────────────
def _cookie_domain(cookie: Dict[str, Any]) -> str:
    """返回 Cookie 字典的小写 domain。"""
    return str(cookie.get("domain") or "").lower()


def update_cookie_list(
    cookies: Iterable[Any],
    *,
    access_cookie: str,
    sessionid: str = "",
    refresh_cookie: str = "",
    expires_at: int = 0,
) -> List[Any]:
    """把刷新得到的值写回 Playwright 风格 Cookie 数组，保留其余项。

    只更新与 Steam 登录相关的项：

    - ``steamLoginSecure``：优先更新 ``store.steampowered.com`` 作用域的那一项
      （鉴赏家后台只认 store 域令牌），缺失时追加一条 store 域记录；
    - ``sessionid``：更新所有 ``steampowered.com`` 作用域的项，缺失时追加；
    - ``steamRefresh_steam``：更新已有项，缺失时在 login 域追加。

    返回新的列表（不修改入参），非字典项原样保留。
    """
    result: List[Any] = []
    access_done = False
    session_done = False
    refresh_done = False

    for item in cookies:
        if not isinstance(item, dict):
            result.append(item)
            continue
        copy = dict(item)
        name = str(copy.get("name") or "")
        domain = _cookie_domain(copy)
        if name == STORE_COOKIE_NAME and "store.steampowered.com" in domain:
            copy["value"] = access_cookie
            if expires_at > 0:
                copy["expires"] = int(expires_at)
            access_done = True
        elif name == "sessionid" and "steampowered.com" in domain and sessionid:
            copy["value"] = sessionid
            session_done = True
        elif name == REFRESH_COOKIE_NAME and refresh_cookie:
            copy["value"] = refresh_cookie
            refresh_exp = jwt_expires_at(refresh_cookie)
            if refresh_exp > 0:
                copy["expires"] = refresh_exp
            refresh_done = True
        result.append(copy)

    if access_cookie and not access_done:
        result.append({
            "name": STORE_COOKIE_NAME,
            "value": access_cookie,
            "domain": ".store.steampowered.com",
            "path": "/",
            "expires": int(expires_at) if expires_at > 0 else -1,
            "httpOnly": True,
            "secure": True,
        })
    if sessionid and not session_done:
        result.append({
            "name": "sessionid",
            "value": sessionid,
            "domain": "store.steampowered.com",
            "path": "/",
            "expires": -1,
        })
    if refresh_cookie and not refresh_done:
        refresh_exp = jwt_expires_at(refresh_cookie)
        result.append({
            "name": REFRESH_COOKIE_NAME,
            "value": refresh_cookie,
            "domain": "login.steampowered.com",
            "path": "/",
            "expires": refresh_exp if refresh_exp > 0 else -1,
            "httpOnly": True,
            "secure": True,
        })
    return result


def atomic_write(path: Path | str, text: str, *, mode: Optional[int] = None) -> None:
    """原子写入文本文件（同目录临时文件 + ``os.replace``）。

    避免中途失败留下半截 Cookie / JSON；``mode`` 提供时尽力设置文件权限
    （如刷新令牌文件用 ``0o600``）。
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(
        dir=str(target.parent), prefix=".cookie-", suffix=".tmp"
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        if mode is not None:
            try:
                os.chmod(tmp_path, mode)
            except OSError:
                pass
        os.replace(tmp_path, target)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


# ── 刷新流程内部工具 ────────────────────────────────────────────
def _to_int(value: Any) -> Optional[int]:
    """尽力把 EResult 转成整数；无法转换时返回 None。"""
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _eresult_error(code: Optional[int], action: str) -> RefreshError:
    """构造 EResult 失败异常，按终止码决定是否需要重新登录。"""
    needs_login = code in TERMINAL_ERESULTS if code is not None else False
    if code is None:
        message = f"{action}失败：Steam 未返回可用的 EResult，请稍后重试"
    else:
        message = f"{action}失败（EResult {code}）"
        if needs_login:
            message += "，登录态已失效，请重新运行 python scripts/get_curator_cookies.py"
        else:
            message += "，请稍后重试"
    reason = "terminal" if needs_login else ""
    return RefreshError(
        message, needs_login=needs_login, eresult=code, reason=reason
    )


def _is_redirect(response: Any) -> bool:
    """响应是否为 3xx 重定向。"""
    try:
        status = int(getattr(response, "status_code", 200))
    except (TypeError, ValueError):
        return False
    return 300 <= status < 400


def _json_payload(response: Any) -> Dict[str, Any]:
    """解析响应 JSON，失败时抛出不含凭据的 :class:`RefreshError`。

    3xx 且没有 JSON 载荷通常意味着 Steam 把请求重定向到了登录页（令牌失效
    或 IP 不匹配），此时直接要求重新登录。
    """
    try:
        payload = response.json()
    except (AttributeError, TypeError, ValueError) as exc:
        if _is_redirect(response):
            raise RefreshError(
                "Steam 将请求重定向到登录页（登录态已失效），"
                "请重新运行 python scripts/get_curator_cookies.py",
                needs_login=True,
                reason="terminal",
            ) from exc
        raise RefreshError(
            "Steam 返回了无法解析的响应（JSON 解析失败），请稍后重试",
            needs_login=False,
            reason="malformed",
        ) from exc
    if not isinstance(payload, dict):
        raise RefreshError(
            "Steam 返回了非预期的响应结构，请稍后重试",
            needs_login=False,
            reason="malformed",
        )
    return payload


def _cookie_values_from_jar(
    jar: Any, name: str, domain_hint: str
) -> Tuple[str, str]:
    """从 Cookie jar 中查找同名 Cookie，返回 (指定域值, 任意域值)。"""
    if jar is None:
        return "", ""
    if isinstance(jar, dict):
        value = jar.get(name)
        return "", str(value) if value else ""
    try:
        items = list(jar)
    except TypeError:
        items = []
    preferred = ""
    fallback = ""
    for item in items:
        if isinstance(item, dict):
            cookie_name = str(item.get("name") or "")
            cookie_value = str(item.get("value") or "")
            cookie_domain = str(item.get("domain") or "")
        else:
            cookie_name = str(getattr(item, "name", "") or "")
            cookie_value = str(getattr(item, "value", "") or "")
            cookie_domain = str(getattr(item, "domain", "") or "")
        if cookie_name != name or not cookie_value:
            continue
        if domain_hint and domain_hint in cookie_domain:
            if not preferred:
                preferred = cookie_value
        elif not fallback:
            fallback = cookie_value
    if preferred or fallback:
        return preferred, fallback

    # 兜底兼容只实现 get(name) 的 jar（如 requests 的 RequestsCookieJar）。
    getter = getattr(jar, "get", None)
    if callable(getter):
        try:
            value = getter(name)
        except TypeError:
            value = None
        if value:
            return "", str(value)
    return "", ""


def _set_cookie_values(response: Any, name: str) -> str:
    """从 ``Set-Cookie`` 响应头中提取指定 Cookie 的值。"""
    headers = getattr(response, "headers", None) or {}
    try:
        header_text = headers.get("Set-Cookie") or headers.get("set-cookie") or ""
    except AttributeError:
        header_text = ""
    if not header_text:
        raw = getattr(response, "raw", None)
        raw_headers = getattr(raw, "headers", None)
        getlist = getattr(raw_headers, "getlist", None)
        if callable(getlist):
            header_text = ", ".join(getlist("Set-Cookie"))
    if not header_text:
        return ""
    for match in _SET_COOKIE_RE.finditer(str(header_text)):
        if match.group(1) == name and match.group(2):
            return match.group(2)
    return ""


def _extract_response_cookie(
    response: Any, name: str, domain_hint: str, session: Any = None
) -> str:
    """从单个响应的 Cookie 中提取指定值，优先匹配指定域名。

    顺序：本跳响应的 Cookie jar（指定域优先于任意域）→ ``Set-Cookie``
    响应头 → Session 的 Cookie jar（指定域优先）。禁用重定向后，请求库
    通常只暴露最后一跳的 Cookie，Session jar 是跨跳 Cookie 的最后兜底。
    """
    preferred, fallback = _cookie_values_from_jar(
        getattr(response, "cookies", None), name, domain_hint
    )
    if preferred:
        return preferred
    if fallback:
        return fallback
    header_value = _set_cookie_values(response, name)
    if header_value:
        return header_value
    jar_preferred, jar_fallback = _cookie_values_from_jar(
        getattr(session, "cookies", None), name, domain_hint
    )
    return jar_preferred or jar_fallback


def _find_store_transfer(payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """在 finalizelogin 响应中查找商店域的 transfer_info 项。"""
    entries = payload.get("transfer_info")
    if not isinstance(entries, list):
        return None
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        if "store.steampowered.com" in str(entry.get("url") or ""):
            return entry
    return None


def _settoken(
    *,
    session: Any,
    url: str,
    steamid: str,
    nonce: str,
    auth: str,
    fallback_sessionid: str,
    refresh_cookie: str,
    timeout: float,
) -> RefreshResult:
    """向 settoken 接口换取新的 ``steamLoginSecure`` 并组装结果。

    先提取响应中的 ``steamLoginSecure``：只要拿到了 Cookie 即视为成功，不因
    响应体是 ``{}`` / ``{"success": true}`` / 缺少 ``result`` 而丢弃。Cookie
    缺失时才回看响应体的 EResult；3xx 且没有 Cookie 说明 Steam 把请求重定向
    到了登录页，需要重新登录。
    """
    response = session.post(
        url,
        data={"steamID": steamid, "nonce": nonce, "auth": auth},
        timeout=timeout,
        allow_redirects=False,
    )

    access_cookie = _extract_response_cookie(
        response, STORE_COOKIE_NAME, "store.steampowered.com", session=session
    )
    if not access_cookie:
        if _is_redirect(response):
            raise RefreshError(
                "Steam 登录令牌交换被重定向到登录页（登录态已失效），"
                "请重新运行 python scripts/get_curator_cookies.py",
                needs_login=True,
                reason="terminal",
            )
        payload = _json_payload(response)
        result_code = _to_int(payload.get("result"))
        if result_code != 1:
            error_code = result_code
            if error_code is None:
                error_code = _to_int(
                    payload.get("eresult") or payload.get("error")
                )
            raise _eresult_error(error_code, "Steam 登录令牌交换")
        raise RefreshError(
            "Steam 未返回新的 steamLoginSecure Cookie，"
            "请重新运行 python scripts/get_curator_cookies.py",
            needs_login=True,
            reason="malformed",
        )

    returned_sessionid = _extract_response_cookie(
        response, "sessionid", "store.steampowered.com", session=session
    )
    sessionid = returned_sessionid or fallback_sessionid
    merged = build_cookie_header(
        [
            (STORE_COOKIE_NAME, access_cookie),
            ("sessionid", sessionid),
            (REFRESH_COOKIE_NAME, refresh_cookie),
        ]
    )

    resolved_steamid = (
        steamid
        or _split_login_value(refresh_cookie)[0]
        or _split_login_value(access_cookie)[0]
    )
    return RefreshResult(
        cookie=merged,
        steamid=str(resolved_steamid),
        refresh_cookie=refresh_cookie,
        expires_at=jwt_expires_at(access_cookie),
    )


def _refresh_via_ajaxrefresh(
    *,
    session: Any,
    redir: str,
    timeout: float,
    steamid_hint: str,
    refresh_cookie: str,
    sessionid: str,
) -> RefreshResult:
    """备用刷新流程：``ajaxrefresh`` 后再调用商店的 ``settoken``。

    仅在主流程没有可用的 ``transfer_info`` 且失败不是终止型 EResult 时使用。
    """
    response = session.post(
        f"{LOGIN_ORIGIN}/jwt/ajaxrefresh",
        data={"redir": redir},
        timeout=timeout,
        cookies={REFRESH_COOKIE_NAME: refresh_cookie},
        allow_redirects=False,
    )
    payload = _json_payload(response)
    if not payload.get("success"):
        code = _to_int(payload.get("error") or payload.get("eresult"))
        raise _eresult_error(code, "Steam 备用会话刷新")

    steamid = str(payload.get("steamID") or steamid_hint or "")
    nonce = str(payload.get("nonce") or "")
    auth = str(payload.get("auth") or "")
    if not steamid or not nonce or not auth:
        raise RefreshError(
            "Steam 备用刷新响应缺少必要字段，"
            "请重新运行 python scripts/get_curator_cookies.py",
            needs_login=True,
            reason="malformed",
        )

    rotated_refresh = (
        _extract_response_cookie(
            response,
            REFRESH_COOKIE_NAME,
            "login.steampowered.com",
            session=session,
        )
        or refresh_cookie
    )
    return _settoken(
        session=session,
        url=f"{STORE_ORIGIN}/login/settoken",
        steamid=steamid,
        nonce=nonce,
        auth=auth,
        fallback_sessionid=sessionid,
        refresh_cookie=rotated_refresh,
        timeout=timeout,
    )


def refresh_store_session(
    refresh_cookie: str,
    *,
    redir: str = STORE_ORIGIN + "/",
    timeout: float = 20.0,
    proxy: Optional[str] = None,
    user_agent: str = USER_AGENT,
    session_factory: Optional[Callable[[], Any]] = None,
) -> RefreshResult:
    """使用长期刷新令牌换取新的商店访问令牌。

    主流程：``jwt/finalizelogin`` -> 商店 ``transfer_info`` URL（settoken）。
    当主流程没有可用的商店 transfer_info 时，自动回退到 ``jwt/ajaxrefresh``
    再调用 ``store.steampowered.com/login/settoken``。

    Args:
        refresh_cookie: ``steamRefresh_steam`` 的值（可为 URL 编码的
            ``<steamid>%7C%7C<jwt>``）。
        redir: 登录完成后的跳转地址。
        timeout: 单次 HTTP 请求超时秒数。
        proxy: 可选代理地址。
        user_agent: 请求使用的 User-Agent。
        session_factory: 可注入的 Session 工厂（测试用），默认
            :class:`requests.Session`。

    Returns:
        刷新结果；``cookie`` 包含新的 ``steamLoginSecure``、``sessionid``
        与（可能轮换后的）``steamRefresh_steam``。

    Raises:
        RefreshError: 网络失败、EResult 失败、响应缺少必要字段或 Cookie。
    """
    if not refresh_cookie:
        raise RefreshError(
            "steamRefresh_steam 为空，"
            "请重新运行 python scripts/get_curator_cookies.py",
            needs_login=True,
            reason="missing_refresh_token",
        )

    session = session_factory() if session_factory is not None else requests.Session()
    session.headers.update(
        {
            "User-Agent": user_agent,
            "Accept": "application/json, text/plain, */*",
        }
    )
    if proxy:
        session.proxies.update({"http": proxy, "https": proxy})

    steamid_hint, refresh_jwt = _split_login_value(refresh_cookie)
    if not refresh_jwt:
        raise RefreshError(
            "steamRefresh_steam 内容无效，"
            "请重新运行 python scripts/get_curator_cookies.py",
            needs_login=True,
            reason="missing_refresh_token",
        )
    sessionid = secrets.token_hex(12)

    try:
        finalize_response = session.post(
            f"{LOGIN_ORIGIN}/jwt/finalizelogin",
            data={"nonce": refresh_jwt, "sessionid": sessionid, "redir": redir},
            timeout=timeout,
            allow_redirects=False,
        )
        finalize_payload = _json_payload(finalize_response)

        if finalize_payload.get("error"):
            code = _to_int(finalize_payload.get("error"))
            raise _eresult_error(code, "Steam 刷新令牌校验")

        rotated_refresh = (
            _extract_response_cookie(
                finalize_response,
                REFRESH_COOKIE_NAME,
                "login.steampowered.com",
                session=session,
            )
            or refresh_cookie
        )
        steamid = str(
            finalize_payload.get("steamID")
            or finalize_payload.get("steamid")
            or steamid_hint
            or ""
        )

        transfer = _find_store_transfer(finalize_payload)
        params = transfer.get("params") if transfer else None
        if not isinstance(params, dict):
            params = {}
        nonce = str(params.get("nonce") or "")
        auth = str(params.get("auth") or "")
        store_url = str(transfer.get("url") or "") if transfer else ""

        if not transfer or not nonce or not auth:
            return _refresh_via_ajaxrefresh(
                session=session,
                redir=redir,
                timeout=timeout,
                steamid_hint=steamid,
                refresh_cookie=rotated_refresh,
                sessionid=sessionid,
            )

        return _settoken(
            session=session,
            url=store_url,
            steamid=steamid,
            nonce=nonce,
            auth=auth,
            fallback_sessionid=sessionid,
            refresh_cookie=rotated_refresh,
            timeout=timeout,
        )
    except requests.RequestException as exc:
        raise RefreshError(
            "刷新 Steam 会话时网络请求失败，请检查网络或代理后重试",
            needs_login=False,
            reason="network",
        ) from exc
