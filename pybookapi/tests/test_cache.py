from __future__ import annotations

import asyncio

import pytest

from app.cache import TTLCache


async def test_cache_hit_and_miss() -> None:
    cache = TTLCache()
    calls = 0

    async def factory() -> str:
        nonlocal calls
        calls += 1
        return "value"

    assert await cache.get_or_set("k", 60, factory) == "value"
    assert await cache.get_or_set("k", 60, factory) == "value"
    assert calls == 1
    assert cache.peek("k") == "value"
    assert len(cache) == 1


async def test_cache_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    cache = TTLCache()
    monkeypatch.setattr("app.cache.time.monotonic", lambda: 100.0)
    await cache.get_or_set("k", 10, _factory("a"))
    monkeypatch.setattr("app.cache.time.monotonic", lambda: 111.0)
    assert cache.peek("k") is None
    assert await cache.get_or_set("k", 10, _factory("b")) == "b"


async def test_cache_coalesces_inflight() -> None:
    cache = TTLCache()
    calls = 0

    async def factory() -> str:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.01)
        return "value"

    results = await asyncio.gather(
        *(cache.get_or_set("k", 60, factory) for _ in range(20))
    )
    assert results == ["value"] * 20
    assert calls == 1


def _factory(value: str):  # type: ignore[no-untyped-def]
    async def inner() -> str:
        return value

    return inner
