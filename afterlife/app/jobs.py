"""Background job manager for long-running library / analysis operations.

Long tasks return ``202 Accepted`` with a job id. Consumers either poll
``GET /jobs/{id}`` or stream ``GET /jobs/{id}/events`` (Server-Sent Events).

The store is in-process and bounded; it is deliberately simple so the service
stays dependency free. For multi-replica deployments swap :class:`JobManager`
for a Redis-backed one behind the same interface.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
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

    def to_snapshot(self) -> dict:
        return {**self.public(), "events": list(self.events)}

    @classmethod
    def from_snapshot(cls, data: dict) -> "Job":
        return cls(
            id=str(data["id"]),
            name=str(data["name"]),
            status=str(data.get("status", "queued")),
            created_at=float(data.get("created_at", 0.0)),
            started_at=data.get("started_at"),
            finished_at=data.get("finished_at"),
            result=data.get("result"),
            error=data.get("error"),
            events=list(data.get("events") or []),
        )


def _safe_job_id(job_id: str) -> bool:
    return bool(job_id) and job_id.isalnum()


class JobManager:
    def __init__(
        self,
        max_workers: int = 4,
        keep: int = 200,
        store_dir: Optional[str | Path] = None,
    ):
        self._executor = ThreadPoolExecutor(max_workers=max_workers,
                                            thread_name_prefix="antra-job")
        self._jobs: dict[str, Job] = {}
        self._order: list[str] = []
        self._keep = max(1, keep)
        self._lock = threading.Lock()
        raw_dir = store_dir if store_dir is not None else os.environ.get("ANTRA_JOBS_DIR", "").strip()
        self._store_dir: Optional[Path] = Path(raw_dir) if raw_dir else None
        if self._store_dir is not None:
            self._store_dir.mkdir(parents=True, exist_ok=True)

    def _persist(self, job: Job) -> None:
        if self._store_dir is None:
            return
        payload = json.dumps(job.to_snapshot(), default=str)
        target = self._store_dir / f"{job.id}.json"
        fd, tmp_name = tempfile.mkstemp(dir=self._store_dir, prefix=f".{job.id}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload)
            os.replace(tmp_name, target)
        except Exception:  # noqa: BLE001 - best-effort cross-worker sync
            try:
                os.unlink(tmp_name)
            except OSError:
                pass

    def _load_from_disk(self, job_id: str) -> Optional[Job]:
        if self._store_dir is None or not _safe_job_id(job_id):
            return None
        path = self._store_dir / f"{job_id}.json"
        if not path.is_file():
            return None
        try:
            return Job.from_snapshot(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, KeyError):
            return None

    def submit(self, name: str, fn: Callable[..., Any], *args, **kwargs) -> Job:
        job = Job(id=uuid.uuid4().hex, name=name)
        with self._lock:
            self._jobs[job.id] = job
            self._order.append(job.id)
            self._evict_locked()
            job.events.append({"type": "queued", "at": time.time()})
            self._persist(job)
        future = self._executor.submit(self._run, job, fn, args, kwargs)
        future.add_done_callback(lambda _f: None)
        return job

    def _run(self, job: Job, fn: Callable[..., Any], args, kwargs) -> None:
        job.status = "running"
        job.started_at = time.time()
        job.events.append({"type": "started", "at": job.started_at})
        self._persist(job)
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
            self._persist(job)

    def get(self, job_id: str) -> Job:
        job = self._jobs.get(job_id)
        if job is None:
            job = self._load_from_disk(job_id)
        if job is None:
            raise NotFound(f"job not found: {job_id}")
        return job

    def list(self) -> list[Job]:
        by_id: dict[str, Job] = {j: self._jobs[j] for j in self._order if j in self._jobs}
        if self._store_dir is not None:
            for path in self._store_dir.glob("*.json"):
                if path.stem in by_id:
                    continue
                loaded = self._load_from_disk(path.stem)
                if loaded is not None:
                    by_id[loaded.id] = loaded
        return sorted(by_id.values(), key=lambda j: j.created_at)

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
