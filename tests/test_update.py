from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from plugins import update


def test_parse_time_validation():
    assert update._parseTime("09:30") == (9, 30)
    assert update._parseTime("6") == (6, 0)
    with pytest.raises(ValueError):
        update._parseTime("25:00")
    with pytest.raises(ValueError):
        update._parseTime("abc")


def test_is_superuser(monkeypatch):
    monkeypatch.setattr(
        update,
        "get_driver",
        lambda: SimpleNamespace(config=SimpleNamespace(superusers={"10001"})),
    )
    assert update._is_superuser(SimpleNamespace(user_id=10001)) is True
    assert update._is_superuser(SimpleNamespace(user_id=10002)) is False


def test_parse_ids_supports_commas_and_spaces():
    assert update._parse_ids("10001, 10002，10003\nabc") == {10001, 10002, 10003}


def test_is_authorized_supports_allowlists(monkeypatch):
    monkeypatch.setattr(
        update,
        "get_driver",
        lambda: SimpleNamespace(config=SimpleNamespace(superusers={"10001"})),
    )
    env = {
        "UPDATE_ALLOW_USERS": "10002，10003",
        "UPDATE_ALLOW_GROUPS": "20001, 20002",
    }
    monkeypatch.setattr(update, "_readDotenv", lambda key: env.get(key, ""))

    # SUPERUSERS 始终放行，不受群号/名单限制
    assert update._is_authorized(SimpleNamespace(user_id=10001, group_id=99999)) is True
    # 允许名单内的 QQ 号（群聊/私聊均可）
    assert update._is_authorized(SimpleNamespace(user_id=10002)) is True
    assert update._is_authorized(SimpleNamespace(user_id=10003, group_id=99999)) is True
    # 允许名单群内的任意成员
    assert update._is_authorized(SimpleNamespace(user_id=10004, group_id=20001)) is True
    assert update._is_authorized(SimpleNamespace(user_id=10004, group_id=20002)) is True
    # 不在名单内 / 私聊不受群名单放行
    assert update._is_authorized(SimpleNamespace(user_id=10004, group_id=99999)) is False
    assert update._is_authorized(SimpleNamespace(user_id=10004)) is False


def test_is_authorized_defaults_to_superusers_only(monkeypatch):
    monkeypatch.setattr(
        update,
        "get_driver",
        lambda: SimpleNamespace(config=SimpleNamespace(superusers={"10001"})),
    )
    monkeypatch.setattr(update, "_readDotenv", lambda key: "")
    assert update._is_authorized(SimpleNamespace(user_id=10001)) is True
    assert update._is_authorized(SimpleNamespace(user_id=10002, group_id=20001)) is False


def test_restart_command_failure_does_not_exit(monkeypatch):
    def boom(*args, **kwargs):
        raise OSError("no such command")

    monkeypatch.setattr(update.subprocess, "Popen", boom)
    assert update._restartViaCommand("definitely-not-a-command") is False


def test_safe_finish_timeout_is_handled(monkeypatch):
    class SlowMatcher:
        async def finish(self, message, **kwargs):
            await asyncio.sleep(1)

    monkeypatch.setattr(update, "SEND_TIMEOUT", 0.01)
    # 超时后应安静返回，不向上抛异常
    asyncio.run(update._safeFinish(SlowMatcher(), "hi"))
