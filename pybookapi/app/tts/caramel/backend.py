from __future__ import annotations

import asyncio
import io
import logging
import shutil
import subprocess
import tempfile
import wave
from math import gcd
from pathlib import Path
from typing import Any

import numpy as np

from ...config import settings
from ..audio import SAMPLE_RATE, normalize_pcm
from ..voices import CARAMEL_VOICE_IDS, parse_caramel_voice

logger = logging.getLogger(__name__)

# Public voice id base -> model-side voice name expected by caramel_torch.generate.
_MODEL_VOICES = {
    "caramel_female": "caramel-2-female",
    "caramel_male": "caramel-2-male",
}

_REQUIRED_WEIGHTS = (
    "config.json",
    "tokenizer.json",
    "model.safetensors",
    "vocoder.safetensors",
    "voices.safetensors",
)


def _resample(audio: np.ndarray, src_sr: int, dst_sr: int) -> np.ndarray:
    from scipy.signal import resample_poly

    if src_sr == dst_sr:
        return audio
    common = gcd(int(src_sr), int(dst_sr))
    out = resample_poly(audio, int(dst_sr) // common, int(src_sr) // common)
    return np.asarray(out, dtype=np.float32).reshape(-1)


def _apply_tempo(audio: np.ndarray, speed: float) -> np.ndarray:
    """Change pace without changing pitch using ffmpeg's atempo filter."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg is required to apply speed != 1.0 to caramel voices")
    tempo = float(min(2.0, max(0.5, speed)))
    pcm = (np.clip(audio, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
    src = io.BytesIO()
    with wave.open(src, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(SAMPLE_RATE)
        wf.writeframes(pcm)
    proc = subprocess.run(
        [
            ffmpeg,
            "-hide_banner",
            "-loglevel",
            "error",
            "-f",
            "wav",
            "-i",
            "pipe:0",
            "-af",
            f"atempo={tempo:.3f}",
            "-ac",
            "1",
            "-ar",
            str(SAMPLE_RATE),
            "-f",
            "wav",
            "pipe:1",
        ],
        input=src.getvalue(),
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"ffmpeg atempo failed: {err or proc.returncode}")
    with wave.open(io.BytesIO(proc.stdout), "rb") as rf:
        frames = rf.readframes(rf.getnframes())
    return np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32767.0


def runaway_limit_s(word_count: int) -> float:
    """Duration above which a Caramel take is treated as a hallucinated runaway."""
    return 6.0 + 0.6 * max(1, word_count)


class CaramelBackend:
    """Caramel-2 expressive TTS backend (1.1B model, PyTorch CPU port).

    Voice ids are ``caramel_{female,male}`` for the neutral tone and
    ``caramel_{female,male}_{tone}`` for the model's style conditions. Heavy
    dependencies (torch, tokenizers, soundfile, scipy) are imported lazily in
    ``ensure_ready`` so the catalog can be served without them installed.
    """

    name = "caramel-2"

    def __init__(
        self,
        *,
        weights_dir: str | Path | None = None,
        threads: int | None = None,
        max_concurrency: int | None = None,
        steps: int | None = None,
        best_of: int | None = None,
        seed: int | None = None,
    ) -> None:
        self.weights_dir = Path(weights_dir or settings.tts_caramel_dir)
        self.threads = max(1, threads or settings.tts_caramel_threads)
        self.steps = max(2, steps or settings.tts_caramel_steps)
        self.best_of = max(1, best_of or settings.tts_caramel_best_of)
        self.seed = int(seed if seed is not None else settings.tts_caramel_seed)
        self._semaphore = asyncio.Semaphore(
            max(1, max_concurrency or settings.tts_caramel_max_concurrency)
        )
        self._init_lock = asyncio.Lock()
        self._engine: Any = None
        self._module: Any = None

    @property
    def ready(self) -> bool:
        return self._engine is not None

    def available_voice_ids(self) -> list[str]:
        return list(CARAMEL_VOICE_IDS)

    def cache_tag(self, voice: str) -> str:
        return f"caramel-2|v1|steps={self.steps}|best_of={self.best_of}|seed={self.seed}"

    async def ensure_ready(self) -> None:
        if self._engine is not None:
            return
        async with self._init_lock:
            if self._engine is not None:
                return
            missing = [n for n in _REQUIRED_WEIGHTS if not (self.weights_dir / n).is_file()]
            if missing:
                raise FileNotFoundError(
                    f"Caramel-2 weights missing in {self.weights_dir}: {', '.join(missing)}"
                )
            try:
                from . import caramel_torch
            except ImportError as exc:
                raise FileNotFoundError(
                    "Caramel-2 backend dependencies are not installed "
                    f"({exc}); install pybookapi/requirements-caramel.txt"
                ) from exc
            engine = await asyncio.to_thread(
                caramel_torch.CaramelEngine, self.weights_dir, threads=self.threads
            )
            self._module = caramel_torch
            self._engine = engine

    def _render(self, text: str, base_voice: str, tone: str, speed: float) -> np.ndarray:
        import soundfile as sf

        assert self._engine is not None
        model_voice = _MODEL_VOICES[base_voice]
        words = max(1, len(text.split()))
        limit_s = runaway_limit_s(words)
        steps = self.steps
        seed = self.seed
        with tempfile.TemporaryDirectory(prefix="caramel-tts-") as tmp:
            path: Path | None = None
            for attempt in range(2):
                out_path = Path(tmp) / f"take_{attempt}.wav"
                path, duration, _elapsed = self._engine.generate(
                    text,
                    voice=model_voice,
                    style=tone,
                    seed=seed,
                    steps=steps,
                    best_of=self.best_of,
                    output=out_path,
                )
                if duration <= limit_s or attempt == 1:
                    break
                logger.warning(
                    "caramel take looks runaway (%.1fs for %d words, voice=%s tone=%s); "
                    "retrying with seed %d",
                    duration,
                    words,
                    base_voice,
                    tone,
                    seed + 1,
                )
                seed += 1
                steps = min(16, max(steps, 10))
            assert path is not None
            audio, sr = sf.read(str(path), dtype="float32", always_2d=False)
        arr = np.asarray(audio, dtype=np.float32).reshape(-1)
        arr = _resample(arr, int(sr), SAMPLE_RATE)
        if abs(speed - 1.0) > 0.01:
            arr = _apply_tempo(arr, speed)
        return normalize_pcm(arr)

    async def synthesize_pcm(
        self,
        text: str,
        *,
        voice: str,
        speed: float,
        lang: str,
    ) -> tuple[np.ndarray, int]:
        parsed = parse_caramel_voice(voice)
        if parsed is None:
            raise ValueError(f"unknown voice {voice!r}")
        if not text.strip():
            raise ValueError("text must not be empty")
        if lang and not lang.lower().startswith("en"):
            raise ValueError(
                f"caramel voices only speak English (got lang={lang!r}); "
                "pick a Kokoro voice for other languages"
            )
        await self.ensure_ready()
        base_voice, tone = parsed
        async with self._semaphore:
            pcm = await asyncio.to_thread(self._render, text, base_voice, tone, speed)
        return pcm, SAMPLE_RATE
