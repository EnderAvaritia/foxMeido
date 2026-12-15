"""steam_session_refresh 模块测试：Cookie 解析、JWT 过期与刷新流程。

全部使用伪造的 HTTP Session / Response，不发起任何真实网络请求。
"""

from __future__ import annotations

import base64
import json
from typing import Any, Dict, Iterable, List, Optional, Tuple

import pytest

from plugins import steam_session_refresh as sr


def make_jwt(exp: int) -> str:
    """构造无签名的 base64url JWT，载荷只含 exp。"""
    header = base64.urlsafe_b64encode(b'{"alg":"none"}').rstrip(b"=").decode()
    payload = base64.urlsafe_b64encode(
        json.dumps({"exp": exp}, separators=(",", ":")).encode()
    ).rstrip(b"=").decode()
    return f"{header}.{payload}."


def login_value(steamid: str, jwt: str) -> str:
    """构造 Steam 的 <steamid>%7C%7C<jwt> Cookie 值。"""
    return f"{steamid}%7C%7C{jwt}"


class FakeCookie:
    """伪造 requests Cookie 对象。"""

    def __init__(self, name: str, value: str, domain: str) -> None:
        self.name = name
        self.value = value
        self.domain = domain


class FakeCookieJar:
    """可迭代的伪造 Cookie jar。"""

    def __init__(self, cookies: Iterable[FakeCookie] = ()) -> None:
        self.cookies: List[FakeCookie] = list(cookies)

    def __iter__(self):
        return iter(self.cookies)

    def extend(self, cookies: Iterable[FakeCookie]) -> None:
        self.cookies.extend(cookies)


class FakeResponse:
    """伪造 requests 响应。"""

    def __init__(
        self,
        payload: Any = None,
        cookies: Iterable[FakeCookie] = (),
        set_cookie: str = "",
        status_code: int = 200,
    ) -> None:
        self._payload = payload
        self.cookies = FakeCookieJar(cookies)
        self.headers = {"Set-Cookie": set_cookie} if set_cookie else {}
        self.status_code = status_code

    def json(self) -> Any:
        if isinstance(self._payload, BaseException):
            raise self._payload
        return self._payload


class FakeSession:
    """伪造 requests.Session，按顺序返回预置响应并记录 POST 调用。"""

    def __init__(self, responses: Iterable[Any]) -> None:
        self.headers: Dict[str, str] = {}
        self.proxies: Dict[str, str] = {}
        self.cookies = FakeCookieJar()
        self.posts: List[Tuple[str, Dict[str, Any], Optional[float]]] = []
        self.requests: List[Dict[str, Any]] = []
        self._responses = list(responses)

    def post(
        self,
        url: str,
        data: Optional[Dict[str, Any]] = None,
        timeout: Optional[float] = None,
        allow_redirects: bool = True,
        cookies: Optional[Dict[str, str]] = None,
    ) -> FakeResponse:
        self.posts.append((url, dict(data or {}), timeout))
        self.requests.append(
            {
                "url": url,
                "data": dict(data or {}),
                "timeout": timeout,
                "allow_redirects": allow_redirects,
                "cookies": dict(cookies or {}),
            }
        )
        if not self._responses:
            raise AssertionError(f"未预置响应，收到意外请求：{url}")
        response = self._responses.pop(0)
        if isinstance(response, BaseException):
            raise response
        self.cookies.extend(response.cookies)
        return response


def finalize_payload(steamid: str, **overrides: Any) -> Dict[str, Any]:
    """构造成功的 finalizelogin 响应载荷。"""
    payload: Dict[str, Any] = {
        "steamID": steamid,
        "transfer_info": [
            {
                "url": f"{sr.STORE_ORIGIN}/login/settoken",
                "params": {"nonce": "nonce-1", "auth": "auth-1"},
            }
        ],
    }
    payload.update(overrides)
    return payload


def settoken_response(steamid: str, access_jwt: str, sessionid: str) -> FakeResponse:
    """构造 settoken 成功响应，带商店域 Cookie。"""
    return FakeResponse(
        {"result": 1},
        cookies=[
            FakeCookie(
                sr.STORE_COOKIE_NAME,
                login_value(steamid, access_jwt),
                "store.steampowered.com",
            ),
            FakeCookie("sessionid", sessionid, "store.steampowered.com"),
        ],
    )


class TestCookieHelpers:
    def test_parse_build_roundtrip_and_duplicates(self) -> None:
        header = "a=1; b=2; a=3"
        parsed = sr.parse_cookie_header(header)
        assert parsed == {"a": "3", "b": "2"}
        rebuilt = sr.build_cookie_header(parsed.items())
        assert rebuilt == "a=3; b=2"
        assert sr.parse_cookie_header(rebuilt) == parsed

    def test_parse_empty_and_malformed(self) -> None:
        assert sr.parse_cookie_header("") == {}
        assert sr.parse_cookie_header(" ; broken ; a=1 ; ") == {"a": "1"}

    def test_build_skips_empty_name(self) -> None:
        assert sr.build_cookie_header([("b", "2"), ("", "x"), ("a", "1")]) == "b=2; a=1"

    def test_extract_refresh_raw_header(self) -> None:
        assert sr.extract_refresh_cookie(
            "a=1; steamRefresh_steam=sid%7C%7Cjwt; b=2"
        ) == "sid%7C%7Cjwt"

    def test_extract_refresh_cookie_prefix(self) -> None:
        assert sr.extract_refresh_cookie(
            "Cookie: a=1; steamRefresh_steam=abc"
        ) == "abc"

    def test_extract_refresh_curl(self) -> None:
        curl = "curl 'https://store.steampowered.com' -H 'Cookie: a=1; steamRefresh_steam=curl-token'"
        assert sr.extract_refresh_cookie(curl) == "curl-token"

    def test_extract_refresh_missing(self) -> None:
        assert sr.extract_refresh_cookie("a=1; b=2") == ""
        assert sr.extract_refresh_cookie("") == ""

    def test_validate_rejects_non_ascii(self) -> None:
        with pytest.raises(sr.CookieHeaderError):
            sr.validate_cookie_header("steamLoginSecure=abc…")
        sr.validate_cookie_header("steamLoginSecure=abc")


class TestSplitAndJwt:
    def test_split_encoded_value(self) -> None:
        assert sr.split_refresh_cookie(
            "76561198000000000%7C%7Cjwt-token"
        ) == ("76561198000000000", "jwt-token")

    def test_split_raw_separator(self) -> None:
        assert sr.split_refresh_cookie("123||raw-jwt") == ("123", "raw-jwt")

    def test_split_without_separator(self) -> None:
        assert sr.split_refresh_cookie("jwt-only") == ("", "jwt-only")
        assert sr.split_refresh_cookie("") == ("", "")

    def test_jwt_expires_at(self) -> None:
        exp = 1794614400
        assert sr.jwt_expires_at(make_jwt(exp)) == exp
        assert sr.jwt_expires_at(login_value("76561198000000000", make_jwt(exp))) == exp

    def test_jwt_garbage_returns_zero(self) -> None:
        for value in ("", "not-a-jwt", "a.b.c", "a.!!!.c", "a.b"):
            assert sr.jwt_expires_at(value) == 0

    def test_cookie_expires_at(self) -> None:
        exp = 1794614400
        header = (
            f"steamLoginSecure={login_value('76561198000000000', make_jwt(exp))}; "
            "foo=bar"
        )
        assert sr.cookie_expires_at(header) == exp
        assert sr.cookie_expires_at("") == 0
        assert sr.cookie_expires_at("foo=bar") == 0


class TestMergeStoreCookie:
    def test_replaces_in_place(self) -> None:
        merged = sr.merge_store_cookie(
            "a=1; steamLoginSecure=old; sessionid=old-sid; z=9",
            access_cookie="new-token",
            sessionid="new-sid",
        )
        assert merged == "a=1; steamLoginSecure=new-token; sessionid=new-sid; z=9"

    def test_appends_missing(self) -> None:
        merged = sr.merge_store_cookie(
            "a=1", access_cookie="new-token", sessionid="new-sid"
        )
        assert merged == "a=1; steamLoginSecure=new-token; sessionid=new-sid"

    def test_keeps_sessionid_when_absent(self) -> None:
        merged = sr.merge_store_cookie(
            "a=1; steamLoginSecure=old; sessionid=keep; z=9",
            access_cookie="new-token",
        )
        assert merged == "a=1; steamLoginSecure=new-token; sessionid=keep; z=9"

    def test_empty_access_raises(self) -> None:
        with pytest.raises(ValueError):
            sr.merge_store_cookie("a=1", access_cookie="")


class TestRefreshStoreSession:
    def test_success_payloads_and_merge(self) -> None:
        steamid = "76561198000000000"
        refresh_jwt = make_jwt(1900000000)
        new_access_jwt = make_jwt(1800000000)
        rotated_refresh = login_value(steamid, make_jwt(1900009999))
        original_refresh = login_value(steamid, refresh_jwt)

        finalize = FakeResponse(
            finalize_payload(steamid),
            cookies=[
                FakeCookie(
                    sr.REFRESH_COOKIE_NAME,
                    rotated_refresh,
                    ".login.steampowered.com",
                )
            ],
        )
        settoken = settoken_response(steamid, new_access_jwt, "new-session")
        session = FakeSession([finalize, settoken])

        result = sr.refresh_store_session(
            original_refresh,
            session_factory=lambda: session,
            proxy="http://127.0.0.1:7890",
            user_agent="TestAgent/1.0",
        )

        assert session.headers["User-Agent"] == "TestAgent/1.0"
        assert session.headers["Accept"] == "application/json, text/plain, */*"
        assert session.proxies == {
            "http": "http://127.0.0.1:7890",
            "https": "http://127.0.0.1:7890",
        }

        assert len(session.posts) == 2
        finalize_url, finalize_data, _ = session.posts[0]
        assert finalize_url == f"{sr.LOGIN_ORIGIN}/jwt/finalizelogin"
        assert finalize_data["nonce"] == refresh_jwt
        assert finalize_data["redir"] == sr.STORE_ORIGIN + "/"
        generated_sessionid = finalize_data["sessionid"]
        assert len(generated_sessionid) == 24
        int(generated_sessionid, 16)

        settoken_url, settoken_data, _ = session.posts[1]
        assert settoken_url == f"{sr.STORE_ORIGIN}/login/settoken"
        assert settoken_data == {
            "steamID": steamid,
            "nonce": "nonce-1",
            "auth": "auth-1",
        }

        pairs = sr.parse_cookie_header(result.cookie)
        assert pairs[sr.STORE_COOKIE_NAME] == login_value(steamid, new_access_jwt)
        assert pairs["sessionid"] == "new-session"
        assert pairs[sr.REFRESH_COOKIE_NAME] == rotated_refresh
        assert result.steamid == steamid
        assert result.refresh_cookie == rotated_refresh
        assert result.expires_at == 1800000000

    def test_missing_transfer_info_falls_back_to_ajaxrefresh(self) -> None:
        steamid = "76561198000000000"
        refresh_value = login_value(steamid, make_jwt(1900000000))
        access_jwt = make_jwt(1800000000)

        finalize = FakeResponse({"steamID": steamid, "transfer_info": []})
        ajax = FakeResponse(
            {
                "success": 1,
                "steamID": steamid,
                "nonce": "nonce-fallback",
                "auth": "auth-fallback",
            }
        )
        settoken = settoken_response(steamid, access_jwt, "fallback-session")
        session = FakeSession([finalize, ajax, settoken])

        result = sr.refresh_store_session(
            refresh_value, session_factory=lambda: session
        )

        assert [post[0] for post in session.posts] == [
            f"{sr.LOGIN_ORIGIN}/jwt/finalizelogin",
            f"{sr.LOGIN_ORIGIN}/jwt/ajaxrefresh",
            f"{sr.STORE_ORIGIN}/login/settoken",
        ]
        assert session.posts[1][1] == {"redir": sr.STORE_ORIGIN + "/"}
        assert session.requests[1]["cookies"] == {
            sr.REFRESH_COOKIE_NAME: refresh_value
        }
        assert session.requests[1]["allow_redirects"] is False
        assert session.posts[2][1] == {
            "steamID": steamid,
            "nonce": "nonce-fallback",
            "auth": "auth-fallback",
        }
        pairs = sr.parse_cookie_header(result.cookie)
        assert pairs[sr.STORE_COOKIE_NAME] == login_value(steamid, access_jwt)
        assert pairs["sessionid"] == "fallback-session"

    def test_settoken_set_cookie_header_fallback(self) -> None:
        steamid = "76561198000000000"
        access_jwt = make_jwt(1800000000)
        set_cookie = (
            f"{sr.STORE_COOKIE_NAME}={login_value(steamid, access_jwt)}; "
            "Path=/; sessionid=header-session; Path=/"
        )
        finalize = FakeResponse(finalize_payload(steamid))
        settoken = FakeResponse({"result": 1}, set_cookie=set_cookie)
        session = FakeSession([finalize, settoken])

        result = sr.refresh_store_session(
            login_value(steamid, make_jwt(1900000000)),
            session_factory=lambda: session,
        )

        pairs = sr.parse_cookie_header(result.cookie)
        assert pairs[sr.STORE_COOKIE_NAME] == login_value(steamid, access_jwt)
        assert pairs["sessionid"] == "header-session"
        assert session.requests[0]["allow_redirects"] is False
        assert session.requests[1]["allow_redirects"] is False

    def test_empty_body_with_set_cookie_is_success(self) -> None:
        steamid = "76561198000000000"
        access_jwt = make_jwt(1800000000)
        set_cookie = (
            f"{sr.STORE_COOKIE_NAME}={login_value(steamid, access_jwt)}; Path=/"
        )
        finalize = FakeResponse(finalize_payload(steamid))
        settoken = FakeResponse({}, set_cookie=set_cookie)
        session = FakeSession([finalize, settoken])

        result = sr.refresh_store_session(
            login_value(steamid, make_jwt(1900000000)),
            session_factory=lambda: session,
        )

        assert sr.parse_cookie_header(result.cookie)[sr.STORE_COOKIE_NAME] == (
            login_value(steamid, access_jwt)
        )

    def test_settoken_redirect_without_cookie_needs_login(self) -> None:
        steamid = "76561198000000000"
        finalize = FakeResponse(finalize_payload(steamid))
        settoken = FakeResponse(ValueError("no json body"), status_code=302)
        session = FakeSession([finalize, settoken])

        with pytest.raises(sr.RefreshError) as excinfo:
            sr.refresh_store_session(
                login_value(steamid, make_jwt(1900000000)),
                session_factory=lambda: session,
            )
        assert excinfo.value.needs_login is True

    def test_eresult_terminal_needs_login(self) -> None:
        session = FakeSession([FakeResponse({"error": 15})])
        with pytest.raises(sr.RefreshError) as excinfo:
            sr.refresh_store_session(
                login_value("76561198000000000", make_jwt(1900000000)),
                session_factory=lambda: session,
            )
        assert excinfo.value.eresult == 15
        assert excinfo.value.needs_login is True

    def test_missing_refresh_cookie_needs_login(self) -> None:
        with pytest.raises(sr.RefreshError) as excinfo:
            sr.refresh_store_session("")
        assert excinfo.value.needs_login is True
        assert excinfo.value.reason == "missing_refresh_token"

    def test_network_error_wrapped_without_token(self) -> None:
        import requests

        token = make_jwt(1900000000)
        session = FakeSession([requests.exceptions.ConnectionError("boom")])
        with pytest.raises(sr.RefreshError) as excinfo:
            sr.refresh_store_session(
                login_value("76561198000000000", token),
                session_factory=lambda: session,
            )
        assert excinfo.value.needs_login is False
        assert "网络" in str(excinfo.value)
        assert token not in str(excinfo.value)


class TestUpdateCookieList:
    def test_updates_store_token_sessionid_and_refresh(self) -> None:
        steamid = "76561198000000000"
        new_access = login_value(steamid, make_jwt(1800000000))
        new_refresh = login_value(steamid, make_jwt(1900009999))
        cookies = [
            {"name": "steamLoginSecure", "value": "community", "domain": "steamcommunity.com"},
            {"name": "steamLoginSecure", "value": "old-store", "domain": "store.steampowered.com"},
            {"name": "sessionid", "value": "old-sid", "domain": "store.steampowered.com"},
            {"name": "steamRefresh_steam", "value": "old-refresh", "domain": "login.steampowered.com"},
            {"name": "unrelated", "value": "keep", "domain": "store.steampowered.com"},
        ]
        updated = sr.update_cookie_list(
            cookies,
            access_cookie=new_access,
            sessionid="new-sid",
            refresh_cookie=new_refresh,
            expires_at=1800000000,
        )
        by_key = {(c["name"], c["domain"]): c for c in updated if isinstance(c, dict)}
        store_access = by_key[(sr.STORE_COOKIE_NAME, "store.steampowered.com")]
        assert store_access["value"] == new_access
        assert store_access["expires"] == 1800000000
        assert by_key[("sessionid", "store.steampowered.com")]["value"] == "new-sid"
        assert by_key[(sr.REFRESH_COOKIE_NAME, "login.steampowered.com")]["value"] == new_refresh
        assert by_key[("unrelated", "store.steampowered.com")]["value"] == "keep"
        # 未触发新一轮登录：community 域的令牌保持不动
        assert by_key[(sr.STORE_COOKIE_NAME, "steamcommunity.com")]["value"] == "community"

    def test_appends_store_entry_when_missing(self) -> None:
        steamid = "76561198000000000"
        new_access = login_value(steamid, make_jwt(1800000000))
        updated = sr.update_cookie_list(
            [{"name": "foo", "value": "bar", "domain": ".steampowered.com"}],
            access_cookie=new_access,
            sessionid="new-sid",
            refresh_cookie=login_value(steamid, make_jwt(1900000000)),
            expires_at=1800000000,
        )
        names = {c["name"] for c in updated if isinstance(c, dict)}
        assert sr.STORE_COOKIE_NAME in names
        assert "sessionid" in names
        assert sr.REFRESH_COOKIE_NAME in names
        store = next(
            c for c in updated
            if isinstance(c, dict) and c.get("name") == sr.STORE_COOKIE_NAME
        )
        assert "store.steampowered.com" in store["domain"]


class TestAtomicWrite:
    def test_writes_header_text(self, tmp_path) -> None:
        path = tmp_path / "header.txt"
        sr.atomic_write(path, "a=1; b=2\n")
        assert path.read_text(encoding="utf-8") == "a=1; b=2\n"

    def test_writes_json_roundtrip(self, tmp_path) -> None:
        path = tmp_path / "cookies.json"
        payload = [{"name": "a", "value": "1"}]
        sr.atomic_write(path, json.dumps(payload) + "\n")
        assert json.loads(path.read_text(encoding="utf-8")) == payload
