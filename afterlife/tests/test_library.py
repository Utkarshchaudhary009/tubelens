"""Library maintenance endpoint tests (offline, engine faked via monkeypatch)."""
import time

import app.routers.library as lib
from app.errors import Forbidden


def _wait_for_job(client, job_id, timeout=5.0):
    deadline = time.time() + timeout
    body = None
    while time.time() < deadline:
        body = client.get(f"/api/v1/jobs/{job_id}").json()
        if body["status"] in {"succeeded", "failed"}:
            return body
        time.sleep(0.05)
    return body


def test_duplicate_albums(client, monkeypatch):
    groups = [
        {"album": "A", "duplicates": [{"path": "/x/a1"}, {"path": "/x/a2"}]},
        {"album": "B", "duplicates": [{"path": "/x/b1"}]},
    ]
    monkeypatch.setattr(lib, "find_duplicate_albums", lambda root: groups)

    r = client.get("/api/v1/library/duplicates/albums")
    assert r.status_code == 200
    body = r.json()
    assert body["count"] == 2
    assert body["groups"] == groups
    assert "root" in body


def test_cleanup_candidates(client, monkeypatch):
    candidates = [
        {"path": "/x/.DS_Store", "size_bytes": 10},
        {"path": "/x/cover.tmp", "size_bytes": 5},
    ]
    monkeypatch.setattr(lib, "find_cleanup_candidates", lambda root: candidates)

    r = client.get("/api/v1/library/cleanup/candidates")
    assert r.status_code == 200
    body = r.json()
    assert body["count"] == 2
    assert body["candidates"] == candidates


def test_dedupe_albums_job(client, monkeypatch):
    expected = {"dry_run": True, "groups": [], "duplicate_albums": 0}
    monkeypatch.setattr(lib, "_run_dedupe_albums", lambda *a, **k: expected)

    r = client.post("/api/v1/library/dedupe/albums", json={"dry_run": True})
    assert r.status_code == 202
    body = r.json()
    assert body["job_id"]
    assert body["poll_url"] == f"/api/v1/jobs/{body['job_id']}"
    assert body["events_url"] == f"/api/v1/jobs/{body['job_id']}/events"

    status_body = _wait_for_job(client, body["job_id"])
    assert status_body["status"] == "succeeded"
    assert status_body["result"] == expected


def test_cleanup_write_failure_reports_failed_job(client, monkeypatch):
    def fake_cleanup(root, *, dry_run=True):
        if not dry_run:
            raise Forbidden("write operations are disabled")
        return {"dry_run": True, "candidates": []}

    monkeypatch.setattr(lib, "cleanup_project_junk", fake_cleanup)

    r = client.post("/api/v1/library/cleanup", json={"dry_run": False})
    assert r.status_code == 202
    job_id = r.json()["job_id"]

    status_body = _wait_for_job(client, job_id)
    assert status_body["status"] == "failed"
    assert "write operations are disabled" in status_body["error"]


def test_root_outside_library_rejected(client):
    r = client.get("/api/v1/library/duplicates/albums", params={"root": "/etc"})
    assert r.status_code == 400
    assert r.json()["error"]["code"] == "unsafe_request"
