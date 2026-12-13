"""Local file inspection, analysis, lyrics and tagging endpoints."""
from __future__ import annotations

from fastapi import APIRouter, Depends
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field

from ..deps import rate_limit
from ..engine import analyze_file, get_lyrics, inspect_file, tag_file
from ..models import LyricsResponse, TagResponse

router = APIRouter(dependencies=[Depends(rate_limit)])


class InspectRequest(BaseModel):
    path: str = Field(..., min_length=1)


class AnalyzeRequest(BaseModel):
    path: str = Field(..., min_length=1)
    spectrogram: bool = True
    spectrogram_size: str = "1200x300"


class LyricsRequest(BaseModel):
    track: dict


class TagRequest(BaseModel):
    path: str = Field(..., min_length=1)
    track: dict
    provenance: bool = False


@router.post("/files/inspect")
async def inspect(body: InspectRequest) -> dict:
    return await run_in_threadpool(inspect_file, body.path)


@router.post("/files/analyze")
async def analyze(body: AnalyzeRequest) -> dict:
    return await run_in_threadpool(
        analyze_file,
        body.path,
        spectrogram=body.spectrogram,
        spectrogram_size=body.spectrogram_size,
    )


@router.post("/files/lyrics", response_model=LyricsResponse)
async def lyrics(body: LyricsRequest) -> LyricsResponse:
    return LyricsResponse(**(await run_in_threadpool(get_lyrics, body.track)))


@router.post("/files/tag", response_model=TagResponse)
async def tag(body: TagRequest) -> TagResponse:
    result = await run_in_threadpool(
        tag_file, body.path, body.track, provenance=body.provenance
    )
    return TagResponse(**result)
