"""Job inspection + Server-Sent Events progress stream."""
from __future__ import annotations

import asyncio
import json

from fastapi import APIRouter, Depends, Request
from fastapi.responses import StreamingResponse

from ..deps import rate_limit
from ..jobs import get_job_manager
from ..models import JobStatus

router = APIRouter()


@router.get("/jobs", dependencies=[Depends(rate_limit)])
async def list_jobs() -> dict:
    manager = get_job_manager()
    jobs = [j.public() for j in manager.list()]
    return {"count": len(jobs), "jobs": jobs}


@router.get("/jobs/{job_id}", response_model=JobStatus,
            dependencies=[Depends(rate_limit)])
async def get_job(job_id: str) -> JobStatus:
    return JobStatus(**get_job_manager().get(job_id).public())


@router.get("/jobs/{job_id}/events", dependencies=[Depends(rate_limit)])
async def job_events(job_id: str, request: Request):
    """Server-Sent Events stream that closes when the job reaches a terminal state."""
    manager = get_job_manager()
    job = manager.get(job_id)

    async def stream():
        sent = 0
        # Replay any events produced before the client connected.
        while True:
            if await request.is_disconnected():
                return
            job = manager.get(job_id)
            events = list(job.events)
            while sent < len(events):
                payload = {"job_id": job.id, **events[sent]}
                sent += 1
                yield f"data: {json.dumps(payload)}\n\n"
            if job.terminal:
                yield f"data: {json.dumps({'job_id': job.id, 'type': 'done', 'result': job.result, 'error': job.error})}\n\n"
                return
            await asyncio.sleep(0.4)

    return StreamingResponse(
        stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
