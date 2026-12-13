"""Direct upstream streaming fast-path tests (offline)."""
from __future__ import annotations

from types import SimpleNamespace

import app.routers.metadata as metadata
from app.streaming import StreamTarget, build_stream_target


class _FakeSession:
    headers = {
        "X-API-Key": "test-key",
        "User-Agent": "antra-test",
        "Accept": "application/json",
        "Cookie": "must-not-be-forwarded",
    }


class _FakeAdapter:
    def __init__(self, name, base=None, mirrors=None, stream_params=None):
        self.name = name
        self._base = base
        self._mirrors = mirrors or []
        self._session = _FakeSession()
        if stream_params is not None:
            self._stream_params = lambda: stream_params

    def _get_working_mirror(self):
        return self._mirrors[0]


class _FakeResult:
    def __init__(self, stream_id="123", audio_format="alac", title="A Song"):
        self.stream_id = stream_id
        self.audio_format = SimpleNamespace(value=audio_format)
        self.title = title


def test_apple_m4a_uses_native_aac_and_forwards_only_needed_headers():
    adapter = _FakeAdapter("apple", mirrors=["https://apple.example/"])
    target = build_stream_target(adapter, _FakeResult(), "m4a")

    assert target is not None
    assert target.url == "https://apple.example/api/stream/123"
    assert target.params == {"format": "aac", "progressive": "1"}
    assert target.media_type == "audio/mp4"
    assert target.filename.endswith(".m4a")
    assert target.headers == {
        "X-API-Key": "test-key",
        "User-Agent": "antra-test",
        "Accept": "application/json",
    }


def test_apple_source_stays_alac():
    adapter = _FakeAdapter("apple", mirrors=["https://apple.example"])
    target = build_stream_target(adapter, _FakeResult(audio_format="alac"), "source")

    assert target is not None
    assert target.params == {"progressive": "1"}
    assert target.media_type == "audio/mp4"


def test_apple_cannot_stream_flac():
    adapter = _FakeAdapter("apple", mirrors=["https://apple.example"])
    assert build_stream_target(adapter, _FakeResult(), "flac") is None


def test_apple_without_mirror_is_not_streamable():
    adapter = _FakeAdapter("apple", mirrors=[])
    adapter._get_working_mirror = lambda: ""
    assert build_stream_target(adapter, _FakeResult(), "m4a") is None


def test_qobuz_flac_streams_raw():
    adapter = _FakeAdapter("qobuz_mirror", base="https://qobuz.example/")
    target = build_stream_target(adapter, _FakeResult(audio_format="flac"), "flac")

    assert target is not None
    assert target.url == "https://qobuz.example/api/stream/123"
    assert target.params == {}
    assert target.media_type == "audio/flac"
    assert target.filename.endswith(".flac")


def test_qobuz_does_not_claim_aac():
    adapter = _FakeAdapter("qobuz_mirror", base="https://qobuz.example")
    assert build_stream_target(adapter, _FakeResult(), "m4a") is None


def test_tidal_aac_uses_prefer_aac_and_m4a_container():
    adapter = _FakeAdapter(
        "tidal_mirror",
        base="https://tidal.example",
        stream_params={"prefer_aac": "1"},
    )
    target = build_stream_target(adapter, _FakeResult(audio_format="aac"), "aac")

    assert target is not None
    assert target.params == {"prefer_aac": "1"}
    assert target.media_type == "audio/mp4"
    assert target.filename.endswith(".m4a")


def test_tidal_flac_streams_raw():
    adapter = _FakeAdapter(
        "tidal_mirror", base="https://tidal.example", stream_params={"strict_24": "1"}
    )
    target = build_stream_target(adapter, _FakeResult(audio_format="flac"), "flac")

    assert target is not None
    assert target.params == {"strict_24": "1"}
    assert target.media_type == "audio/flac"
    assert target.filename.endswith(".flac")


def test_deezer_and_unknown_sources_fall_back():
    assert build_stream_target(
        _FakeAdapter("deezer_mirror", base="https://deezer.example"),
        _FakeResult(),
        "flac",
    ) is None
    assert build_stream_target(
        _FakeAdapter("youtube", base="https://youtube.example"),
        _FakeResult(audio_format="mp3"),
        "mp3",
    ) is None


def test_missing_stream_id_falls_back():
    adapter = _FakeAdapter("qobuz_mirror", base="https://qobuz.example")
    assert build_stream_target(adapter, _FakeResult(stream_id=None), "flac") is None


class _FakeUpstream:
    def __init__(self, status_code=200, body=(b"audio", b"-data")):
        self.status_code = status_code
        self.headers = {
            "Content-Type": "audio/mp4",
            "Content-Length": str(sum(len(part) for part in body)),
            "Accept-Ranges": "bytes",
        }
        self._body = body
        self.closed = False

    def iter_content(self, chunk_size):
        yield from self._body

    def close(self):
        self.closed = True


def _target():
    return StreamTarget(
        url="https://apple.example/api/stream/123",
        params={"format": "aac", "progressive": "1"},
        headers={"X-API-Key": "test-key"},
        media_type="audio/mp4",
        filename="A Song.m4a",
        source="apple",
    )


def test_streaming_route_relays_upstream(monkeypatch):
    upstream = _FakeUpstream()
    monkeypatch.setattr(metadata, "resolve_stream_target", lambda *a, **k: _target())
    monkeypatch.setattr(metadata, "open_stream", lambda target, range_header=None: upstream)

    from fastapi.testclient import TestClient
    from app.main import create_app

    client = TestClient(create_app())
    r = client.get(
        "/api/v1/track/download",
        params={"url": "https://example.com/track", "stream": "true"},
    )

    assert r.status_code == 200
    assert r.content == b"audio-data"
    assert r.headers["content-type"].startswith("audio/mp4")
    assert r.headers["accept-ranges"] == "bytes"
    assert "A Song.m4a" in r.headers["content-disposition"]
    assert upstream.closed is True


def test_streaming_route_falls_back_when_upstream_rejects(monkeypatch, tmp_path):
    upstream = _FakeUpstream(status_code=503, body=(b"busy",))
    monkeypatch.setattr(metadata, "resolve_stream_target", lambda *a, **k: _target())
    monkeypatch.setattr(metadata, "open_stream", lambda target, range_header=None: upstream)

    output = tmp_path / "fallback.m4a"
    output.write_bytes(b"downloaded")
    monkeypatch.setattr(
        metadata, "download_by_url", lambda *a, **k: [{"file_path": str(output)}]
    )

    from fastapi.testclient import TestClient
    from app.main import create_app

    client = TestClient(create_app())
    r = client.get(
        "/api/v1/track/download",
        params={"url": "https://example.com/track", "stream": "true"},
    )

    assert r.status_code == 200
    assert r.content == b"downloaded"
    assert upstream.closed is True


def test_streaming_route_falls_back_when_not_streamable(monkeypatch, tmp_path):
    monkeypatch.setattr(metadata, "resolve_stream_target", lambda *a, **k: None)

    output = tmp_path / "fallback.flac"
    output.write_bytes(b"flac")
    monkeypatch.setattr(
        metadata, "download_by_url", lambda *a, **k: [{"file_path": str(output)}]
    )

    from fastapi.testclient import TestClient
    from app.main import create_app

    client = TestClient(create_app())
    r = client.get(
        "/api/v1/track/download",
        params={"url": "https://example.com/track", "stream": "true", "format": "flac"},
    )

    assert r.status_code == 200
    assert r.content == b"flac"


def test_openapi_documents_stream_mode_as_opt_in(client):
    spec = client.get("/openapi.json").json()
    op = spec["paths"]["/api/v1/track/download"]["get"]

    params = {p["name"]: p for p in op["parameters"]}
    stream = params["stream"]
    assert stream["schema"]["default"] is False
    assert "Opt-in" in stream["description"]
    assert "Falls back" in stream["description"]

    description = op["description"]
    assert "stream=false" in description
    assert "stream=true" in description
    assert "fall back" in description
    assert "audio/mp4" in description and "audio/flac" in description

    content = op["responses"]["200"]["content"]
    assert "audio/mp4" in content and "audio/flac" in content
