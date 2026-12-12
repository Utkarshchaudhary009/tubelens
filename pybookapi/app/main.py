from __future__ import annotations

import re
import time
import uuid
from collections.abc import Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup
from fastapi import FastAPI, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from .cache import TTLCache
from .config import settings
from .connectors._util import slugify
from .connectors.base import Connector, ConnectorError
from .errors import APIError, error_response, is_public_url
from .http import close_client, get_client
from .models import Asset, CategoryInfo, Kind, SearchResponse, SourceInfo, Work
from .registry import build_connectors
from .service import SearchService
from .tts.engine import TTSService
from .tts.router import create_tts_router

_WEB = Path(__file__).resolve().parent.parent / "web"
_DOWNLOAD_TIMEOUT = httpx.Timeout(30.0, connect=8.0)


def _is_public_url(url: str) -> bool:
    return is_public_url(url)


def _download_filename(asset: Asset, work: Work) -> str:
    path = unquote(urlparse(asset.url).path)
    name = Path(path).name
    suffix = f".{asset.format.lower()}"
    if not name or not name.lower().endswith(suffix):
        name = slugify(work.title)
    if not name.lower().endswith(suffix):
        name = f"{name}{suffix}"
    safe = re.sub(r"[^\w.\- ]+", "_", name).strip(" .")
    return (safe or f"download{suffix}")[:140]


def _resolve_interstitial(html_text: str, base_url: str) -> str | None:
    soup = BeautifulSoup(html_text, "html.parser")
    meta = soup.find("meta", attrs={"http-equiv": lambda v: bool(v and v.lower() == "refresh")})
    if meta and meta.get("content"):
        match = re.search(
            r"url\s*=\s*['\"]?([^'\";\s]+)", str(meta["content"]), re.IGNORECASE
        )
        if match:
            return urljoin(base_url, match.group(1).strip())
    link = soup.select_one("a[href*='get.php'][href*='key=']")
    if link and link.get("href"):
        return urljoin(base_url, str(link["href"]))
    return None


def _error(
    status: int,
    code: str,
    message: str,
    hint: str | None = None,
) -> JSONResponse:
    return error_response(status, code, message, hint)


def create_app(
    connectors: Sequence[Connector] | None = None,
    tts_service: TTSService | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):  # type: ignore[no-untyped-def]
        if getattr(app.state, "service", None) is None:
            client = get_client()
            app.state.service = SearchService(
                build_connectors(client),
                TTLCache(settings.cache_max_entries),
            )
            app.state.owns_client = True
        if settings.tts_enabled and getattr(app.state, "tts", None) is None:
            app.state.tts = TTSService()
        if (
            settings.tts_enabled
            and settings.tts_preload
            and getattr(app.state, "tts", None) is not None
        ):
            await app.state.tts.backend.ensure_ready()
        yield
        if getattr(app.state, "owns_client", False):
            await close_client()

    app = FastAPI(
        title="pybookapi",
        version="1.0.0",
        description=(
            "Federated reading-content API: books, audiobooks, comics and papers "
            "from public and open sources. Personal use."
        ),
        lifespan=lifespan,
    )

    if connectors is not None:
        app.state.service = SearchService(
            list(connectors), TTLCache(settings.cache_max_entries)
        )
        app.state.owns_client = False
    if tts_service is not None:
        app.state.tts = tts_service
    elif settings.tts_enabled:
        app.state.tts = TTSService()

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )
    app.add_middleware(GZipMiddleware, minimum_size=1024)

    @app.middleware("http")
    async def request_headers(request: Request, call_next: Any):  # type: ignore[no-untyped-def]
        request_id = request.headers.get("X-Request-Id") or uuid.uuid4().hex
        started = time.perf_counter()
        response = await call_next(request)
        response.headers["X-Request-Id"] = request_id
        response.headers["X-Response-Time-ms"] = (
            f"{(time.perf_counter() - started) * 1000:.1f}"
        )
        return response

    @app.exception_handler(APIError)
    async def api_error_handler(request: Request, exc: APIError) -> JSONResponse:
        return _error(exc.status, exc.code, exc.message, exc.hint)

    @app.exception_handler(RequestValidationError)
    async def validation_handler(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        first = exc.errors()[0] if exc.errors() else {}
        field = ".".join(str(part) for part in first.get("loc", ())[1:]) or "query"
        message = first.get("msg", "invalid request")
        return _error(
            400,
            "invalid_request",
            f"{field}: {message}",
            "check the query parameters against /docs",
        )

    @app.exception_handler(ConnectorError)
    async def connector_handler(
        request: Request, exc: ConnectorError
    ) -> JSONResponse:
        return _error(
            502,
            "upstream_error",
            str(exc),
            "the upstream source failed; retry or pick another source",
        )

    @app.get("/", include_in_schema=False)
    async def root(request: Request) -> Any:
        if "text/html" in request.headers.get("accept", ""):
            return RedirectResponse("/ui/")
        return {
            "name": "pybookapi",
            "version": "1.0.0",
            "docs": "/docs",
            "endpoints": [
                "/api/v1/search?q=...",
                "/api/v1/top",
                "/api/v1/categories",
                "/api/v1/works/{source}:{id}",
                "/api/v1/download/{source}:{id}?index=0",
                "/api/v1/sources",
                "/healthz",
                "/ui/",
            ],
        }

    @app.get("/healthz")
    async def healthz(request: Request) -> dict[str, Any]:
        service: SearchService = request.app.state.service
        return {
            "status": "ok",
            "sources": len(service.connectors),
            "cache_entries": len(service.cache),
        }

    @app.get("/api/v1/sources", response_model=list[SourceInfo])
    async def list_sources(request: Request) -> list[SourceInfo]:
        service: SearchService = request.app.state.service
        return service.source_infos()

    @app.get("/api/v1/categories", response_model=list[CategoryInfo])
    async def list_categories(request: Request) -> list[CategoryInfo]:
        service: SearchService = request.app.state.service
        return service.categories()

    def _parse_filters(
        service: SearchService,
        *,
        sources: str | None,
        kinds: str | None,
        format_param: str | None,
        year_from: int | None,
        year_to: int | None,
    ) -> tuple[list[str] | None, list[Kind] | None, list[str] | None]:
        if year_from is not None and year_to is not None and year_from > year_to:
            raise APIError(
                400,
                "invalid_request",
                "year_from must be less than or equal to year_to",
            )
        source_ids = None
        if sources:
            source_ids = [part.strip() for part in sources.split(",") if part.strip()]
            unknown = [sid for sid in source_ids if sid not in service.by_id]
            if unknown:
                raise APIError(
                    400,
                    "unknown_source",
                    f"unknown source(s): {', '.join(unknown)}",
                    f"available sources: {', '.join(service.by_id)}",
                )
        kind_values = None
        if kinds:
            try:
                kind_values = [
                    Kind(part.strip().lower())
                    for part in kinds.split(",")
                    if part.strip()
                ]
            except ValueError as exc:
                raise APIError(
                    400,
                    "unknown_kind",
                    str(exc),
                    "valid kinds: " + ", ".join(kind.value for kind in Kind),
                ) from exc
        formats = (
            [part.strip().lower() for part in format_param.split(",") if part.strip()]
            if format_param
            else None
        )
        return source_ids, kind_values, formats

    @app.get("/api/v1/top", response_model=SearchResponse)
    async def top_books(
        request: Request,
        limit: int = Query(settings.default_limit, ge=1, le=settings.max_limit),
        offset: int = Query(0, ge=0),
        sources: str | None = Query(
            None, description="Comma-separated source ids, e.g. gutendex,openlibrary"
        ),
        kinds: str | None = Query(
            None, description="Comma-separated kinds: book,audiobook,comics,paper"
        ),
        category: str | None = Query(
            None, min_length=1, description="Optional category or subject, e.g. fiction"
        ),
        downloadable: bool = Query(
            False, description="Exclude results without a downloadable file attachment"
        ),
        format: str | None = Query(
            None, description="Comma-separated file formats, e.g. epub,pdf"
        ),
        year_from: int | None = Query(None, ge=1, description="Earliest year"),
        year_to: int | None = Query(None, ge=1, description="Latest year"),
        language: str | None = Query(
            None, min_length=2, description="Language code or name, e.g. en"
        ),
    ) -> SearchResponse:
        service: SearchService = request.app.state.service
        source_ids, kind_values, formats = _parse_filters(
            service,
            sources=sources,
            kinds=kinds,
            format_param=format,
            year_from=year_from,
            year_to=year_to,
        )
        return await service.top(
            limit=limit,
            offset=offset,
            source_ids=source_ids,
            kinds=kind_values,
            year_from=year_from,
            year_to=year_to,
            language=language,
            category=category,
            downloadable=downloadable,
            formats=formats,
        )

    @app.get("/api/v1/search", response_model=SearchResponse)
    async def search(
        request: Request,
        q: str | None = Query(
            None, min_length=1, description="Free-text query (optional with category)"
        ),
        limit: int = Query(settings.default_limit, ge=1, le=settings.max_limit),
        offset: int = Query(0, ge=0),
        sources: str | None = Query(
            None, description="Comma-separated source ids, e.g. gutendex,openlibrary"
        ),
        kinds: str | None = Query(
            None, description="Comma-separated kinds: book,audiobook,comics,paper"
        ),
        sort: str = Query(
            "relevance",
            pattern="^(interleave|relevance)$",
            description=(
                "relevance ranks by title/author match (ties keep source "
                "diversity); interleave is pure round-robin"
            ),
        ),
        category: str | None = Query(
            None, min_length=1, description="Category or subject, e.g. fiction, science"
        ),
        downloadable: bool = Query(
            False, description="Exclude results without a downloadable file attachment"
        ),
        format: str | None = Query(
            None, description="Comma-separated file formats, e.g. epub,pdf"
        ),
        year_from: int | None = Query(None, ge=1, description="Earliest year"),
        year_to: int | None = Query(None, ge=1, description="Latest year"),
        language: str | None = Query(
            None, min_length=2, description="Language code or name, e.g. en"
        ),
    ) -> SearchResponse:
        service: SearchService = request.app.state.service
        query = (q or "").strip()
        clean_category = (category or "").strip()
        if not query and not clean_category:
            raise APIError(
                400,
                "invalid_request",
                "q or category must be provided",
                "pass ?q=dune, ?category=fiction, or use /api/v1/top",
            )
        source_ids, kind_values, formats = _parse_filters(
            service,
            sources=sources,
            kinds=kinds,
            format_param=format,
            year_from=year_from,
            year_to=year_to,
        )
        return await service.search(
            query,
            limit=limit,
            offset=offset,
            source_ids=source_ids,
            kinds=kind_values,
            sort=sort,
            year_from=year_from,
            year_to=year_to,
            language=language,
            category=clean_category or None,
            downloadable=downloadable,
            formats=formats,
        )

    @app.get("/api/v1/works/{work_id:path}", response_model=Work)
    async def work_detail(request: Request, work_id: str) -> Work:
        service: SearchService = request.app.state.service
        try:
            work = await service.detail(work_id)
        except ValueError as exc:
            raise APIError(400, "invalid_work_id", str(exc)) from exc
        except KeyError as exc:
            raise APIError(
                400,
                "unknown_source",
                f"unknown source {exc.args[0]!r}",
                f"available sources: {', '.join(service.by_id)}",
            ) from exc
        if work is None:
            raise APIError(
                404,
                "not_found",
                f"no work found for {work_id}",
                "use an id returned by /api/v1/search",
            )
        return work

    @app.get("/api/v1/download/{work_id:path}", include_in_schema=True)
    async def download(
        request: Request,
        work_id: str,
        index: int = Query(0, ge=0, description="Asset index from the work detail"),
        inline: bool = Query(False, description="Serve inline instead of attachment"),
    ) -> StreamingResponse:
        service: SearchService = request.app.state.service
        try:
            work = await service.detail(work_id)
        except ValueError as exc:
            raise APIError(400, "invalid_work_id", str(exc)) from exc
        except KeyError as exc:
            raise APIError(
                400,
                "unknown_source",
                f"unknown source {exc.args[0]!r}",
                f"available sources: {', '.join(service.by_id)}",
            ) from exc
        if work is None:
            raise APIError(
                404,
                "not_found",
                f"no work found for {work_id}",
                "use an id returned by /api/v1/search",
            )
        if not work.assets:
            raise APIError(
                404,
                "asset_not_found",
                f"{work_id} has no downloadable assets",
                "open the source page instead",
            )
        if index >= len(work.assets):
            raise APIError(
                404,
                "asset_not_found",
                f"{work_id} has no asset at index {index}",
                f"valid indexes: 0..{len(work.assets) - 1}",
            )
        asset = work.assets[index]
        if not _is_public_url(asset.url):
            raise APIError(
                400,
                "unsafe_asset_url",
                "asset URL is not a public http(s) URL",
                "open the source page instead",
            )
        client = get_client()
        headers: dict[str, str] = {}
        if range_header := request.headers.get("range"):
            headers["Range"] = range_header
        try:
            upstream_request = client.build_request(
                "GET", asset.url, headers=headers, timeout=_DOWNLOAD_TIMEOUT
            )
            upstream = await client.send(upstream_request, stream=True)
        except httpx.HTTPError as exc:
            raise APIError(
                502,
                "upstream_error",
                f"download failed: {type(exc).__name__}: {exc}",
                "retry or open the source page",
            ) from exc
        if upstream.url and not _is_public_url(str(upstream.url)):
            await upstream.aclose()
            raise APIError(
                400,
                "unsafe_asset_url",
                "asset URL redirected to a non-public URL",
                "open the source page instead",
            )
        if upstream.status_code >= 400:
            await upstream.aclose()
            raise APIError(
                502,
                "upstream_error",
                f"upstream returned HTTP {upstream.status_code}",
                "the file may be restricted; open the source page",
            )
        ctype = upstream.headers.get("content-type", "").lower()
        if asset.format.lower() != "html" and (
            "text/html" in ctype or "application/xhtml+xml" in ctype
        ):
            raw_html = await upstream.aread()
            base_url = str(upstream.url or asset.url)
            await upstream.aclose()
            target = _resolve_interstitial(
                raw_html[:262144].decode("utf-8", errors="ignore"), base_url
            )
            if not target:
                raise APIError(
                    502,
                    "upstream_error",
                    "upstream returned an HTML page instead of the file",
                    "open the source page to download directly",
                )
            if not _is_public_url(target):
                raise APIError(
                    400,
                    "unsafe_asset_url",
                    "interstitial redirected to a non-public URL",
                    "open the source page instead",
                )
            try:
                upstream = await client.send(
                    client.build_request(
                        "GET", target, headers=headers, timeout=_DOWNLOAD_TIMEOUT
                    ),
                    stream=True,
                )
            except httpx.HTTPError as exc:
                raise APIError(
                    502,
                    "upstream_error",
                    f"download failed: {type(exc).__name__}: {exc}",
                    "retry or open the source page",
                ) from exc
            if upstream.url and not _is_public_url(str(upstream.url)):
                await upstream.aclose()
                raise APIError(
                    400,
                    "unsafe_asset_url",
                    "asset URL redirected to a non-public URL",
                    "open the source page instead",
                )
            if upstream.status_code >= 400:
                await upstream.aclose()
                raise APIError(
                    502,
                    "upstream_error",
                    f"upstream returned HTTP {upstream.status_code}",
                    "the file may be restricted; open the source page",
                )
        disposition = "inline" if inline else "attachment"
        response_headers = {
            "Content-Disposition": (
                f'{disposition}; filename="{_download_filename(asset, work)}"'
            )
        }
        for name in (
            "content-type",
            "content-range",
            "accept-ranges",
            "etag",
            "last-modified",
        ):
            value = upstream.headers.get(name)
            if value:
                response_headers[name] = value
        if upstream.headers.get("content-encoding") is None:
            length = upstream.headers.get("content-length")
            if length:
                response_headers["content-length"] = length

        async def chunks():
            try:
                async for chunk in upstream.aiter_bytes():
                    yield chunk
            finally:
                await upstream.aclose()

        return StreamingResponse(
            chunks(),
            status_code=upstream.status_code,
            headers=response_headers,
        )

    if settings.tts_enabled:
        app.include_router(create_tts_router())

    if _WEB.is_dir():
        app.mount("/ui", StaticFiles(directory=_WEB, html=True), name="ui")

    return app


app = create_app()
