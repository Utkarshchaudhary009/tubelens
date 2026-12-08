from types import SimpleNamespace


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
                    SimpleNamespace(model_dump=lambda: {
                        "title": "Space Song",
                        "artist": "Beach House",
                        "reason": "Dreamy atmosphere.",
                    }),
                    SimpleNamespace(model_dump=lambda: {
                        "title": "Myth",
                        "artist": "Beach House",
                        "reason": "Keeps the mood.",
                    }),
                ],
            )

    monkeypatch.setattr(suggest_router, "_catalog_candidates", fake_candidates)
    monkeypatch.setattr(suggest_router, "OllamaSuggestionClient", FakeClient)
    response = client.post("/api/v1/suggest", json="dreamy night mix")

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
    response = client.post("/api/v1/suggest", json="   ")
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "bad_request"


def test_post_suggest_requires_a_string(client):
    response = client.post("/api/v1/suggest", json={"input": "indie rock"})
    assert response.status_code == 422


def test_post_suggest_returns_feature_unavailable(client, monkeypatch):
    from app.routers import suggest as suggest_router
    from app.errors import FeatureUnavailable

    class FakeClient:
        async def suggest(self, user_input, catalog):
            raise FeatureUnavailable("Ollama is not configured")

    async def no_candidates(query):
        return []

    monkeypatch.setattr(suggest_router, "_catalog_candidates", no_candidates)
    monkeypatch.setattr(suggest_router, "OllamaSuggestionClient", FakeClient)
    response = client.post("/api/v1/suggest", json="indie rock")
    assert response.status_code == 503
    assert response.json()["error"]["code"] == "feature_unavailable"


def test_ollama_response_json_is_extracted_and_validated():
    from app.ollama_suggest import _parse_suggestion_text

    result = _parse_suggestion_text('Here is your mix:\n```json\n'
        '{"mode":"mix","title":"Night Drive","description":"Dreamy","tracks":'
        '[{"title":"Space Song","artist":"Beach House","reason":"Atmosphere"}]}'
        '\n```')
    assert result.mode == "mix"
    assert result.tracks[0].title == "Space Song"


def test_ollama_response_rejects_invalid_json():
    import pytest
    from app.ollama_suggest import _parse_suggestion_text

    with pytest.raises(ValueError):
        _parse_suggestion_text("I cannot create a playlist.")
