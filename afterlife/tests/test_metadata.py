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
