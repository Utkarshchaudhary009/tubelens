"""FastAPI application factory for the Antra metadata & library API."""
from __future__ import annotations

import logging
import os
import uuid
from contextlib import asynccontextmanager

import anyio
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from . import __version__
from .config import get_settings
from .errors import AppError
from .scaler import get_load_tracker
from .routers import (
    catalog,
    files,
    jobs,
    library,
    metadata,
    playlists,
    suggest,
    system,
)

logger = logging.getLogger("antra_api")


def _error_payload(exc: AppError, request_id: str | None) -> dict:
    return {
        "error": {
            "code": exc.code,
            "message": exc.message,
            "details": exc.details,
        },
        "request_id": request_id,
    }


def create_app() -> FastAPI:
    settings = get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI):  # noqa: ARG001
        try:
            max_threads = int(os.environ.get("ANTRA_API_MAX_THREADS", "64"))
        except ValueError:
            max_threads = 64
        if max_threads > 0:
            limiter = anyio.to_thread.current_default_thread_limiter()
            limiter.total_tokens = max(limiter.total_tokens, max_threads)
        logger.info("Antra API starting (engine=%s)", settings.engine_path)
        yield
        logger.info("Antra API stopping")

    app = FastAPI(
        title="Antra API",
        version=__version__,
        description=(
            "Metadata, artwork, lyrics and local-library management endpoints "
            "around the Antra engine. Audio acquisition endpoints are "
            "intentionally not exposed."
        ),
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Request-ID"],
    )

    @app.middleware("http")
    async def request_context(request: Request, call_next):
        request_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex
        request.state.request_id = request_id
        track = request.url.path not in {"/health", "/api/v1/system/health"}
        tracker = get_load_tracker() if track else None
        active = tracker.enter() if tracker is not None else 0
        try:
            response = await call_next(request)
        finally:
            if tracker is not None:
                tracker.exit()
        response.headers["X-Request-ID"] = request_id
        if tracker is not None and os.environ.get("ANTRA_LOAD_DIR"):
            try:
                threshold = max(1, int(os.environ.get("AFTERLIFE_SCALE_UP_IN_FLIGHT", "2")))
            except ValueError:
                threshold = 2
            if active >= threshold:
                response.headers.setdefault("Connection", "close")
        return response

    @app.exception_handler(AppError)
    async def handle_app_error(request: Request, exc: AppError):
        return JSONResponse(
            status_code=exc.status_code,
            content=_error_payload(exc, getattr(request.state, "request_id", None)),
        )

    @app.exception_handler(Exception)
    async def handle_unexpected(request: Request, exc: Exception):  # noqa: BLE001
        logger.exception("Unhandled error: %s", exc)
        return JSONResponse(
            status_code=500,
            content={
                "error": {"code": "internal_error", "message": "internal server error",
                          "details": None},
                "request_id": getattr(request.state, "request_id", None),
            },
        )

    @app.get("/health", tags=["system"])
    async def health_alias():
        return system.health()

    app.include_router(system.router, prefix="/api/v1", tags=["system"])
    app.include_router(catalog.router, prefix="/api/v1", tags=["catalog"])
    app.include_router(metadata.router, prefix="/api/v1", tags=["metadata"])
    app.include_router(files.router, prefix="/api/v1", tags=["files"])
    app.include_router(library.router, prefix="/api/v1", tags=["library"])
    app.include_router(playlists.router, prefix="/api/v1", tags=["playlists"])
    app.include_router(jobs.router, prefix="/api/v1", tags=["jobs"])
    app.include_router(suggest.router, prefix="/api/v1", tags=["suggest"])

    @app.get("/", include_in_schema=False)
    async def root():
        return {
            "name": "Antra API",
            "version": __version__,
            "docs": "/docs",
            "openapi": "/openapi.json",
            "health": "/health",
        }

    return app


app = create_app()
