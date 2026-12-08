from types import SimpleNamespace

import pytest


def test_post_suggest_accepts_one_natural_language_string(client, monkeypatch):
    from app.routers import suggest as suggest_router

    async def fake_candidates(query):
        assert query == "dreamy night mix"
        return [{
            "title": "Space Song",
            "artist": "Beach House",
            "album": "Depression Cherry",
            "duration_ms": 320000,
            "artwork_url": "https://example.test/cover.jpg",
            "url": "https://music.example.test/track/1",
            "catalog_id": "1",
            "source": "apple",
        }]

    class FakeClient:
        async def suggest(self, user_input, catalog):
            assert user_input == "dreamy night mix"
            assert len(catalog) == 1
            return SimpleNamespace(
                mode="mix",
                title="After Hours",
                description="A soft, atmospheric sequence.",
                tracks=[
                    SimpleNamespace(
                        title="Space Song",
                        artist="Beach House",
                        reason="Dreamy atmosphere.",
                        model_dump=lambda: {
                            "title": "Space Song",
                            "artist": "Beach House",
                            "reason": "Dreamy atmosphere.",
                        },
                    ),
                    SimpleNamespace(
                        title="Myth",
                        artist="Beach House",
                        reason="Keeps the mood.",
                        model_dump=lambda: {
                            "title": "Myth",
                            "artist": "Beach House",
                            "reason": "Keeps the mood.",
                        },
                    ),
                ],
            )

    monkeypatch.setattr(suggest_router, "_catalog_candidates", fake_candidates)
    monkeypatch.setattr(suggest_router, "KiloSuggestionClient", FakeClient)
    response = client.post("/api/v1/suggest", json={"input": "dreamy night mix"})

    assert response.status_code == 200
    body = response.json()
    assert body["mode"] == "mix"
    assert body["title"] == "After Hours"
    assert body["count"] == 2
    assert body["tracks"][0]["catalog_verified"] is True
    assert body["tracks"][0]["catalog"]["catalog_id"] == "1"
    assert body["tracks"][1]["catalog_verified"] is False
    assert body["catalog_candidates"] == 1
    assert body["catalog_matches"] == 1


def test_post_suggest_rejects_blank_input(client):
    response = client.post("/api/v1/suggest", json={"input": "   "})
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "bad_request"


def test_post_suggest_requires_input_string(client):
    response = client.post("/api/v1/suggest", json={"prompt": "make a mix"})
    assert response.status_code == 422


def test_post_suggest_returns_gateway_not_configured(client, monkeypatch):
    from app.routers import suggest as suggest_router
    from app.errors import FeatureUnavailable

    class FakeClient:
        async def suggest(self, user_input, catalog):
            raise FeatureUnavailable("KILO_API_KEY is not configured")

    monkeypatch.setattr(suggest_router, "_catalog_candidates", lambda query: [])
    monkeypatch.setattr(suggest_router, "KiloSuggestionClient", FakeClient)
    response = client.post("/api/v1/suggest", json={"input": "indie rock"})
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "feature_unavailable"
