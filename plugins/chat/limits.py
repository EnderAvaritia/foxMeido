"""limits.py - AI 对话的冷却与会话锁工具。"""

from __future__ import annotations

import asyncio
import threading
import time
from contextlib import asynccontextmanager
from typing import AsyncIterator


class CooldownLimiter:
    """按 key 维度的冷却时间限制器（进程内内存）。"""

    def __init__(self) -> None:
        self._next_allowed: dict[str, float] = {}
        self._lock = threading.Lock()

    def check(
        self, key: str, cooldown_seconds: float, *, now: float | None = None
    ) -> float:
        """返回剩余等待秒数；0 表示放行并记录本次请求。"""
        if cooldown_seconds <= 0:
            return 0.0
        current = time.monotonic() if now is None else now
        with self._lock:
            next_allowed = self._next_allowed.get(key, 0.0)
            if current < next_allowed:
                return next_allowed - current
            self._next_allowed[key] = current + cooldown_seconds
            if len(self._next_allowed) > 4096:
                self._next_allowed = {
                    k: v for k, v in self._next_allowed.items() if v > current
                }
            return 0.0


class SessionLockPool:
    """按会话维度复用 asyncio.Lock，并在无人使用时清理条目。"""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._locks: dict[str, tuple[asyncio.Lock, int]] = {}

    @asynccontextmanager
    async def hold(self, key: str) -> AsyncIterator[None]:
        with self._guard:
            lock, count = self._locks.get(key, (None, 0))
            if lock is None:
                lock = asyncio.Lock()
            self._locks[key] = (lock, count + 1)
        try:
            async with lock:
                yield
        finally:
            with self._guard:
                current = self._locks.get(key)
                if current is None:
                    return
                lock, count = current
                if count <= 1:
                    self._locks.pop(key, None)
                else:
                    self._locks[key] = (lock, count - 1)


class LoopSemaphorePool:
    """按事件循环 + 并发上限复用 asyncio.Semaphore。"""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._semaphores: dict[int, tuple[asyncio.AbstractEventLoop, int, asyncio.Semaphore]] = {}

    def get(self, limit: int) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        key = id(loop)
        with self._guard:
            entry = self._semaphores.get(key)
            if entry is not None and entry[0] is loop and entry[1] == limit:
                return entry[2]
            semaphore = asyncio.Semaphore(max(1, int(limit)))
            self._semaphores[key] = (loop, limit, semaphore)
            return semaphore
