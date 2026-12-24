"""Per-host politeness: minimum interval between requests and concurrency limits."""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncIterator, Awaitable, Callable

__all__ = ["HostRateLimiter"]


class HostRateLimiter:
    """Serialises requests per host and enforces a minimum delay between them."""

    def __init__(
        self,
        default_delay: float = 1.0,
        per_host_concurrency: int = 1,
        global_concurrency: int = 8,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.default_delay = max(0.0, default_delay)
        self.per_host_concurrency = max(1, per_host_concurrency)
        self._global = asyncio.Semaphore(max(1, global_concurrency))
        self._host_semaphores: dict[str, asyncio.Semaphore] = {}
        self._host_locks: dict[str, asyncio.Lock] = {}
        self._next_slot: dict[str, float] = {}
        self._delays: dict[str, float] = {}
        self._clock = clock
        self._sleep = sleep

    def set_delay(self, host: str, delay: float) -> None:
        """Set a host-specific delay (e.g. from ``Crawl-delay``); never lowers the default."""
        self._delays[host] = max(self.default_delay, delay)

    def delay_for(self, host: str) -> float:
        return self._delays.get(host, self.default_delay)

    def penalize(self, host: str, seconds: float) -> None:
        """Push the next request slot of *host* back (e.g. after 429/503)."""
        self._next_slot[host] = max(self._next_slot.get(host, 0.0), self._clock() + seconds)

    @contextlib.asynccontextmanager
    async def slot(self, host: str) -> AsyncIterator[None]:
        semaphore = self._host_semaphores.setdefault(host, asyncio.Semaphore(self.per_host_concurrency))
        lock = self._host_locks.setdefault(host, asyncio.Lock())
        async with semaphore:
            async with lock:
                now = self._clock()
                wait = self._next_slot.get(host, 0.0) - now
                if wait > 0:
                    await self._sleep(wait)
                self._next_slot[host] = max(now, self._next_slot.get(host, 0.0)) + self.delay_for(host)
            async with self._global:
                yield
