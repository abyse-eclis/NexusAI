from __future__ import annotations

import asyncio
import secrets
import time
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from fastapi import HTTPException


@dataclass(frozen=True)
class Principal:
    id: str
    scopes: frozenset[str]
    application_id: str | None = None
    requests_per_minute: int = 60
    concurrency_limit: int = 1


class RequestLimiter:
    """Per-principal sliding-window rate and active-request limits for one gateway process."""

    def __init__(self):
        self._events: dict[str, deque[float]] = {}
        self._active: dict[str, int] = {}
        self._lock = asyncio.Lock()

    async def consume(self, principal: Principal) -> None:
        now = time.monotonic()
        async with self._lock:
            events = self._events.setdefault(principal.id, deque())
            while events and events[0] <= now - 60:
                events.popleft()
            if len(events) >= principal.requests_per_minute:
                raise HTTPException(429, "Rate limit exceeded", headers={"Retry-After": "60"})
            events.append(now)

    @asynccontextmanager
    async def request(
        self, principal: Principal, *, wait: bool = False, timeout: float = 30, charge: bool = True
    ) -> AsyncIterator[None]:
        if charge:
            await self.consume(principal)
        deadline = time.monotonic() + timeout
        while True:
            async with self._lock:
                active = self._active.get(principal.id, 0)
                if active < principal.concurrency_limit:
                    self._active[principal.id] = active + 1
                    break
            if not wait:
                raise HTTPException(
                    429, "Concurrent request limit exceeded", headers={"Retry-After": "1"}
                )
            if time.monotonic() >= deadline:
                raise HTTPException(429, "Queued request timed out", headers={"Retry-After": "1"})
            await asyncio.sleep(0.05)
        try:
            yield
        finally:
            async with self._lock:
                active = self._active.get(principal.id, 1) - 1
                if active:
                    self._active[principal.id] = active
                else:
                    self._active.pop(principal.id, None)


def secure_equal(left: str, right: str) -> bool:
    return secrets.compare_digest(left, right)
