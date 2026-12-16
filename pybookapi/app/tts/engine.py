from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

import httpx
import numpy as np

from ..config import settings
from .audio import (
    SAMPLE_RATE,
    WordTiming,
    align_word_timings,
    crossfade_pcm,
    encode_audio,
    normalize_pcm,
    slice_pcm_at_ms,
)
from .cache import SegmentCache
from .caramel.backend import CaramelBackend
from .text_pipeline import ScriptStore, WordSpan, normalize_text, tokenize_words
from .voices import (
    CANONICAL_VOICE_IDS,
    VoiceInfo,
    build_voice_catalog,
    voice_info_from_id,
)

logger = logging.getLogger(__name__)

_KANA_RE = re.compile(r"[\u3040-\u30ff]")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]")
_DEVANAGARI_RE = re.compile(r"[\u0900-\u097f]")
_ES_HINTS = re.compile(r"[ñáéíóúü¿¡]|\b(?:el|la|los|las|que|con|por|para|una)\b", re.IGNORECASE)
_FR_HINTS = re.compile(r"[àâçéèêëîïôùûüÿœ]|\b(?:le|la|les|des|est|dans|avec|pour|une)\b", re.IGNORECASE)
_IT_HINTS = re.compile(r"[àèéìíîòóùú]|\b(?:il|lo|la|che|con|per|una|sono|nella)\b", re.IGNORECASE)
_PT_HINTS = re.compile(r"[ãõçáéíóúâêô]|\b(?:não|com|para|uma|que|dos|das|pela)\b", re.IGNORECASE)

_LANG_ALIASES: dict[str, str] = {
    "en": "en-us",
    "eng": "en-us",
    "english": "en-us",
    "en_us": "en-us",
    "en-us": "en-us",
    "en_gb": "en-gb",
    "en-gb": "en-gb",
    "es": "es",
    "spa": "es",
    "spanish": "es",
    "fr": "fr-fr",
    "fra": "fr-fr",
    "fre": "fr-fr",
    "fr-fr": "fr-fr",
    "french": "fr-fr",
    "hi": "hi",
    "hin": "hi",
    "hindi": "hi",
    "it": "it",
    "ita": "it",
    "italian": "it",
    "ja": "ja",
    "jpn": "ja",
    "japanese": "ja",
    "pt": "pt-br",
    "por": "pt-br",
    "pt-br": "pt-br",
    "portuguese": "pt-br",
    "zh": "cmn",
    "zho": "cmn",
    "cmn": "cmn",
    "chinese": "cmn",
    "mandarin": "cmn",
}


@dataclass(slots=True)
class SynthesizedAudio:
    audio_bytes: bytes
    content_type: str
    duration_ms: int
    sample_rate: int
    voice: str
    lang: str
    fmt: str
    timings: list[WordTiming]
    pcm: np.ndarray
    cache_hit: bool = False


class TTSBackend(Protocol):
    @property
    def ready(self) -> bool: ...

    def available_voice_ids(self) -> list[str]: ...

    async def ensure_ready(self) -> None: ...

    async def synthesize_pcm(
        self,
        text: str,
        *,
        voice: str,
        speed: float,
        lang: str,
    ) -> tuple[np.ndarray, int]: ...


class KokoroOnnxBackend:
    """Thread-safe Kokoro ONNX v1.0 synthesis backend for CPU runners."""

    name = "kokoro-onnx"

    def __init__(
        self,
        *,
        model_path: str | Path | None = None,
        voices_path: str | Path | None = None,
        threads: int | None = None,
        max_concurrency: int | None = None,
        auto_download: bool | None = None,
    ) -> None:
        self.model_path = Path(model_path or settings.tts_model_path)
        self.voices_path = Path(voices_path or settings.tts_voices_path)
        self.threads = max(1, threads or settings.tts_threads)
        self.auto_download = (
            settings.tts_auto_download if auto_download is None else auto_download
        )
        self._semaphore = asyncio.Semaphore(max(1, max_concurrency or settings.tts_max_concurrency))
        self._init_lock = asyncio.Lock()
        self._kokoro: Any = None
        self._voice_ids: list[str] = []

    @property
    def ready(self) -> bool:
        return self._kokoro is not None

    def available_voice_ids(self) -> list[str]:
        if self._voice_ids:
            return list(self._voice_ids)
        return list(CANONICAL_VOICE_IDS)

    async def _download_file(self, url: str, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".part")
        timeout = httpx.Timeout(120.0, connect=15.0)
        async with (
            httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client,
            client.stream("GET", url) as resp,
        ):
            resp.raise_for_status()
            with tmp.open("wb") as fh:
                async for chunk in resp.aiter_bytes(chunk_size=1024 * 256):
                    fh.write(chunk)
        os.replace(tmp, dest)

    async def ensure_ready(self) -> None:
        if self._kokoro is not None:
            return
        async with self._init_lock:
            if self._kokoro is not None:
                return
            if not self.model_path.is_file():
                if not self.auto_download:
                    raise FileNotFoundError(f"Kokoro ONNX model not found: {self.model_path}")
                await self._download_file(settings.tts_model_url, self.model_path)
            if not self.voices_path.is_file():
                if not self.auto_download:
                    raise FileNotFoundError(f"Kokoro voices file not found: {self.voices_path}")
                await self._download_file(settings.tts_voices_url, self.voices_path)

            os.environ.setdefault("OMP_NUM_THREADS", str(self.threads))
            from kokoro_onnx import Kokoro

            kokoro = await asyncio.to_thread(
                Kokoro, str(self.model_path), str(self.voices_path)
            )
            self._voice_ids = sorted(kokoro.get_voices())
            self._kokoro = kokoro

    async def synthesize_pcm(
        self,
        text: str,
        *,
        voice: str,
        speed: float,
        lang: str,
    ) -> tuple[np.ndarray, int]:
        await self.ensure_ready()
        if voice not in self._voice_ids:
            raise ValueError(f"unknown voice {voice!r}")
        async with self._semaphore:
            audio, sr = await asyncio.to_thread(
                self._kokoro.create,
                text,
                voice=voice,
                speed=speed,
                lang=lang,
                trim=True,
            )
        return normalize_pcm(audio), int(sr)


class RoutedBackend:
    """Expose several TTS backends as one catalog, routing each voice to its owner."""

    def __init__(self, backends: Sequence[TTSBackend]) -> None:
        if not backends:
            raise ValueError("at least one TTS backend is required")
        self.backends: list[TTSBackend] = list(backends)

    @property
    def ready(self) -> bool:
        # The primary (CPU-fast Kokoro) engine gates readiness; optional engines
        # such as Caramel-2 load lazily and must not block /health.
        return self.backends[0].ready

    def available_voice_ids(self) -> list[str]:
        ids: list[str] = []
        for backend in self.backends:
            for vid in backend.available_voice_ids():
                if vid not in ids:
                    ids.append(vid)
        return ids

    def backend_for(self, voice: str) -> TTSBackend | None:
        for backend in self.backends:
            if voice in backend.available_voice_ids():
                return backend
        return None

    def engine_status(self) -> dict[str, dict[str, Any]]:
        status: dict[str, dict[str, Any]] = {}
        for backend in self.backends:
            name = str(getattr(backend, "name", type(backend).__name__))
            status[name] = {
                "ready": bool(backend.ready),
                "voices": len(backend.available_voice_ids()),
            }
        return status

    def cache_tag(self, voice: str) -> str | None:
        owner = self.backend_for(voice)
        tag = getattr(owner, "cache_tag", None)
        return tag(voice) if callable(tag) else None

    async def ensure_ready(self) -> None:
        for idx, backend in enumerate(self.backends):
            try:
                await backend.ensure_ready()
            except Exception as exc:  # optional engines degrade gracefully
                if idx == 0:
                    raise
                logger.warning(
                    "optional TTS backend %s unavailable: %s",
                    getattr(backend, "name", type(backend).__name__),
                    exc,
                )

    async def synthesize_pcm(
        self,
        text: str,
        *,
        voice: str,
        speed: float,
        lang: str,
    ) -> tuple[np.ndarray, int]:
        owner = self.backend_for(voice)
        if owner is None:
            raise ValueError(f"unknown voice {voice!r}")
        return await owner.synthesize_pcm(text, voice=voice, speed=speed, lang=lang)


def build_default_backend() -> RoutedBackend:
    """Kokoro ONNX plus (when enabled) the Caramel-2 expressive engine."""
    backends: list[TTSBackend] = [KokoroOnnxBackend()]
    if settings.tts_caramel_enabled:
        backends.append(CaramelBackend())
    return RoutedBackend(backends)


_SUPPORTED_KOKORO_LANGS = frozenset(
    {"en-us", "en-gb", "es", "fr-fr", "hi", "it", "ja", "pt-br", "cmn"}
)


def normalize_supported_lang(requested_lang: str | None) -> str:
    """Normalize a requested/metadata language to a supported Kokoro code or 'auto'."""
    req = (requested_lang or "auto").strip().lower()
    if not req or req == "auto":
        return "auto"
    mapped = _LANG_ALIASES.get(req, req)
    return mapped if mapped in _SUPPORTED_KOKORO_LANGS else "auto"


def resolve_lang(voice_id: str, text: str, requested_lang: str = "auto") -> str:
    """Resolve an espeak-ng language code for Kokoro from request, script, and voice."""
    norm = normalize_supported_lang(requested_lang)
    if norm != "auto":
        return norm

    if _KANA_RE.search(text):
        return "ja"
    if _CJK_RE.search(text):
        return "ja" if voice_id[:2].lower() in {"jf", "jm"} else "cmn"
    if _DEVANAGARI_RE.search(text):
        return "hi"

    prefix = voice_id[:2].lower()
    if prefix in {"bf", "bm"}:
        return "en-gb"
    if prefix in {"ef", "em"} and _ES_HINTS.search(text):
        return "es"
    if prefix in {"ff", "fm"} and _FR_HINTS.search(text):
        return "fr-fr"
    if prefix in {"if", "im"} and _IT_HINTS.search(text):
        return "it"
    if prefix in {"pf", "pm"} and _PT_HINTS.search(text):
        return "pt-br"
    return "en-us"


class TTSService:
    """High-level TTS service (Kokoro + Caramel-2) with catalog, cache, and voice switching."""

    def __init__(
        self,
        backend: TTSBackend | None = None,
        *,
        cache: SegmentCache[SynthesizedAudio] | None = None,
        scripts: ScriptStore | None = None,
        default_voice: str | None = None,
    ) -> None:
        self.backend: TTSBackend = backend or build_default_backend()
        self.cache: SegmentCache[SynthesizedAudio] = cache or SegmentCache(
            max_entries=settings.tts_cache_max_entries,
            max_bytes=settings.tts_cache_max_bytes,
        )
        self.scripts = scripts or ScriptStore()
        self.default_voice = default_voice or settings.tts_default_voice

    @property
    def ready(self) -> bool:
        return self.backend.ready

    def engines(self) -> dict[str, dict[str, Any]]:
        status_fn = getattr(self.backend, "engine_status", None)
        if callable(status_fn):
            return status_fn()
        name = str(getattr(self.backend, "name", "kokoro-onnx"))
        return {
            name: {
                "ready": bool(self.backend.ready),
                "voices": len(self.backend.available_voice_ids()),
            }
        }

    def voices(
        self,
        *,
        lang: str | None = None,
        gender: str | None = None,
        q: str | None = None,
    ) -> list[VoiceInfo]:
        catalog = build_voice_catalog(self.backend.available_voice_ids())
        if lang:
            lang_q = _LANG_ALIASES.get(lang.strip().lower(), lang.strip().lower())
            catalog = [
                v
                for v in catalog
                if v.language.lower().startswith(lang_q)
                or lang_q in v.language_name.lower()
            ]
        if gender:
            g_q = gender.strip().lower()
            catalog = [v for v in catalog if v.gender.lower() == g_q]
        if q:
            needle = q.strip().lower()
            catalog = [
                v
                for v in catalog
                if needle in v.id.lower()
                or needle in v.name.lower()
                or needle in v.language_name.lower()
                or needle in v.accent.lower()
            ]
        return catalog

    def get_voice(self, voice_id: str) -> VoiceInfo | None:
        ids = self.backend.available_voice_ids()
        if voice_id not in ids:
            return None
        return voice_info_from_id(voice_id, available=True)

    def _validate_voice(self, voice_id: str) -> str:
        vid = (voice_id or self.default_voice).strip()
        if vid not in self.backend.available_voice_ids():
            raise ValueError(f"unknown voice {vid!r}")
        return vid

    @staticmethod
    def _cache_key(
        *,
        text: str,
        voice: str,
        speed: float,
        lang: str,
        fmt: str,
        engine_tag: str = "kokoro-v1.0",
    ) -> str:
        payload = f"{engine_tag}|{voice}|{speed:.3f}|{lang}|{fmt}|{normalize_text(text)}"
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    async def synthesize(
        self,
        text: str,
        *,
        voice: str | None = None,
        speed: float = 1.0,
        lang: str = "auto",
        fmt: str = "wav",
        words: list[WordSpan] | None = None,
    ) -> SynthesizedAudio:
        clean = normalize_text(text)
        if not clean:
            raise ValueError("text must not be empty")
        if not (0.5 <= speed <= 2.0):
            raise ValueError("speed must be between 0.5 and 2.0")
        vid = self._validate_voice(voice or self.default_voice)
        eff_lang = resolve_lang(vid, clean, lang)
        fmt_norm = fmt.lower()
        engine_tag = "kokoro-v1.0"
        tag_fn = getattr(self.backend, "cache_tag", None)
        if callable(tag_fn):
            engine_tag = tag_fn(vid) or engine_tag
        key = self._cache_key(
            text=clean,
            voice=vid,
            speed=speed,
            lang=eff_lang,
            fmt=fmt_norm,
            engine_tag=engine_tag,
        )
        word_spans = words if words is not None else tokenize_words(clean)

        async def _load() -> tuple[SynthesizedAudio, int]:
            pcm, sr = await self.backend.synthesize_pcm(
                clean, voice=vid, speed=speed, lang=eff_lang
            )
            audio_bytes, ctype = await asyncio.to_thread(
                encode_audio, pcm, sample_rate=sr, fmt=fmt_norm
            )
            dur_ms = round(len(pcm) * 1000 / sr) if sr > 0 else 0
            timings = align_word_timings(word_spans, pcm, sr)
            item = SynthesizedAudio(
                audio_bytes=audio_bytes,
                content_type=ctype,
                duration_ms=dur_ms,
                sample_rate=sr,
                voice=vid,
                lang=eff_lang,
                fmt=fmt_norm,
                timings=timings,
                pcm=pcm,
            )
            return item, len(audio_bytes) + pcm.nbytes

        item, hit = await self.cache.get_or_create(key, _load)
        if hit == item.cache_hit:
            return item
        return SynthesizedAudio(
            audio_bytes=item.audio_bytes,
            content_type=item.content_type,
            duration_ms=item.duration_ms,
            sample_rate=item.sample_rate,
            voice=item.voice,
            lang=item.lang,
            fmt=item.fmt,
            timings=item.timings,
            pcm=item.pcm,
            cache_hit=hit,
        )

    async def synthesize_from_word(
        self,
        words: list[WordSpan],
        *,
        from_word: int = 0,
        voice: str | None = None,
        speed: float = 1.0,
        lang: str = "auto",
        fmt: str = "wav",
    ) -> SynthesizedAudio:
        if not words:
            raise ValueError("sentence has no words")
        if from_word < 0 or from_word >= len(words):
            raise ValueError(f"from_word {from_word} out of range 0..{len(words) - 1}")

        full_text = " ".join(w.text for w in words)
        if from_word == 0:
            return await self.synthesize(
                full_text,
                voice=voice,
                speed=speed,
                lang=lang,
                fmt=fmt,
                words=words,
            )

        # Synthesize full sentence first so Kokoro keeps natural mid-sentence prosody and ending cadence
        full = await self.synthesize(
            full_text,
            voice=voice,
            speed=speed,
            lang=lang,
            fmt="pcm",
            words=words,
        )
        sr = full.sample_rate or SAMPLE_RATE
        cut_ms = full.timings[from_word].start_ms if from_word < len(full.timings) else 0
        sliced_pcm = slice_pcm_at_ms(full.pcm, start_ms=cut_ms, sample_rate=sr, fade_ms=10)
        if sliced_pcm.size == 0:
            sliced_words = words[from_word:]
            return await self.synthesize(
                " ".join(w.text for w in sliced_words),
                voice=voice,
                speed=speed,
                lang=lang,
                fmt=fmt,
                words=sliced_words,
            )

        fmt_norm = fmt.lower()
        audio_bytes, ctype = await asyncio.to_thread(
            encode_audio, sliced_pcm, sample_rate=sr, fmt=fmt_norm
        )
        dur_ms = round(len(sliced_pcm) * 1000 / sr) if sr > 0 else 0
        shifted_timings = [
            WordTiming(
                index=t.index,
                word=t.word,
                start_ms=max(0, t.start_ms - cut_ms),
                end_ms=max(max(0, t.start_ms - cut_ms), min(dur_ms, t.end_ms - cut_ms)),
            )
            for t in full.timings[from_word:]
        ]
        if shifted_timings:
            shifted_timings[0].start_ms = 0
            shifted_timings[-1].end_ms = max(shifted_timings[-1].start_ms, dur_ms)

        return SynthesizedAudio(
            audio_bytes=audio_bytes,
            content_type=ctype,
            duration_ms=dur_ms,
            sample_rate=sr,
            voice=full.voice,
            lang=full.lang,
            fmt=fmt_norm,
            timings=shifted_timings,
            pcm=sliced_pcm,
            cache_hit=full.cache_hit,
        )

    async def splice_mid_sentence(
        self,
        words: list[WordSpan],
        *,
        split_word: int,
        old_voice: str,
        new_voice: str,
        speed: float = 1.0,
        lang: str = "auto",
        fmt: str = "wav",
        crossfade_ms: int = 60,
    ) -> tuple[SynthesizedAudio, int]:
        """Render full-sentence prosody in both voices and splice cleanly at split_word."""
        if not words:
            raise ValueError("sentence has no words")
        if split_word <= 0:
            seg = await self.synthesize_from_word(
                words, from_word=0, voice=new_voice, speed=speed, lang=lang, fmt=fmt
            )
            return seg, 0
        if split_word >= len(words):
            seg = await self.synthesize_from_word(
                words, from_word=0, voice=old_voice, speed=speed, lang=lang, fmt=fmt
            )
            return seg, seg.duration_ms

        full_text = " ".join(w.text for w in words)
        old_full, new_full = await asyncio.gather(
            self.synthesize(
                full_text,
                voice=old_voice,
                speed=speed,
                lang=lang,
                fmt="pcm",
                words=words,
            ),
            self.synthesize(
                full_text,
                voice=new_voice,
                speed=speed,
                lang=lang,
                fmt="pcm",
                words=words,
            ),
        )
        sr = old_full.sample_rate or SAMPLE_RATE
        prefix_end_ms = old_full.timings[split_word - 1].end_ms
        suffix_start_ms = new_full.timings[split_word].start_ms
        prefix_pcm = slice_pcm_at_ms(
            old_full.pcm, start_ms=0, end_ms=prefix_end_ms, sample_rate=sr, fade_ms=8
        )
        suffix_pcm = slice_pcm_at_ms(
            new_full.pcm, start_ms=suffix_start_ms, sample_rate=sr, fade_ms=8
        )
        combined_pcm = crossfade_pcm(
            prefix_pcm,
            suffix_pcm,
            sample_rate=sr,
            fade_ms=crossfade_ms,
        )
        audio_bytes, ctype = await asyncio.to_thread(
            encode_audio, combined_pcm, sample_rate=sr, fmt=fmt.lower()
        )
        prefix_dur_ms = round(len(prefix_pcm) * 1000 / sr) if sr > 0 else 0
        switched_at_ms = max(0, prefix_dur_ms - min(crossfade_ms, prefix_dur_ms))
        prefix_timings = old_full.timings[:split_word]
        shifted_suffix = [
            WordTiming(
                index=t.index,
                word=t.word,
                start_ms=switched_at_ms + max(0, t.start_ms - suffix_start_ms),
                end_ms=switched_at_ms + max(0, t.end_ms - suffix_start_ms),
            )
            for t in new_full.timings[split_word:]
        ]
        total_ms = round(len(combined_pcm) * 1000 / sr) if sr > 0 else 0
        merged = SynthesizedAudio(
            audio_bytes=audio_bytes,
            content_type=ctype,
            duration_ms=total_ms,
            sample_rate=sr,
            voice=f"{old_voice}->{new_voice}",
            lang=new_full.lang,
            fmt=fmt.lower(),
            timings=[*prefix_timings, *shifted_suffix],
            pcm=combined_pcm,
            cache_hit=old_full.cache_hit and new_full.cache_hit,
        )
        return merged, switched_at_ms

    async def preview_voice(
        self,
        voice_id: str,
        *,
        text: str | None = None,
        lang: str = "auto",
        speed: float = 1.0,
        fmt: str = "wav",
    ) -> SynthesizedAudio:
        vid = self._validate_voice(voice_id)
        info = voice_info_from_id(vid)
        sample = text.strip() if text and text.strip() else info.sample_text
        eff_lang = info.language if (not text or not text.strip()) and lang == "auto" else lang
        return await self.synthesize(
            sample, voice=vid, speed=speed, lang=eff_lang, fmt=fmt
        )
