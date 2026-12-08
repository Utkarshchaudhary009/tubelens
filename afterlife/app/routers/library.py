"""Local library maintenance: duplicate detection, dedupe and cleanup."""
from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Depends, status
from pydantic import BaseModel

from ..deps import library_root, rate_limit
from ..engine import (
    cleanup_project_junk,
    dedupe_duplicate_albums,
    dedupe_duplicate_songs,
    find_cleanup_candidates,
    find_duplicate_albums,
    find_duplicate_songs,
)
from ..jobs import get_job_manager
from ..models import JobAccepted

router = APIRouter(dependencies=[Depends(rate_limit)])


class LibraryWriteRequest(BaseModel):
    root: Optional[str] = None
    dry_run: bool = True


def _accepted(job: Any) -> JobAccepted:
    return JobAccepted(
        job_id=job.id,
        status=job.status,
        poll_url=f"/api/v1/jobs/{job.id}",
        events_url=f"/api/v1/jobs/{job.id}/events",
    )


def _run_dedupe_albums(root: str, dry_run: bool) -> dict:
    return dedupe_duplicate_albums(root, dry_run=dry_run)


def _run_dedupe_songs(root: str, dry_run: bool) -> dict:
    return dedupe_duplicate_songs(root, dry_run=dry_run)


def _run_cleanup(root: str, dry_run: bool) -> dict:
    return cleanup_project_junk(root, dry_run=dry_run)


@router.get("/library/duplicates/albums")
def duplicate_albums(root: Optional[str] = None) -> dict:
    resolved = library_root(root)
    groups = find_duplicate_albums(str(resolved))
    return {"root": str(resolved), "count": len(groups), "groups": groups}


@router.get("/library/duplicates/songs")
def duplicate_songs(root: Optional[str] = None) -> dict:
    resolved = library_root(root)
    groups = find_duplicate_songs(str(resolved))
    return {"root": str(resolved), "count": len(groups), "groups": groups}


@router.get("/library/cleanup/candidates")
def cleanup_candidates(root: Optional[str] = None) -> dict:
    resolved = library_root(root)
    candidates = find_cleanup_candidates(str(resolved))
    return {"root": str(resolved), "count": len(candidates),
            "candidates": candidates}


@router.post("/library/dedupe/albums", response_model=JobAccepted,
             status_code=status.HTTP_202_ACCEPTED)
def dedupe_albums(payload: LibraryWriteRequest) -> JobAccepted:
    resolved = library_root(payload.root)
    job = get_job_manager().submit(
        "library.dedupe.albums", _run_dedupe_albums,
        str(resolved), payload.dry_run,
    )
    return _accepted(job)


@router.post("/library/dedupe/songs", response_model=JobAccepted,
             status_code=status.HTTP_202_ACCEPTED)
def dedupe_songs(payload: LibraryWriteRequest) -> JobAccepted:
    resolved = library_root(payload.root)
    job = get_job_manager().submit(
        "library.dedupe.songs", _run_dedupe_songs,
        str(resolved), payload.dry_run,
    )
    return _accepted(job)


@router.post("/library/cleanup", response_model=JobAccepted,
             status_code=status.HTTP_202_ACCEPTED)
def cleanup(payload: LibraryWriteRequest) -> JobAccepted:
    resolved = library_root(payload.root)
    job = get_job_manager().submit(
        "library.cleanup", _run_cleanup,
        str(resolved), payload.dry_run,
    )
    return _accepted(job)
