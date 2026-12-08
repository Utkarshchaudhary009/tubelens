"""Tests for /api/v1/suggest and the OpenCode adapter."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from app import opencode as opencode_module
from app.config import reset_settings_cache
from app.errors import FeatureUnavailable, UpstreamError
from app.opencode import (
    OpenCodeClient,
    _safe_url,
    extract_json,
    normalize_suggestions,
)


def test_extract_json_accepts_fences_and_prose():
    text = 'Here you go:\n```json\n{"mix": {"title": "Late night"}}\n```\nEnjoy.'
    assert extract_json(text)["mix"]["title"] == "Late night"


def test_extract_json_recovers_object_from_prose():
    assert extract_json('sure: {"songs": []} thanks')["songs"] == []


def test_extract_json_rejects_non_json():
    with pytest.raises(UpstreamError):
        extract_json("not json at all")


def test_normalize_suggestions_dedupes_and_caps():
    data = {
        "mix": [
            {"title": "A", "artist": "X"},
            {"title": "A", "artist": "X"},
            {"title": "B"},
        ],
        "playlist": {"title": "P", "songs": [{"name": "C", "artists": ["Y", "Z"]}]},
        "artist": "The Q",
        "songs": [
            {"title": "D", "artist": "W", "reason": "r"},
            {"title": "D", "artist": "W"},
            {"title": "D", "artist": "V"},
        ],
    }
    result = normalize_suggestions(data)
    assert [t["title"] for t in result["mix"]["tracks"]] == ["A", "B"]
    assert result["playlists"][0]["tracks"][0] == {"title": "C", "artist": "Y, Z"}
    assert result["artists"] == [{"name": "The Q", "reason": None}]
    assert [song["artist"] for song in result["songs"]] == ["W", "V"]
    assert result["songs"][0]["reason"] == "r"


def test_normalize_keeps_distinct_untitled_playlists():
    result = normalize_suggestions({
        "mix": {"tracks": [{"title": "seed"}]},
        "playlists": [
            {"tracks": [{"title": "a"}]},
            {"tracks": [{"title": "b"}]},
        ],
    })
    assert len(result["playlists"]) == 2
    assert [p["title"] for p in result["playlists"]] == ["Playlist", "Playlist"]


def test_normalize_suggestions_requires_usable_output():
    with pytest.raises(UpstreamError):
        normalize_suggestions(
            {"mix": {"tracks": []}, "playlists": [], "artists": [], "songs": []})


def test_suggest_route_returns_normalized_payload(client, monkeypatch):
    from app.routers import suggest as suggest_router

    class FakeClient:
        async def suggest(self, artist: str, song: str):
            assert (artist, song) == ("Radiohead", "Creep")
            return {
                "mix": {
                    "title": "Late night",
                    "description": None,
                    "tracks": [{"title": "Creep", "artist": "Radiohead"}],
                },
                "playlists": [],
                "artists": [],
                "songs": [],
            }

    monkeypatch.setattr(suggest_router, "OpenCodeClient", FakeClient)
    response = client.get(
        "/api/v1/suggest", params={"artist": " Radiohead ", "song": "Creep"})
    assert response.status_code == 200
    body = response.json()
    assert body["seed"] == {"artist": "Radiohead", "song": "Creep"}
    assert body["mix"]["tracks"][0]["title"] == "Creep"
    assert response.headers["X-Request-ID"]


def test_suggest_route_rejects_blank_input(client):
    response = client.get(
        "/api/v1/suggest", params={"artist": "   ", "song": "Creep"})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "bad_request"


def test_suggest_route_requires_both_params(client):
    response = client.get("/api/v1/suggest", params={"artist": "Radiohead"})
    assert response.status_code == 422


def test_suggest_route_maps_unavailable_server(client, monkeypatch):
    from app.routers import suggest as suggest_router

    class FakeClient:
        async def suggest(self, artist: str, song: str):
            raise FeatureUnavailable("server down")

    monkeypatch.setattr(suggest_router, "OpenCodeClient", FakeClient)
    response = client.get(
        "/api/v1/suggest", params={"artist": "A", "song": "B"})
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "feature_unavailable"


def test_suggest_route_maps_upstream_failure(client, monkeypatch):
    from app.routers import suggest as suggest_router

    class FakeClient:
        async def suggest(self, artist: str, song: str):
            raise UpstreamError("model failed")

    monkeypatch.setattr(suggest_router, "OpenCodeClient", FakeClient)
    response = client.get(
        "/api/v1/suggest", params={"artist": "A", "song": "B"})
    assert response.status_code == 502
    assert response.json()["error"]["code"] == "upstream_error"


class _FakeTimeout(Exception):
    pass


class _FakeConnection(Exception):
    pass


class _FakeStatus(Exception):
    status_code = 500


class _FakeAPIError(Exception):
    pass


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    async def json(self):
        return self._payload


class _FakeSession:
    def __init__(self, owner):
        self.owner = owner

    async def create(self):
        return SimpleNamespace(id="ses_test")

    async def delete(self, session_id):
        self.owner.deleted.append(session_id)

    async def messages(self, session_id):
        return self.owner.messages_payload or []

    @property
    def with_raw_response(self):
        return self

    async def chat(self, session_id, **kwargs):
        self.owner.chat = kwargs
        if self.owner.chat_error:
            raise self.owner.chat_error
        if self.owner.raw_parts is not None:
            parts = self.owner.raw_parts
        else:
            parts = [{
                "type": "text",
                "text": json.dumps(self.owner.suggestion),
            }]
        return _FakeResponse({"info": {"role": "assistant"}, "parts": parts})


class _FakeConfig:
    model = "opencode/big-pickle"

    async def get(self):
        return self


class _FakeSdkClient:
    instances: list["_FakeSdkClient"] = []
    raw_parts = None
    messages_payload = None
    chat_error = None

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.deleted: list[str] = []
        self.chat = None
        self.suggestion = {
            "mix": {"tracks": [{"title": "Creep", "artist": "Radiohead"}]},
        }
        self.session = _FakeSession(self)
        self.config = _FakeConfig()
        type(self).instances.append(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None

    async def get(self, path, cast_to=None):
        return ["bash", "edit", "webfetch"]


def _fake_sdk(client_cls=_FakeSdkClient):
    return SimpleNamespace(
        AsyncOpencode=client_cls,
        APITimeoutError=_FakeTimeout,
        APIConnectionError=_FakeConnection,
        APIStatusError=_FakeStatus,
        APIError=_FakeAPIError,
    )


def test_client_uses_server_default_model_and_disables_tools(monkeypatch):
    monkeypatch.setenv("OPENCODE_MODEL", "")
    monkeypatch.setenv("OPENCODE_BASE_URL", "http://127.0.0.1:4096/")
    monkeypatch.setenv("OPENCODE_TIMEOUT", "90")
    monkeypatch.setenv("OPENCODE_SERVER_PASSWORD", "s3cret")
    reset_settings_cache()
    monkeypatch.setattr(opencode_module, "_sdk", lambda: _fake_sdk())
    _FakeSdkClient.instances.clear()

    result = asyncio.run(OpenCodeClient().suggest("Radiohead", "Creep"))

    assert result["mix"]["tracks"][0]["title"] == "Creep"
    instance = _FakeSdkClient.instances[0]
    assert instance.kwargs["base_url"] == "http://127.0.0.1:4096"
    assert instance.kwargs["timeout"] == 90.0
    assert instance.kwargs["max_retries"] == 0
    assert instance.kwargs["default_headers"]["Authorization"].startswith("Basic ")
    assert instance.chat["provider_id"] == "opencode"
    assert instance.chat["model_id"] == "big-pickle"
    assert instance.chat["tools"]["bash"] is False
    assert instance.chat["tools"]["websearch"] is False
    assert instance.deleted == ["ses_test"]


def test_client_pins_explicit_model(monkeypatch):
    monkeypatch.setenv("OPENCODE_MODEL", "anthropic/claude-sonnet-4")
    reset_settings_cache()
    monkeypatch.setattr(opencode_module, "_sdk", lambda: _fake_sdk())
    _FakeSdkClient.instances.clear()

    result = asyncio.run(
        OpenCodeClient(model="custom/model-1").suggest("A", "B"))

    assert result["mix"]["tracks"]
    instance = _FakeSdkClient.instances[0]
    assert instance.chat["provider_id"] == "custom"
    assert instance.chat["model_id"] == "model-1"


def test_client_maps_unreachable_server(monkeypatch):
    class FailingClient(_FakeSdkClient):
        async def __aenter__(self):
            raise _FakeConnection("boom")

    monkeypatch.setattr(opencode_module, "_sdk", lambda: _fake_sdk(FailingClient))
    with pytest.raises(FeatureUnavailable):
        asyncio.run(OpenCodeClient().suggest("A", "B"))


def test_client_maps_timeout(monkeypatch):
    class FailingClient(_FakeSdkClient):
        async def __aenter__(self):
            raise _FakeTimeout("slow")

    monkeypatch.setattr(opencode_module, "_sdk", lambda: _fake_sdk(FailingClient))
    with pytest.raises(UpstreamError):
        asyncio.run(OpenCodeClient().suggest("A", "B"))


def test_client_falls_back_to_messages(monkeypatch):
    fallback = {"mix": {"tracks": [{"title": "From messages"}]}}

    class FallbackClient(_FakeSdkClient):
        raw_parts = []
        messages_payload = [{
            "info": {"role": "assistant"},
            "parts": [{"type": "text", "text": json.dumps(fallback)}],
        }]

    monkeypatch.setattr(
        opencode_module, "_sdk", lambda: _fake_sdk(FallbackClient))
    _FakeSdkClient.instances.clear()

    result = asyncio.run(OpenCodeClient().suggest("A", "B"))

    assert result["mix"]["tracks"][0]["title"] == "From messages"
    assert _FakeSdkClient.instances[0].deleted == ["ses_test"]


def test_client_fails_closed_when_tools_cannot_be_listed(monkeypatch):
    class NoToolsClient(_FakeSdkClient):
        async def get(self, path, cast_to=None):
            raise RuntimeError("no tool ids")

    monkeypatch.setattr(opencode_module, "_sdk", lambda: _fake_sdk(NoToolsClient))
    _FakeSdkClient.instances.clear()

    with pytest.raises(FeatureUnavailable):
        asyncio.run(OpenCodeClient().suggest("A", "B"))
    assert _FakeSdkClient.instances[0].deleted == ["ses_test"]


def test_client_maps_status_error_and_cleans_up(monkeypatch):
    class ErrorClient(_FakeSdkClient):
        chat_error = _FakeStatus("boom")

    monkeypatch.setattr(opencode_module, "_sdk", lambda: _fake_sdk(ErrorClient))
    _FakeSdkClient.instances.clear()

    with pytest.raises(UpstreamError):
        asyncio.run(OpenCodeClient().suggest("A", "B"))
    assert _FakeSdkClient.instances[0].deleted == ["ses_test"]


def test_client_maps_generic_api_error(monkeypatch):
    class ErrorClient(_FakeSdkClient):
        chat_error = _FakeAPIError("validation")

    monkeypatch.setattr(opencode_module, "_sdk", lambda: _fake_sdk(ErrorClient))
    _FakeSdkClient.instances.clear()

    with pytest.raises(UpstreamError):
        asyncio.run(OpenCodeClient().suggest("A", "B"))


def test_client_requires_a_model(monkeypatch):
    class NoModelConfig:
        model = None

        async def get(self):
            return self

    class NoModelClient(_FakeSdkClient):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.config = NoModelConfig()

    monkeypatch.setenv("OPENCODE_MODEL", "")
    reset_settings_cache()
    monkeypatch.setattr(opencode_module, "_sdk", lambda: _fake_sdk(NoModelClient))
    _FakeSdkClient.instances.clear()

    with pytest.raises(FeatureUnavailable):
        asyncio.run(OpenCodeClient().suggest("A", "B"))


def test_safe_url_strips_credentials():
    assert _safe_url("http://user:pass@127.0.0.1:4096/v1") == (
        "http://127.0.0.1:4096/v1")
    assert _safe_url("not a url") == "<configured OpenCode server>"
    assert _safe_url("http://host:bad-port") == "<configured OpenCode server>"
