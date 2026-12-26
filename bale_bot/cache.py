from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from typing import Any


class TTLCache:
    """Small bounded cache with in-process request coalescing."""

    def __init__(self, max_items: int = 512) -> None:
        self._items: dict[str, tuple[float, Any]] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._max_items = max_items

    def peek(self, key: str) -> Any | None:
        item = self._items.get(key)
        if item is None:
            return None
        return item[1] if item[0] > time.monotonic() else None

    def put(self, key: str, value: Any, ttl: float) -> None:
        if ttl <= 0:
            return
        now = time.monotonic()
        if len(self._items) >= self._max_items:
            self._items = {k: v for k, v in self._items.items() if v[0] > now}
            if len(self._items) >= self._max_items:
                oldest = min(self._items, key=lambda k: self._items[k][0])
                self._items.pop(oldest, None)
        self._items[key] = (now + ttl, value)

    async def get_or_load(
        self, key: str, ttl: float, loader: Callable[[], Awaitable[Any]]
    ) -> Any:
        cached = self.peek(key)
        if cached is not None:
            return cached
        lock = self._locks.setdefault(key, asyncio.Lock())
        try:
            async with lock:
                cached = self.peek(key)
                if cached is not None:
                    return cached
                value = await loader()
                self.put(key, value, ttl)
                return value
        finally:
            if not lock.locked():
                self._locks.pop(key, None)

    def clear(self) -> None:
        self._items.clear()
