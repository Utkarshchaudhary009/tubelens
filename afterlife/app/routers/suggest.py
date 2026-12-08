"""AI suggestions powered by a locally running OpenCode server."""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from ..deps import rate_limit
from ..errors import BadRequest
from ..models import SuggestResponse, SuggestSeed
from ..opencode import OpenCodeClient

router = APIRouter(dependencies=[Depends(rate_limit)])


@router.get("/suggest", response_model=SuggestResponse)
async def suggest(
    artist: str = Query(..., min_length=1, max_length=200,
                        description="Seed artist"),
    song: str = Query(..., min_length=1, max_length=200,
                      description="Seed song"),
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
