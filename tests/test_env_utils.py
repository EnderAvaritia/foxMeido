from __future__ import annotations

import math

from plugins import env_utils


def _use_env_file(monkeypatch, tmp_path, content: bytes):
    env_path = tmp_path / ".env"
    env_path.write_bytes(content)
    monkeypatch.setattr(env_utils, "_PROJECT_ROOT", str(tmp_path))
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    env_utils.clear_dotenv_cache()


def test_parse_preserves_hash_in_quoted_and_unquoted_values(monkeypatch, tmp_path):
    _use_env_file(
        monkeypatch,
        tmp_path,
        (
            'PROMPT="use #tag inside"\n'
            "UNQUOTED=abc#def\n"
            "WITH_COMMENT=value   # trailing comment\n"
            "export EXPORTED=yes\n"
        ).encode("utf-8"),
    )
    assert env_utils._read_dotenv("PROMPT") == "use #tag inside"
    assert env_utils._read_dotenv("UNQUOTED") == "abc#def"
    assert env_utils._read_dotenv("WITH_COMMENT") == "value"
    assert env_utils._read_dotenv("EXPORTED") == "yes"


def test_parse_multiline_quoted_value_and_bom(monkeypatch, tmp_path):
    _use_env_file(
        monkeypatch,
        tmp_path,
        (
            'MULTI="line1\nline2 # keep"\n'
            'AFTER=ok\n'
        ).encode("utf-8-sig"),
    )
    assert env_utils._read_dotenv("MULTI") == "line1\nline2 # keep"
    assert env_utils._read_dotenv("AFTER") == "ok"


def test_os_env_value_preserves_hash(monkeypatch):
    monkeypatch.setenv("TEST_ENV_HASH_KEY", "token#with#hash")
    assert env_utils._read_dotenv("TEST_ENV_HASH_KEY") == "token#with#hash"


def test_env_number_helpers_reject_non_finite(monkeypatch):
    monkeypatch.setenv("TEST_TIMEOUT", "inf")
    monkeypatch.setenv("TEST_COUNT", "not-an-int")
    assert env_utils._env_float("TEST_TIMEOUT", 15.0, minimum=1.0, maximum=60.0) == 15.0
    assert env_utils._env_int("TEST_COUNT", 7, minimum=0, maximum=10) == 7
    value = env_utils._env_float("TEST_TIMEOUT", 1.0)
    assert math.isfinite(value)


def test_proxy_helpers_share_values(monkeypatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:7890")
    monkeypatch.delenv("HTTPS_PROXY", raising=False)
    assert env_utils.get_http_proxy() == "http://127.0.0.1:7890"
    assert env_utils.get_proxies() == {
        "http": "http://127.0.0.1:7890",
        "https": "http://127.0.0.1:7890",
    }
    assert env_utils.get_httpx_proxy() == "http://127.0.0.1:7890"
