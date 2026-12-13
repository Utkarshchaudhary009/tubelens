"""Metadata, artwork and availability endpoint tests (offline)."""
from __future__ import annotations

import app.routers.metadata as metadata
from app.errors import UnsafeRequest


def _fake_metadata(url, *, fetch_lyrics=None, enrich_album_data=None):
    return {
        "url": url,
        "track_count": 2,
        "playlist_name": "Test Playlist",
        "playlist_owner": "tester",
        "cover_art_url": "https://is1-ssl.mzstatic.com/x/300x300bb.jpg",
        "tracks": [
            {"title": "First", "artists": ["Artist A"], "album": "Album"},
            {"title": "Second", "artists": ["Artist B"], "album": "Album"},
        ],
    }


def test_track_metadata_success(client, monkeypatch):
    monkeypatch.setattr(metadata, "resolve_metadata", _fake_metadata)

    r = client.get("/api/v1/track/metadata",
                   params={"url": "https://example.com/playlist"})
    assert r.status_code == 200
    body = r.json()
    assert body["track_count"] == 2
    assert len(body["tracks"]) == 2
    assert body["tracks"][0]["title"] == "First"
    assert body["playlist_name"] == "Test Playlist"


def test_track_download_defaults_to_m4a(client, monkeypatch, tmp_path):
    output = tmp_path / "download.m4a"
    output.write_bytes(b"audio-data")
    calls = {}

    def fake_download(url, **kwargs):
        calls.update(url=url, **kwargs)
        return [{"file_path": str(output)}]

    monkeypatch.setattr(metadata, "download_by_url", fake_download)
    r = client.get(
        "/api/v1/track/download",
        params={"url": "https://example.com/track"},
    )

    assert r.status_code == 200
    assert r.content == b"audio-data"
    assert calls["output_format"] == "m4a"


def test_track_download_allows_format_override(client, monkeypatch, tmp_path):
    output = tmp_path / "download.flac"
    output.write_bytes(b"flac-data")
    calls = {}

    def fake_download(url, **kwargs):
        calls.update(url=url, **kwargs)
        return [{"file_path": str(output)}]

    monkeypatch.setattr(metadata, "download_by_url", fake_download)
    r = client.get(
        "/api/v1/track/download",
        params={"url": "https://example.com/track", "format": "flac"},
    )

    assert r.status_code == 200
    assert r.content == b"flac-data"
    assert calls["output_format"] == "flac"


def test_track_download_rejects_unknown_format(client):
    r = client.get(
        "/api/v1/track/download",
        params={"url": "https://example.com/track", "format": "wav"},
    )
    assert r.status_code == 422


def test_download_by_url_passes_format_to_antra(monkeypatch):
    from types import SimpleNamespace
    import app.engine as engine

    captured = {}

    class RuntimeOptions:
        def __init__(self, **kwargs):
            self.values = kwargs

    class FakeService:
        def fetch_playlist_tracks(self, url, *, options):
            captured["resolve_options"] = options
            return ["resolved-track"]

        def download_tracks(self, tracks, *, options):
            captured["download_options"] = options
            return []

    monkeypatch.setattr(engine, "require_feature", lambda feature: None)
    monkeypatch.setattr(engine, "get_service", lambda: FakeService())
    monkeypatch.setattr(
        engine,
        "_import",
        lambda dotted: SimpleNamespace(RuntimeOptions=RuntimeOptions),
    )
    monkeypatch.setattr(
        engine,
        "_call",
        lambda feature, fn, *args, **kwargs: fn(*args, **kwargs),
    )

    assert engine.download_by_url(
        "https://example.com/track", output_format="m4a"
    ) == []
    assert captured["download_options"].values["output_format"] == "m4a"


def test_artwork_success(client, monkeypatch):
    monkeypatch.setattr(metadata, "fetch_artwork", lambda url, size: (b"abc", "image/jpeg"))

    r = client.get("/api/v1/artwork", params={"url": "https://example.com/a.jpg"})
    assert r.status_code == 200
    assert r.content == b"abc"
    assert r.headers["content-type"] == "image/jpeg"
    assert "public" in r.headers.get("cache-control", "")


def test_artwork_unsafe_request_enveloped(client, monkeypatch):
    def boom(url, size):
        raise UnsafeRequest("artwork host is not allowlisted")

    monkeypatch.setattr(metadata, "fetch_artwork", boom)

    r = client.get("/api/v1/artwork", params={"url": "https://evil.example/a.jpg"})
    assert r.status_code == 400
    body = r.json()
    assert body["error"]["code"] == "unsafe_request"


def test_availability_success(client, monkeypatch):
    monkeypatch.setattr(
        metadata, "lookup_availability",
        lambda url: {"url": url, "available": True, "regions": ["us"]},
    )

    r = client.get("/api/v1/availability",
                   params={"url": "https://example.com/album"})
    assert r.status_code == 200
    body = r.json()
    assert body["available"] is True
    assert body["regions"] == ["us"]


def test_missing_url_is_422(client):
    assert client.get("/api/v1/track/metadata").status_code == 422
    assert client.get("/api/v1/artwork").status_code == 422
    assert client.get("/api/v1/availability").status_code == 422


def test_sync_handlers_do_not_block_event_loop(monkeypatch, tmp_path):
    import asyncio
    import threading
    import httpx
    from app.main import create_app

    output = tmp_path / "song.m4a"
    output.write_bytes(b"audio")
    started = threading.Event()
    release = threading.Event()

    def slow_download(*args, **kwargs):
        started.set()
        assert release.wait(timeout=3.0), "download was not released"
        return [{"file_path": str(output)}]

    monkeypatch.setattr(metadata, "download_by_url", slow_download)

    async def exercise():
        app = create_app()
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
            dl_task = asyncio.create_task(
                ac.get("/api/v1/track/download", params={"url": "https://example.com/t"})
            )
            while not started.is_set():
                await asyncio.sleep(0.01)
            health = await asyncio.wait_for(ac.get("/health"), timeout=1.0)
            assert health.status_code == 200
            release.set()
            dl_resp = await dl_task
            assert dl_resp.status_code == 200
            assert dl_resp.content == b"audio"

    asyncio.run(exercise())
