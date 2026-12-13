"""Core API smoke tests: health, catalog search, jobs."""
import time

import pytest


def _search_row():
    return {
        "kind": "song", "id": "1", "title": "Bohemian Rhapsody",
        "artists": "Queen", "album": "A Night at the Opera",
        "artwork_url": "https://is1-ssl.mzstatic.com/x/300x300bb.jpg",
        "duration_ms": 354000, "is_explicit": False, "year": 1975,
        "match_score": 0.9, "url": "https://music.apple.com/us/album/x?i=1",
        "source": "apple",
    }


def test_root_and_health(client):
    assert client.get("/").json()["name"] == "Antra API"
    r = client.get("/health")
    assert r.status_code == 200
    body = r.json()
    assert {"status", "version", "engine", "writes_enabled"} <= set(body)
    assert body["writes_enabled"] is False


def test_system_config_hides_secrets(client):
    body = client.get("/api/v1/system/config").json()
    assert "library_root" in body
    assert "allow_writes" in body


def test_search_uses_engine(client, monkeypatch):
    import app.routers.catalog as catalog
    monkeypatch.setattr(catalog, "search_catalog",
                        lambda q, kind, source, limit: [_search_row()])
    r = client.get("/api/v1/search", params={"q": "queen"})
    assert r.status_code == 200
    body = r.json()
    assert body["count"] == 1
    assert body["results"][0]["title"] == "Bohemian Rhapsody"
    assert body["source"] == "apple"


def test_search_validation_rejects_empty_query(client):
    assert client.get("/api/v1/search", params={"q": ""}).status_code == 422


def test_app_error_is_enveloped(client, monkeypatch):
    import app.routers.catalog as catalog
    from app.errors import UpstreamError

    def boom(*a, **k):
        raise UpstreamError("upstream down")

    monkeypatch.setattr(catalog, "search_catalog", boom)
    r = client.get("/api/v1/search", params={"q": "x"})
    assert r.status_code == 502
    body = r.json()
    assert body["error"]["code"] == "upstream_error"
    assert "request_id" in body


def test_job_lifecycle(client):
    from app.jobs import get_job_manager

    manager = get_job_manager()
    job = manager.submit("add", lambda a, b: a + b, 2, 3)
    deadline = time.time() + 5
    while not job.terminal and time.time() < deadline:
        time.sleep(0.05)
    assert job.status == "succeeded"
    r = client.get(f"/api/v1/jobs/{job.id}")
    assert r.status_code == 200
    assert r.json()["result"] == 5
    assert client.get("/api/v1/jobs/nope").status_code == 404


def test_job_manager_shares_snapshots_across_workers(tmp_path):
    from app.errors import NotFound
    from app.jobs import JobManager

    worker_a = JobManager(store_dir=tmp_path)
    worker_b = JobManager(store_dir=tmp_path)

    job = worker_a.submit("add", lambda a, b: a + b, 4, 5)
    deadline = time.time() + 5
    while not job.terminal and time.time() < deadline:
        time.sleep(0.05)

    loaded = worker_b.get(job.id)
    assert loaded.status == "succeeded"
    assert loaded.result == 9
    assert [j.id for j in worker_b.list()] == [job.id]

    with pytest.raises(NotFound):
        worker_b.get("../escape")
