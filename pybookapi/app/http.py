from __future__ import annotations

import httpx

from .config import settings

_client: httpx.AsyncClient | None = None


def build_client() -> httpx.AsyncClient:
    limits = httpx.Limits(
        max_connections=settings.max_connections,
        max_keepalive_connections=settings.max_keepalive,
    )
    timeout = httpx.Timeout(
        settings.request_timeout, connect=settings.connect_timeout
    )
    return httpx.AsyncClient(
        headers={
            "User-Agent": settings.user_agent,
            "Accept": "application/json, application/atom+xml, application/xml, */*",
        },
        limits=limits,
        timeout=timeout,
        follow_redirects=True,
        http2=True,
    )


def get_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = build_client()
    return _client


def set_client(client: httpx.AsyncClient | None) -> None:
    global _client
    _client = client


async def close_client() -> None:
    global _client
    if _client is not None:
        await _client.aclose()
        _client = None
