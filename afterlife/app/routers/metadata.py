"""Track metadata, artwork proxy and availability endpoints."""
from __future__ import annotations

from typing import Optional

from fastapi import APIRouter, Depends, Query, Response

from ..deps import rate_limit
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
) -> dict:
    return {"url": url, "results": download_by_url(
        url, fetch_lyrics=fetch_lyrics, enrich_album_data=enrich_album_data)}
async def availability(
    url: str = Query(..., min_length=1, description="Album URL"),
) -> dict:
    return lookup_availability(url)
