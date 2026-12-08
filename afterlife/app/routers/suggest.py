"""AI-powered music suggestions."""
from __future__ import annotations

import asyncio
import re
from typing import Any

from fastapi import APIRouter, Body, Depends, Query

from ..deps import rate_limit
from ..engine import search_catalog
from ..errors import BadRequest
from ..ollama_suggest import OllamaSuggestionClient
from ..models import (
    SuggestResponse,
    SuggestSeed,
    AISuggestResponse,
)
from ..opencode import OpenCodeClient

router = APIRouter(dependencies=[Depends(rate_limit)])


def _norm(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(value or "").lower())


async def _catalog_candidates(query: str) -> list[dict]:
    """Search Apple and Spotify catalogues concurrently; AI still works if unavailable."""
    async def lookup(source: str):
        try:
            return await asyncio.to_thread(
                search_catalog, query, kind="song", source=source, limit=12
            )
        except Exception:  # noqa: BLE001 - catalogue is enrichment, not a hard dependency
            return []

    batches = await asyncio.gather(lookup("apple"), lookup("spotify"))
    rows: list[dict] = []
    seen: set[tuple[str, str]] = set()
    for batch in batches:
        for row in batch:
            title = str(row.get("title") or "").strip()
            artist = str(row.get("artists") or "").strip()
            key = (_norm(title), _norm(artist))
            if not title or key in seen:
                continue
            seen.add(key)
            rows.append({
                "title": title,
                "artist": artist,
                "album": row.get("album"),
                "duration_ms": row.get("duration_ms"),
                "artwork_url": row.get("artwork_url"),
                "url": row.get("url"),
                "catalog_id": row.get("id"),
                "source": row.get("source"),
            })
            if len(rows) >= 20:
                return rows
    return rows


def _attach_catalog_matches(tracks: list[dict], candidates: list[dict]) -> list[dict]:
    by_key = {
        (_norm(item.get("title")), _norm(item.get("artist"))): item
        for item in candidates
    }
    enriched = []
    for track in tracks:
        match = by_key.get((_norm(track.get("title")), _norm(track.get("artist"))))
        enriched.append({
            **track,
            "catalog_verified": match is not None,
            "catalog": match,
        })
    return enriched


@router.post("/suggest", response_model=AISuggestResponse)
async def suggest_from_text(user_input: str = Body(..., min_length=1, max_length=2000)) -> AISuggestResponse:
    user_input = user_input.strip()
    if not user_input:
        raise BadRequest("input must not be blank")
    candidates = await _catalog_candidates(user_input)
    result = await OllamaSuggestionClient().suggest(user_input, candidates)
    tracks = _attach_catalog_matches(
        [track.model_dump() for track in result.tracks], candidates
    )
    return AISuggestResponse(
        input=user_input,
        mode=result.mode,
        title=result.title,
        description=result.description,
        count=len(tracks),
        tracks=tracks,
        catalog_candidates=len(candidates),
        catalog_matches=sum(1 for track in tracks if track["catalog_verified"]),
    )


# Backwards-compatible legacy route. New clients should use POST /suggest with
# one natural-language string in the JSON body.
@router.get("/suggest", response_model=SuggestResponse, include_in_schema=False)
async def suggest(
    artist: str = Query(..., min_length=1, max_length=200),
    song: str = Query(..., min_length=1, max_length=200),
) -> SuggestResponse:
    seed_artist = artist.strip()
    seed_song = song.strip()
    if not seed_artist or not seed_song:
        raise BadRequest("artist and song must not be blank")
    suggestions = await OpenCodeClient().suggest(seed_artist, seed_song)
    return SuggestResponse(
        seed=SuggestSeed(artist=seed_artist, song=seed_song),
        **suggestions,
    )
