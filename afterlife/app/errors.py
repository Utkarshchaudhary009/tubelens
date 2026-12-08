"""Error types and JSON error envelope for the Antra API."""
from __future__ import annotations

from typing import Any, Optional


class AppError(Exception):
    """Base class for every handled API error."""

    status_code = 500
    code = "internal_error"

    def __init__(self, message: str, *, code: Optional[str] = None,
                 status_code: Optional[int] = None,
                 details: Optional[Any] = None):
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code
        if status_code is not None:
            self.status_code = status_code
        self.details = details


class BadRequest(AppError):
    status_code = 400
    code = "bad_request"


class Forbidden(AppError):
    status_code = 403
    code = "forbidden"


class NotFound(AppError):
    status_code = 404
    code = "not_found"


class UnsafeRequest(AppError):
    status_code = 400
    code = "unsafe_request"


class EngineUnavailable(AppError):
    status_code = 503
    code = "engine_unavailable"


class FeatureUnavailable(AppError):
    status_code = 503
    code = "feature_unavailable"


class UpstreamError(AppError):
    status_code = 502
    code = "upstream_error"


class RateLimited(AppError):
    status_code = 429
    code = "rate_limited"
