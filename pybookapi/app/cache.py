from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from typing import Any

_MISS = object()


class TTLCache:
    """Async LRU + TTL cache with in-flight request coalescing.

    A slow upstream is fetched once even if many requests ask for the same key.
    """

    def __init__(self, max_entries: int = 4096) -> None:
        self._max = max_entries
        self._data: OrderedDict[str, tuple[float, Any]] = OrderedDict()
        self._locks: dict[str, asyncio.Lock] = {}
        self._guard = asyncio.Lock()

    def _get(self, key: str) -> Any:
        entry = self._data.get(key)
        if entry is None:
            return _MISS
        expires, value = entry
        if expires < time.monotonic():
            self._data.pop(key, None)
            return _MISS
        self._data.move_to_end(key)
        return value

    def peek(self, key: str) -> Any | None:
        value = self._get(key)
        return None if value is _MISS else value

    async def get_or_set(
        self, key: str, ttl: float, factory: Callable[[], Awaitable[Any]]
    ) -> Any:
        value = self._get(key)
        if value is not _MISS:
            return value

        async with self._guard:
            lock = self._locks.get(key)
            if lock is None:
                lock = asyncio.Lock()
                self._locks[key] = lock

        async with lock:
            value = self._get(key)
            if value is not _MISS:
                return value
            try:
                value = await factory()
                self._store(key, ttl, value)
                return value
            finally:
                async with self._guard:
                    self._locks.pop(key, None)

    def _store(self, key: str, ttl: float, value: Any) -> None:
        self._data[key] = (time.monotonic() + ttl, value)
        self._data.move_to_end(key)
        while len(self._data) > self._max:
            self._data.popitem(last=False)

    def set(self, key: str, ttl: float, value: Any) -> None:
        self._store(key, ttl, value)

    def delete(self, key: str) -> None:
        self._data.pop(key, None)

    def clear(self) -> None:
        self._data.clear()
        self._locks.clear()

    def __len__(self) -> int:
        return len(self._data)
