"""Playlist export / import endpoint tests (offline, engine monkeypatched)."""
import os

SAMPLE_TRACKS = [{"title": "Song", "artists": ["Artist"], "album": "Album"}]


def _summary(path, fmt, track_count=1):
    return {
        "path": path,
        "format": fmt,
        "track_count": track_count,
        "columns": ["title", "artist"],
        "omitted_columns": [],
        "bytes": 42,
    }


def test_formats_returns_five(client):
    r = client.get("/api/v1/playlists/formats")
    assert r.status_code == 200
    assert r.json() == {"formats": ["csv", "m3u8", "xspf", "json", "txt"]}


def test_export_save_path_requires_writes(client):
    library = os.environ["ANTRA_LIBRARY_ROOT"]
    r = client.post(
        "/api/v1/playlists/export",
        json={
            "tracks": SAMPLE_TRACKS,
            "format": "csv",
            "save_path": os.path.join(library, "playlist.csv"),
        },
    )
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "forbidden"


def test_export_save_path_with_writes(client, monkeypatch):
    import app.routers.playlists as pl
    from app.config import reset_settings_cache

    monkeypatch.setenv("ANTRA_ALLOW_WRITES", "1")
    reset_settings_cache()

    def fake_export(tracks, fmt, out_path, *, playlist_title=None,
                    source_url=None, audio_extension=".flac"):
        return _summary(out_path, fmt, len(tracks))

    monkeypatch.setattr(pl, "export_playlist", fake_export)

    library = os.environ["ANTRA_LIBRARY_ROOT"]
    target = os.path.join(library, "playlist.csv")
    r = client.post(
        "/api/v1/playlists/export",
        json={"tracks": SAMPLE_TRACKS, "format": "csv", "save_path": target},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["path"] == target
    assert body["format"] == "csv"
    assert body["track_count"] == 1


def test_export_without_save_path_returns_file(client, monkeypatch):
    import app.routers.playlists as pl

    def fake_export(tracks, fmt, out_path, *, playlist_title=None,
                    source_url=None, audio_extension=".flac"):
        with open(out_path, "wb") as handle:
            handle.write(b"col1,col2\n1,2\n")
        return _summary(out_path, fmt, len(tracks))

    monkeypatch.setattr(pl, "export_playlist", fake_export)

    r = client.post(
        "/api/v1/playlists/export",
        json={"tracks": SAMPLE_TRACKS, "format": "csv"},
    )
    assert r.status_code == 200
    assert r.content
    assert r.headers["content-type"].startswith("text/plain")


def test_import_playlist(client, monkeypatch):
    import app.routers.playlists as pl

    def fake_import(path, **_kwargs):
        assert os.path.exists(path)
        return {"name": "Mix", "track_count": 1, "tracks": []}

    monkeypatch.setattr(pl, "import_playlist", fake_import)

    r = client.post(
        "/api/v1/playlists/import",
        files={"file": ("p.csv", b"a,b\n1,2\n", "text/csv")},
    )
    assert r.status_code == 200
    assert r.json() == {"name": "Mix", "track_count": 1, "tracks": []}


def test_export_invalid_format(client):
    r = client.post(
        "/api/v1/playlists/export",
        json={"tracks": SAMPLE_TRACKS, "format": "xml"},
    )
    assert r.status_code == 422
