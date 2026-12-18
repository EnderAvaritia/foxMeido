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
