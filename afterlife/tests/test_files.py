"""Offline tests for the local file endpoints."""


def test_inspect_success(client, monkeypatch):
    import app.routers.files as files_router

    monkeypatch.setattr(
        files_router, "inspect_file",
        lambda path: {"path": path, "codec": "flac", "sample_rate": 44100},
    )
    r = client.post("/api/v1/files/inspect", json={"path": "/music/a.flac"})
    assert r.status_code == 200
    body = r.json()
    assert body["path"] == "/music/a.flac"
    assert body["codec"] == "flac"


def test_analyze_success(client, monkeypatch):
    import app.routers.files as files_router

    monkeypatch.setattr(
        files_router, "analyze_file",
        lambda path, spectrogram, spectrogram_size: {
            "path": path,
            "inspection": {"codec": "flac"},
            "loudness": {"integrated_lufs": -14.2},
            "spectrogram": spectrogram,
            "spectrogram_size": spectrogram_size,
        },
    )
    r = client.post("/api/v1/files/analyze", json={"path": "/music/a.flac"})
    assert r.status_code == 200
    body = r.json()
    assert body["path"] == "/music/a.flac"
    assert body["inspection"]["codec"] == "flac"
    assert body["loudness"]["integrated_lufs"] == -14.2


def test_lyrics_success(client, monkeypatch):
    import app.routers.files as files_router

    monkeypatch.setattr(
        files_router, "get_lyrics",
        lambda track: {
            "plain": "hello\nworld",
            "synced": "[00:01.00]hello\n[00:02.00]world",
            "has_timing": True,
            "line_count": 2,
        },
    )
    r = client.post("/api/v1/files/lyrics",
                    json={"track": {"title": "Song", "artists": ["Artist"]}})
    assert r.status_code == 200
    body = r.json()
    assert body["has_timing"] is True
    assert body["line_count"] == 2


def test_tag_success(client, monkeypatch):
    import app.routers.files as files_router

    monkeypatch.setattr(
        files_router, "tag_file",
        lambda path, track, provenance: {"path": path, "tagged": True},
    )
    r = client.post(
        "/api/v1/files/tag",
        json={"path": "/music/a.flac",
              "track": {"title": "Song", "artists": ["Artist"]}},
    )
    assert r.status_code == 200
    assert r.json() == {"path": "/music/a.flac", "tagged": True}


def test_tag_forbidden(client, monkeypatch):
    import app.routers.files as files_router
    from app.errors import Forbidden

    def boom(path, track, provenance):
        raise Forbidden("writes disabled")

    monkeypatch.setattr(files_router, "tag_file", boom)
    r = client.post(
        "/api/v1/files/tag",
        json={"path": "/music/a.flac",
              "track": {"title": "Song", "artists": ["Artist"]}},
    )
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "forbidden"


def test_inspect_missing_path_validation(client):
    r = client.post("/api/v1/files/inspect", json={})
    assert r.status_code == 422
