"""Playlist export / import endpoints."""
from __future__ import annotations

import os
import tempfile
from pathlib import Path
from typing import Literal, Optional

from fastapi import APIRouter, Depends, File, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask
from pydantic import BaseModel, Field

from ..config import get_settings
from ..deps import library_root, rate_limit
from ..engine import export_playlist, import_playlist
from ..errors import Forbidden
from ..models import PlaylistExportResponse, PlaylistImportResponse

router = APIRouter(dependencies=[Depends(rate_limit)])

FORMATS = ["csv", "m3u8", "xspf", "json", "txt"]
PlaylistFormat = Literal["csv", "m3u8", "xspf", "json", "txt"]


class PlaylistExportRequest(BaseModel):
    tracks: list[dict] = Field(default_factory=list)
    format: PlaylistFormat
    playlist_title: Optional[str] = None
    source_url: Optional[str] = None
    audio_extension: str = ".flac"
    save_path: Optional[str] = None


@router.get("/playlists/formats")
async def playlist_formats() -> dict:
    return {"formats": FORMATS}


def _cleanup_dir(path: str) -> None:
    import shutil
    shutil.rmtree(path, ignore_errors=True)


@router.post(
    "/playlists/export",
    responses={200: {"description": "JSON summary when save_path is set, otherwise the exported file"}},
)
async def export(body: PlaylistExportRequest):
    if body.save_path:
        if not get_settings().allow_writes:
            raise Forbidden(
                "write operations are disabled; set ANTRA_ALLOW_WRITES=1 to enable")
        path = library_root(body.save_path)
        summary = await run_in_threadpool(
            export_playlist,
            body.tracks,
            body.format,
            str(path),
            playlist_title=body.playlist_title,
            source_url=body.source_url,
            audio_extension=body.audio_extension,
        )
        return PlaylistExportResponse(**summary)

    out_dir = tempfile.mkdtemp(prefix="antra-playlist-")
    out_path = os.path.join(out_dir, f"playlist.{body.format}")
    await run_in_threadpool(
        export_playlist,
        body.tracks,
        body.format,
        out_path,
        playlist_title=body.playlist_title,
        source_url=body.source_url,
        audio_extension=body.audio_extension,
    )
    media_type = "text/plain" if body.format in {"csv", "txt"} else "application/octet-stream"
    return FileResponse(
        out_path,
        media_type=media_type,
        filename=f"playlist.{body.format}",
        background=BackgroundTask(_cleanup_dir, out_dir),
    )


@router.post("/playlists/import", response_model=PlaylistImportResponse)
async def import_upload(file: UploadFile = File(...)) -> PlaylistImportResponse:
    suffix = Path(file.filename or "").suffix
    fd, temp_path = tempfile.mkstemp(prefix="antra-import-", suffix=suffix)
    try:
        content = await file.read()
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
        # The temp path is server-created, so it may live outside the library root.
        result = await run_in_threadpool(import_playlist, temp_path, confine=False)
    finally:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
    return PlaylistImportResponse(**result)
