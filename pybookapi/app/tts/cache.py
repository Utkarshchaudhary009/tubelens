from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Generic, TypeVar

T = TypeVar("T")


@dataclass(slots=True)
class _Entry(Generic[T]):
    value: T
    size_bytes: int


class SegmentCache(Generic[T]):
    """Bounded async LRU cache with in-flight coalescing and byte budget."""

    def __init__(
        self,
        *,
        max_entries: int = 512,
        max_bytes: int = 512 * 1024 * 1024,
        disk_dir: Path | None = None,
    ) -> None:
        self._max_entries = max(1, max_entries)
        self._max_bytes = max(1, max_bytes)
        self._disk_dir = disk_dir
        self._items: OrderedDict[str, _Entry[T]] = OrderedDict()
        self._total_bytes = 0
        self._inflight: dict[str, asyncio.Future[T]] = {}

    def get(self, key: str) -> T | None:
        entry = self._items.get(key)
        if entry is None:
            return None
        self._items.move_to_end(key)
        return entry.value

    def set(self, key: str, value: T, size_bytes: int) -> None:
        old = self._items.pop(key, None)
        if old is not None:
            self._total_bytes -= old.size_bytes
        self._items[key] = _Entry(value=value, size_bytes=max(0, size_bytes))
        self._total_bytes += max(0, size_bytes)
        while len(self._items) > self._max_entries or (
            len(self._items) > 1 and self._total_bytes > self._max_bytes
        ):
            _, evicted = self._items.popitem(last=False)
            self._total_bytes -= evicted.size_bytes

    async def get_or_create(
        self,
        key: str,
        loader: Callable[[], Awaitable[tuple[T, int]]],
    ) -> tuple[T, bool]:
        """Return (value, cache_hit) coalescing concurrent identical misses."""
        cached = self.get(key)
        if cached is not None:
            return cached, True

        inflight = self._inflight.get(key)
        if inflight is not None:
            return await inflight, True

        loop = asyncio.get_running_loop()
        future: asyncio.Future[T] = loop.create_future()
        self._inflight[key] = future
        try:
            value, size_bytes = await loader()
            self.set(key, value, size_bytes)
            if not future.done():
                future.set_result(value)
            return value, False
        except BaseException as exc:
            if not future.done():
                future.set_exception(exc)
            raise
        finally:
            self._inflight.pop(key, None)

    def __len__(self) -> int:
        return len(self._items)

    @property
    def total_bytes(self) -> int:
        return self._total_bytes
