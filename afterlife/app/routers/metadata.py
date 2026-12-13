"""Track metadata, artwork proxy and availability endpoints."""
from __future__ import annotations

import logging
from typing import Literal, Optional

from fastapi import APIRouter, Depends, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, StreamingResponse

from ..deps import rate_limit
from ..errors import BadRequest
from ..engine import fetch_artwork, lookup_availability, resolve_metadata, download_by_url
from ..models import MetadataResponse
from ..streaming import (
    iter_stream,
    open_stream,
    resolve_stream_target,
    response_headers,
)

logger = logging.getLogger(__name__)

router = APIRouter(dependencies=[Depends(rate_limit)])


@router.get("/track/metadata", response_model=MetadataResponse)
async def track_metadata(
    url: str = Query(..., min_length=1, description="Track or playlist URL"),
    fetch_lyrics: Optional[bool] = None,
    enrich_album_data: Optional[bool] = None,
) -> MetadataResponse:
    data = await run_in_threadpool(
        resolve_metadata,
        url,
        fetch_lyrics=fetch_lyrics,
        enrich_album_data=enrich_album_data,
    )
    return MetadataResponse(**data)


@router.get("/artwork")
async def artwork(
    url: str = Query(..., min_length=1, description="Artwork URL"),
    size: Optional[int] = Query(None, ge=16, le=3000),
) -> Response:
    data, content_type = await run_in_threadpool(fetch_artwork, url, size)
    return Response(
        content=data,
        media_type=content_type,
        headers={"Cache-Control": "public, max-age=86400"},
    )


async def _streaming_response(
    request: Request,
    url: str,
    output_format: str,
    fetch_lyrics: Optional[bool],
    enrich_album_data: Optional[bool],
) -> Optional[Response]:
    """Try to relay the mirror's native stream; ``None`` means fall back.

    Runs the blocking resolve/search in the threadpool so it cannot freeze the
    event loop (the same reason the download path needs it).
    """
    try:
        target = await run_in_threadpool(
            resolve_stream_target,
            url,
            output_format=output_format,
            fetch_lyrics=fetch_lyrics,
            enrich_album_data=enrich_album_data,
        )
        if target is None:
            return None

        range_header = request.headers.get("range")
        upstream = await run_in_threadpool(open_stream, target, range_header)
        if upstream.status_code in (200, 206):
            return StreamingResponse(
                iter_stream(upstream),
                status_code=upstream.status_code,
                media_type=upstream.headers.get("Content-Type", target.media_type),
                headers=response_headers(upstream, target),
            )
        # A mirror rejection (busy/expired/unsupported) is not fatal: the
        # download path has retries and cross-source fallback of its own.
        logger.info(
            "[stream] upstream %s returned %s — falling back to download",
            target.source,
            upstream.status_code,
        )
        upstream.close()
    except Exception:  # noqa: BLE001 - streaming is an optimisation, never required
        logger.warning("[stream] fast path failed — falling back to download", exc_info=True)
    return None


@router.get(
    "/track/download",
    summary="Download a track as a file, or relay its source stream",
    description=(
        "Returns the audio for the first track resolved from `url`.\n\n"
        "**Mode selection (`stream`, opt-in)**\n\n"
        "- `stream=false` (default): Antra downloads the track, transcodes it "
        "to `format`, embeds cover art/lyrics when available, then serves the "
        "finished file. Most metadata-rich, but TTFB equals the whole "
        "download + encode + tag pipeline.\n"
        "- `stream=true`: relay the source mirror's native `/api/stream/{id}` "
        "body directly to the client. No local download, transcode, or tag "
        "step, so TTFB is much lower. The file keeps only the tags the source "
        "already provides (Antra-embedded cover art/lyrics are not added).\n\n"
        "Streaming is applied only when the resolved source can serve `format` "
        "natively: Apple ALAC/AAC, Qobuz FLAC, and Tidal FLAC/AAC. Encrypted "
        "sources (Deezer) or cases that need a local transcode (e.g. Apple to "
        "FLAC, any source to MP3) automatically fall back to the download "
        "path, as does any upstream error. The response is always audio, but "
        "`stream=true` does not guarantee a raw relay.\n\n"
        "Both modes return the audio bytes in the body; `Content-Type` is "
        "`audio/mp4` or `audio/flac` for the delivered container."
    ),
    response_class=Response,
    response_description="Audio bytes for the first resolved track.",
    responses={
        200: {
            "description": (
                "Audio body: a raw source relay when `stream=true` and the "
                "source/format pair is natively streamable, otherwise a "
                "finished downloaded file."
            ),
            "content": {
                "audio/mp4": {},
                "audio/flac": {},
                "application/octet-stream": {},
            },
        },
        400: {"description": "No track resolved, or no file was produced."},
        422: {"description": "Missing `url` or an unsupported `format`."},
    },
)
async def track_download(
    request: Request,
    url: str = Query(..., min_length=1, description="Track or playlist URL"),
    fetch_lyrics: Optional[bool] = None,
    enrich_album_data: Optional[bool] = None,
    stream: bool = Query(
        False,
        description=(
            "Opt-in streaming fast path. `false` (default) downloads, "
            "transcodes and tags, then serves the finished file. `true` "
            "relays the source's native stream without a local transcode or "
            "tag step (much lower TTFB, but fewer embedded tags). Falls back "
            "to the download path when the source or `format` is not natively "
            "streamable."
        ),
    ),
    output_format: Literal[
        "source", "flac", "alac", "m4a", "aac", "mp3",
        "lossless-16", "lossless-24", "alac-16", "alac-24",
    ] = Query(
        "m4a",
        alias="format",
        description=(
            "Audio output format. Defaults to AAC in an M4A container. With "
            "`stream=true`, only formats the resolved source serves natively "
            "are relayed; other pairs use the download path."
        ),
    ),
) -> Response:
    if stream:
        streamed = await _streaming_response(
            request, url, output_format, fetch_lyrics, enrich_album_data
        )
        if streamed is not None:
            return streamed

    results = await run_in_threadpool(
        download_by_url,
        url,
        fetch_lyrics=fetch_lyrics,
        enrich_album_data=enrich_album_data,
        output_format=output_format,
    )
    if not results:
        raise BadRequest("no download result")
    file_path = results[0].get("file_path")
    if not file_path:
        raise BadRequest("no file produced")
    from pathlib import Path
    p = Path(file_path)
    if not p.exists():
        raise BadRequest("downloaded file not found")
    return FileResponse(path=str(p), filename=p.name,
                       media_type="application/octet-stream")


@router.get("/availability")
async def availability(
    url: str = Query(..., min_length=1, description="Album URL"),
) -> dict:
    return await run_in_threadpool(lookup_availability, url)
