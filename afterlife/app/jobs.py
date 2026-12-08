"""Background job manager for long-running library / analysis operations.

Long tasks return ``202 Accepted`` with a job id. Consumers either poll
``GET /jobs/{id}`` or stream ``GET /jobs/{id}/events`` (Server-Sent Events).

The store is in-process and bounded; it is deliberately simple so the service
stays dependency free. For multi-replica deployments swap :class:`JobManager`
for a Redis-backed one behind the same interface.
"""
from __future__ import annotations

import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from .errors import NotFound


@dataclass
class Job:
    id: str
    name: str
    status: str = "queued"  # queued | running | succeeded | failed
    created_at: float = field(default_factory=time.time)
    started_at: Optional[float] = None
    finished_at: Optional[float] = None
    result: Any = None
    error: Optional[str] = None
    events: list[dict] = field(default_factory=list)

    def public(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "status": self.status,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_seconds": (
                round((self.finished_at or time.time()) - (self.started_at or self.created_at), 3)
            ),
            "result": self.result,
            "error": self.error,
        }

    @property
    def terminal(self) -> bool:
        return self.status in {"succeeded", "failed"}


class JobManager:
    def __init__(self, max_workers: int = 4, keep: int = 200):
        self._executor = ThreadPoolExecutor(max_workers=max_workers,
                                            thread_name_prefix="antra-job")
        self._jobs: dict[str, Job] = {}
        self._order: list[str] = []
        self._keep = max(1, keep)
        self._lock = threading.Lock()

    def submit(self, name: str, fn: Callable[..., Any], *args, **kwargs) -> Job:
        job = Job(id=uuid.uuid4().hex, name=name)
        with self._lock:
            self._jobs[job.id] = job
            self._order.append(job.id)
            self._evict_locked()
            job.events.append({"type": "queued", "at": time.time()})
        future = self._executor.submit(self._run, job, fn, args, kwargs)
        future.add_done_callback(lambda _f: None)
        return job

    def _run(self, job: Job, fn: Callable[..., Any], args, kwargs) -> None:
        job.status = "running"
        job.started_at = time.time()
        job.events.append({"type": "started", "at": job.started_at})
        try:
            job.result = fn(*args, **kwargs)
            job.status = "succeeded"
        except Exception as exc:  # noqa: BLE001 - surfaced to the consumer
            job.status = "failed"
            job.error = str(exc)
        finally:
            job.finished_at = time.time()
            job.events.append({
                "type": "finished",
                "status": job.status,
                "at": job.finished_at,
            })

    def get(self, job_id: str) -> Job:
        job = self._jobs.get(job_id)
        if job is None:
            raise NotFound(f"job not found: {job_id}")
        return job

    def list(self) -> list[Job]:
        return [self._jobs[j] for j in self._order if j in self._jobs]

    def _evict_locked(self) -> None:
        while len(self._order) > self._keep:
            oldest = self._order.pop(0)
            self._jobs.pop(oldest, None)


_manager: Optional[JobManager] = None


def get_job_manager() -> JobManager:
    global _manager
    if _manager is None:
        _manager = JobManager()
    return _manager


def reset_job_manager() -> None:
    global _manager
    if _manager is not None:
        _manager = JobManager()
    _manager = None
