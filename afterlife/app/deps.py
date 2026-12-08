"""Shared FastAPI dependencies: rate limiting and path confinement."""
from __future__ import annotations

import time
from collections import defaultdict, deque
from pathlib import Path
from typing import Optional

from fastapi import Request

from .config import get_settings
from .errors import RateLimited, UnsafeRequest


class SlidingWindowLimiter:
    """Tiny per-key sliding-window limiter (process local, no Redis needed)."""

    def __init__(self, limit_per_minute: int):
        self.limit = max(1, int(limit_per_minute))
        self.window = 60.0
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def check(self, key: str) -> None:
        now = time.monotonic()
        q = self._hits[key]
        while q and now - q[0] > self.window:
            q.popleft()
        if len(q) >= self.limit:
            retry = max(1, int(self.window - (now - q[0])))
            raise RateLimited(
                f"rate limit exceeded ({self.limit}/min)",
                details={"retry_after_seconds": retry},
            )
        q.append(now)


_limiter: Optional[SlidingWindowLimiter] = None


def get_limiter() -> SlidingWindowLimiter:
    global _limiter
    if _limiter is None:
        _limiter = SlidingWindowLimiter(get_settings().rate_limit_per_minute)
    return _limiter


def reset_limiter() -> None:
    global _limiter
    _limiter = None


async def rate_limit(request: Request) -> None:
    """FastAPI dependency enforcing the configured per-IP rate limit."""
    client = request.client.host if request.client else "unknown"
    get_limiter().check(client)


def library_root(root: Optional[str] = None) -> Path:
    """Resolve a requested root and confine it to the configured library root."""
    allowed = get_settings().library_path()
    if not root:
        return allowed
    try:
        candidate = Path(root).expanduser().resolve()
    except (OSError, RuntimeError) as exc:
        raise UnsafeRequest(f"invalid library root: {exc}") from exc
    try:
        candidate.relative_to(allowed)
    except ValueError:
        raise UnsafeRequest(
            f"library root must be inside {allowed}") from None
    return candidate
