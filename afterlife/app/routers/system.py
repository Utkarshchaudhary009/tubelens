"""System / diagnostics endpoints."""
from __future__ import annotations

from fastapi import APIRouter, Depends

from .. import __version__
from ..config import get_settings
from ..deps import rate_limit
from ..engine import engine_status
from ..models import EngineStatus, HealthResponse

router = APIRouter()


def health() -> HealthResponse:
    settings = get_settings()
    status = engine_status()
    return HealthResponse(
        status="ok" if status.get("available") else "degraded",
        version=__version__,
        engine=EngineStatus(**status),
        writes_enabled=settings.allow_writes,
        library_root=str(settings.library_path()),
    )


@router.get("/system/health", response_model=HealthResponse,
            dependencies=[Depends(rate_limit)])
async def system_health() -> HealthResponse:
    return health()


@router.get("/system/status", response_model=EngineStatus,
            dependencies=[Depends(rate_limit)])
async def system_status() -> EngineStatus:
    return EngineStatus(**engine_status())


@router.get("/system/config", dependencies=[Depends(rate_limit)])
async def system_config() -> dict:
    """Non-secret runtime configuration (never returns credentials)."""
    s = get_settings()
    return {
        "engine_path": s.engine_path,
        "library_root": str(s.library_path()),
        "allow_writes": s.allow_writes,
        "rate_limit_per_minute": s.rate_limit_per_minute,
        "max_artwork_bytes": s.max_artwork_bytes,
        "cors_origins": s.cors_origins,
        "opencode_model": s.opencode_model or None,
    }
