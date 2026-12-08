"""Track metadata, artwork proxy and availability endpoints."""
from __future__ import annotations

from typing import Literal, Optional

from fastapi import APIRouter, Depends, Query, Response
from fastapi.responses import FileResponse

from ..deps import rate_limit
from ..errors import BadRequest
from ..engine import fetch_artwork, lookup_availability, resolve_metadata, download_by_url
from ..models import MetadataResponse

router = APIRouter(dependencies=[Depends(rate_limit)])


@router.get("/track/metadata", response_model=MetadataResponse)
async def track_metadata(
    url: str = Query(..., min_length=1, description="Track or playlist URL"),
    fetch_lyrics: Optional[bool] = None,
    enrich_album_data: Optional[bool] = None,
) -> MetadataResponse:
    return MetadataResponse(**resolve_metadata(
        url, fetch_lyrics=fetch_lyrics, enrich_album_data=enrich_album_data))


@router.get("/artwork")
async def artwork(
    url: str = Query(..., min_length=1, description="Artwork URL"),
    size: Optional[int] = Query(None, ge=16, le=3000),
) -> Response:
    data, content_type = fetch_artwork(url, size)
    return Response(
        content=data,
        media_type=content_type,
        headers={"Cache-Control": "public, max-age=86400"},
    )


@router.get("/track/download")
async def track_download(
    url: str = Query(..., min_length=1, description="Track or playlist URL"),
    fetch_lyrics: Optional[bool] = None,
    enrich_album_data: Optional[bool] = None,
    output_format: Literal[
        "source", "flac", "alac", "m4a", "aac", "mp3",
        "lossless-16", "lossless-24", "alac-16", "alac-24",
    ] = Query(
        "m4a",
        alias="format",
        description="Audio output format. Defaults to AAC in an M4A container.",
    ),
) -> FileResponse:
    results = download_by_url(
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
    return lookup_availability(url)
