"""Catalog search, artist, discography and discovery endpoints."""
from __future__ import annotations

from typing import Literal, Optional

from fastapi import APIRouter, Depends, Query
from fastapi.concurrency import run_in_threadpool

from ..deps import rate_limit
from ..engine import (
    get_discovery,
    get_discovery_genres,
    get_discography,
    search_artists,
    search_catalog,
)
from ..models import ArtistSearchResponse, SearchResponse

router = APIRouter(dependencies=[Depends(rate_limit)])


@router.get("/search", response_model=SearchResponse)
async def search(
    q: str = Query(..., min_length=1, description="Song, album or artist text"),
    kind: Literal["song", "album", "artist"] = "song",
    source: Literal["apple", "spotify"] = "apple",
    limit: int = Query(25, ge=1, le=100),
) -> SearchResponse:
    results = await run_in_threadpool(
        search_catalog, q, kind=kind, source=source, limit=limit
    )
    actual_source = source
    if results:
        actual_source = results[0].get("source") or source
    return SearchResponse(
        query=q, kind=kind, source=actual_source,
        count=len(results), results=results,
    )


@router.get("/artists/search", response_model=ArtistSearchResponse)
async def artists_search(
    q: str = Query(..., min_length=1),
    source: Literal["apple", "spotify"] = "spotify",
) -> ArtistSearchResponse:
    results = await run_in_threadpool(search_artists, q, source=source)
    actual_source = source
    if results:
        actual_source = results[0].get("source") or source
    return ArtistSearchResponse(
        query=q, source=actual_source, count=len(results), results=results)


@router.get("/discography")
async def discography(
    artist_url: str = Query(..., description="Spotify/Apple/Amazon artist URL"),
) -> dict:
    return await run_in_threadpool(get_discography, artist_url)


@router.get("/discovery")
async def discovery(
    source: Literal["apple", "spotify"] = "apple",
    storefront: str = Query("us", min_length=2, max_length=2),
    genre_id: Optional[str] = None,
    genre_name: Optional[str] = None,
) -> dict:
    return await run_in_threadpool(
        get_discovery,
        source=source,
        storefront=storefront,
        genre_id=genre_id,
        genre_name=genre_name,
    )


@router.get("/discovery/genres")
async def discovery_genres(
    source: Literal["apple", "spotify"] = "apple",
    storefront: str = Query("us", min_length=2, max_length=2),
) -> dict:
    genres = await run_in_threadpool(
        get_discovery_genres, source=source, storefront=storefront
    )
    return {"source": source, "count": len(genres), "genres": genres}
