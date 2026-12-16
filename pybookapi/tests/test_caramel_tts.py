from __future__ import annotations

import shutil
from pathlib import Path

import numpy as np
import pytest
import soundfile as sf
from fastapi.testclient import TestClient

from app.main import create_app
from app.tts import (
    CANONICAL_VOICE_IDS,
    CARAMEL_VOICE_IDS,
    CaramelBackend,
    RoutedBackend,
    SegmentCache,
    TTSService,
    build_voice_catalog,
    parse_caramel_voice,
    voice_info_from_id,
)
from app.tts.caramel.backend import _apply_tempo, _resample, runaway_limit_s


class FakeKokoroBackend:
    name = "kokoro-onnx"

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, float, str]] = []
        self._ready = True

    @property
    def ready(self) -> bool:
        return self._ready

    def available_voice_ids(self) -> list[str]:
        return list(CANONICAL_VOICE_IDS)

    async def ensure_ready(self) -> None:
        self._ready = True

    async def synthesize_pcm(
        self, text: str, *, voice: str, speed: float, lang: str
    ) -> tuple[np.ndarray, int]:
        self.calls.append((text, voice, speed, lang))
        sr = 24000
        t = np.arange(int(sr * 0.1), dtype=np.float32) / sr
        return 0.2 * np.sin(2.0 * np.pi * 300.0 * t), sr


class FakeCaramelBackend:
    name = "caramel-2"

    def __init__(self, *, fail_ready: bool = False) -> None:
        self.calls: list[tuple[str, str, float, str]] = []
        self.fail_ready = fail_ready
        self.loads = 0
        self._ready = False

    @property
    def ready(self) -> bool:
        return self._ready

    def available_voice_ids(self) -> list[str]:
        return list(CARAMEL_VOICE_IDS)

    def cache_tag(self, voice: str) -> str:
        return "caramel-2|v1|steps=10|best_of=1|seed=697"

    async def ensure_ready(self) -> None:
        if self.fail_ready:
            raise FileNotFoundError("Caramel-2 weights missing")
        self.loads += 1
        self._ready = True

    async def synthesize_pcm(
        self, text: str, *, voice: str, speed: float, lang: str
    ) -> tuple[np.ndarray, int]:
        if lang and not lang.lower().startswith("en"):
            raise ValueError(f"caramel voices only speak English (got lang={lang!r})")
        await self.ensure_ready()
        self.calls.append((text, voice, speed, lang))
        sr = 24000
        t = np.arange(int(sr * 0.1), dtype=np.float32) / sr
        return 0.2 * np.sin(2.0 * np.pi * 440.0 * t), sr


def _app(kokoro: FakeKokoroBackend | None = None, caramel: FakeCaramelBackend | None = None):
    kokoro = kokoro or FakeKokoroBackend()
    caramel = caramel or FakeCaramelBackend()
    tts = TTSService(backend=RoutedBackend([kokoro, caramel]), cache=SegmentCache())
    return create_app(connectors=[], tts_service=tts), kokoro, caramel


def test_caramel_voice_catalog_ids_and_metadata() -> None:
    assert len(CARAMEL_VOICE_IDS) == 12
    assert len(set(CARAMEL_VOICE_IDS)) == 12
    assert "caramel_female" in CARAMEL_VOICE_IDS and "caramel_male_shout" in CARAMEL_VOICE_IDS
    assert parse_caramel_voice("caramel_female") == ("caramel_female", "normal")
    assert parse_caramel_voice("caramel_male_thinking") == ("caramel_male", "thinking")
    assert parse_caramel_voice("caramel_robot") is None
    assert parse_caramel_voice("af_heart") is None

    info = voice_info_from_id("caramel_female_excited")
    assert info.engine == "caramel-2"
    assert info.name == "Caramel Female (Excited)"
    assert info.gender == "female"
    assert info.language == "en-us"
    assert info.preview_url == "/api/v1/tts/voices/caramel_female_excited/preview"
    assert voice_info_from_id("caramel_male").name == "Caramel Male"

    catalog = build_voice_catalog([*CANONICAL_VOICE_IDS, *CARAMEL_VOICE_IDS])
    assert len(catalog) == 66
    assert sum(1 for v in catalog if v.engine == "caramel-2") == 12
    assert [v.id for v in catalog] == sorted(v.id for v in catalog)


async def test_routed_backend_routes_and_degrades_gracefully() -> None:
    kokoro = FakeKokoroBackend()
    caramel = FakeCaramelBackend(fail_ready=True)
    routed = RoutedBackend([kokoro, caramel])
    assert routed.ready is True
    assert len(routed.available_voice_ids()) == 66
    assert routed.backend_for("af_heart") is kokoro
    assert routed.backend_for("caramel_male_happy") is caramel
    assert routed.backend_for("nope") is None
    assert routed.cache_tag("af_heart") is None
    assert routed.cache_tag("caramel_female") is not None

    # Optional engine failure must not block startup or readiness.
    await routed.ensure_ready()
    assert routed.ready is True
    assert caramel.ready is False
    assert routed.engine_status()["caramel-2"] == {"ready": False, "voices": 12}
    assert routed.engine_status()["kokoro-onnx"] == {"ready": True, "voices": 54}

    caramel.fail_ready = False
    await routed.ensure_ready()
    assert caramel.ready is True
    pcm, sr = await routed.synthesize_pcm("hello", voice="caramel_female", speed=1.0, lang="en-us")
    assert sr == 24000 and pcm.size > 0
    assert caramel.calls == [("hello", "caramel_female", 1.0, "en-us")]
    assert kokoro.calls == []

    with pytest.raises(ValueError):
        await routed.synthesize_pcm("hello", voice="missing", speed=1.0, lang="en-us")

    # Primary engine failure is fatal.
    class Boom(FakeKokoroBackend):
        async def ensure_ready(self) -> None:
            raise FileNotFoundError("kokoro missing")

    with pytest.raises(FileNotFoundError):
        await RoutedBackend([Boom()]).ensure_ready()


def test_caramel_voices_speak_cache_preview_and_health() -> None:
    app, kokoro, caramel = _app()
    with TestClient(app) as client:
        voices = client.get("/api/v1/tts/voices").json()
        assert len(voices) == 66
        caramel_entries = [v for v in voices if v["engine"] == "caramel-2"]
        assert len(caramel_entries) == 12
        assert all(v["available"] for v in caramel_entries)

        en_voices = client.get("/api/v1/tts/voices", params={"lang": "en"}).json()
        assert sum(1 for v in en_voices if v["engine"] == "caramel-2") == 12

        health = client.get("/api/v1/tts/health").json()
        assert health["voices"] == 66
        assert health["engines"]["caramel-2"] == {"ready": False, "voices": 12}
        assert health["ready"] is True

        payload = {"text": "The lighthouse keeper listened.", "voice": "caramel_female_happy"}
        first = client.post("/api/v1/tts/speak", json=payload)
        assert first.status_code == 200, first.text
        assert first.headers["content-type"].startswith("audio/")
        assert first.headers["x-voice-id"] == "caramel_female_happy"
        assert first.headers["x-cache-hit"] == "0"
        assert len(caramel.calls) == 1
        assert caramel.calls[0][1] == "caramel_female_happy"
        # First use loads the engine lazily; /health now reports it ready.
        assert client.get("/api/v1/tts/health").json()["engines"]["caramel-2"]["ready"] is True
        assert caramel.loads == 1

        # Cache: second identical request does not hit the engine again.
        second = client.post("/api/v1/tts/speak", json=payload)
        assert second.status_code == 200
        assert second.headers["x-cache-hit"] == "1"
        assert len(caramel.calls) == 1

        # Same text on a Kokoro voice is a separate backend + cache entry.
        third = client.post("/api/v1/tts/speak", json={**payload, "voice": "af_heart"})
        assert third.status_code == 200
        assert len(kokoro.calls) == 1 and len(caramel.calls) == 1

        preview = client.get("/api/v1/tts/voices/caramel_male_excited/preview")
        assert preview.status_code == 200
        assert preview.headers["content-type"].startswith("audio/")
        assert len(caramel.calls) == 2
        assert caramel.calls[-1][1] == "caramel_male_excited"
        assert "Caramel" in caramel.calls[-1][0]


def test_caramel_voice_validation_errors() -> None:
    app, _, caramel = _app()
    with TestClient(app) as client:
        bad_lang = client.post(
            "/api/v1/tts/speak",
            json={"text": "Bonjour", "voice": "caramel_female", "lang": "fr-fr"},
        )
        assert bad_lang.status_code == 400
        assert bad_lang.json()["error"]["code"] == "invalid_tts_request"

        unknown = client.post(
            "/api/v1/tts/speak", json={"text": "Hi", "voice": "caramel_pirate"}
        )
        assert unknown.status_code == 400
        assert caramel.calls == []


async def test_caramel_backend_rejects_bad_requests_without_weights(tmp_path: Path) -> None:
    backend = CaramelBackend(weights_dir=tmp_path)
    with pytest.raises(ValueError):
        await backend.synthesize_pcm("hello", voice="caramel_robot", speed=1.0, lang="en-us")
    with pytest.raises(ValueError):
        await backend.synthesize_pcm("こんにちは", voice="caramel_female", speed=1.0, lang="ja")
    with pytest.raises(FileNotFoundError) as excinfo:
        await backend.synthesize_pcm("hello", voice="caramel_female", speed=1.0, lang="en-us")
    assert "missing" in str(excinfo.value) and "model.safetensors" in str(excinfo.value)
    assert backend.ready is False


class _FakeEngine:
    """Writes a 48 kHz sine WAV like CaramelEngine.generate and records call args."""

    def __init__(self, durations: list[float]) -> None:
        self.durations = list(durations)
        self.calls: list[dict[str, object]] = []

    def generate(self, text, *, voice, style, seed, steps, best_of, output):  # type: ignore[no-untyped-def]
        self.calls.append(
            {"text": text, "voice": voice, "style": style, "seed": seed, "steps": steps,
             "best_of": best_of}
        )
        dur = self.durations.pop(0)
        t = np.arange(int(48000 * dur), dtype=np.float32) / 48000.0
        sf.write(str(output), 0.3 * np.sin(2.0 * np.pi * 220.0 * t), 48000, subtype="FLOAT")
        return output, dur, 1.0


async def test_caramel_backend_render_resamples_and_guards_runaway(tmp_path: Path) -> None:
    backend = CaramelBackend(weights_dir=tmp_path, steps=6, seed=697, best_of=1, threads=2)
    engine = _FakeEngine(durations=[40.0, 1.0])
    backend._engine = engine  # bypass weight loading / torch

    pcm, sr = await backend.synthesize_pcm(
        "The night was cold and the sea was loud.", voice="caramel_male_excited", speed=1.0, lang="en-us"
    )
    assert sr == 24000
    assert abs(pcm.size - 24000) <= 32  # 1.0 s at 48 kHz resampled to 24 kHz
    assert abs(float(np.sqrt(np.mean(pcm**2))) - 0.08) < 0.02  # normalized to target RMS
    assert engine.calls[0] == {
        "text": "The night was cold and the sea was loud.",
        "voice": "caramel-2-male",
        "style": "excited",
        "seed": 697,
        "steps": 6,
        "best_of": 1,
    }
    # Runaway take (40 s for 10 words, limit 12 s) retried once with seed+1 and >=10 steps.
    assert engine.calls[1]["seed"] == 698
    assert engine.calls[1]["steps"] == 10
    assert engine.calls[1]["voice"] == "caramel-2-male"

    assert runaway_limit_s(1) == 6.6
    assert runaway_limit_s(20) == 18.0


async def test_caramel_backend_speed_uses_tempo(tmp_path: Path) -> None:
    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg not available")
    backend = CaramelBackend(weights_dir=tmp_path, steps=10, seed=5)
    engine = _FakeEngine(durations=[2.0])
    backend._engine = engine
    pcm, sr = await backend.synthesize_pcm("Slow down please.", voice="caramel_female", speed=0.5, lang="en-us")
    assert sr == 24000
    assert abs(pcm.size - 24000 * 4.0) < 2400  # ~2 s stretched by atempo=0.5 -> ~4 s
    assert backend.cache_tag("caramel_female") == "caramel-2|v1|steps=10|best_of=1|seed=5"


def test_caramel_backend_audio_helpers() -> None:
    arr = np.zeros(4800, dtype=np.float32)
    assert _resample(arr, 48000, 24000).size == 2400
    if shutil.which("ffmpeg") is None:
        pytest.skip("ffmpeg not available")
    t = np.arange(24000, dtype=np.float32) / 24000.0
    tone = (0.4 * np.sin(2.0 * np.pi * 440.0 * t)).astype(np.float32)
    faster = _apply_tempo(tone, 2.0)
    slower = _apply_tempo(tone, 0.5)
    assert abs(faster.size - 12000) < 1200
    assert abs(slower.size - 48000) < 2400
