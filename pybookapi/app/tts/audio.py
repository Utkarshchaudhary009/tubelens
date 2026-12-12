from __future__ import annotations

import io
import re
import shutil
import subprocess
import wave
from dataclasses import dataclass

import numpy as np
from pydantic import BaseModel

from .text_pipeline import WordSpan

SAMPLE_RATE = 24000
AUDIO_CONTENT_TYPES: dict[str, str] = {
    "wav": "audio/wav",
    "opus": "audio/ogg; codecs=opus",
    "mp3": "audio/mpeg",
    "pcm": "audio/L16; rate=24000; channels=1",
}
_PUNCT_PAUSE_RE = re.compile(r"[,;:—–\-]$")
_END_PAUSE_RE = re.compile(r"[.!?…。！？]$")


class WordTiming(BaseModel):
    index: int
    word: str
    start_ms: int
    end_ms: int


@dataclass(slots=True)
class ByteRange:
    start: int
    end: int


def normalize_pcm(audio: np.ndarray, target_rms: float = 0.08) -> np.ndarray:
    """Normalize mono float32 PCM to consistent audiobook loudness with peak safety."""
    arr = np.asarray(audio, dtype=np.float32).reshape(-1)
    if arr.size == 0:
        return arr
    rms = float(np.sqrt(np.mean(np.square(arr))))
    if rms > 1e-6:
        arr = arr * (target_rms / rms)
    peak = float(np.max(np.abs(arr)))
    if peak > 0.95:
        arr = arr * (0.95 / peak)
    return arr.astype(np.float32)


def crossfade_pcm(
    prefix: np.ndarray,
    suffix: np.ndarray,
    *,
    sample_rate: int = SAMPLE_RATE,
    fade_ms: int = 60,
) -> np.ndarray:
    """Join two PCM clips with a linear crossfade at the boundary."""
    a = np.asarray(prefix, dtype=np.float32).reshape(-1)
    b = np.asarray(suffix, dtype=np.float32).reshape(-1)
    if a.size == 0:
        return b
    if b.size == 0:
        return a
    fade = min(int(sample_rate * max(0, fade_ms) / 1000), a.size, b.size)
    if fade <= 1:
        return np.concatenate([a, b])
    t = np.linspace(0.0, 1.0, fade, dtype=np.float32)
    blend = a[-fade:] * (1.0 - t) + b[:fade] * t
    return np.concatenate([a[:-fade], blend, b[fade:]])


def estimate_word_timings(words: list[WordSpan], duration_ms: int) -> list[WordTiming]:
    """Estimate monotonic word timings across duration_ms weighted by word length & pauses."""
    if not words or duration_ms <= 0:
        return []
    weights: list[float] = []
    for word in words:
        alnum = sum(1 for ch in word.text if ch.isalnum())
        base = max(1.5, float(alnum) + 1.0)
        if _END_PAUSE_RE.search(word.text):
            base += 2.5
        elif _PUNCT_PAUSE_RE.search(word.text):
            base += 1.5
        weights.append(base)

    total_w = sum(weights)
    timings: list[WordTiming] = []
    acc = 0.0
    for idx, (word, w) in enumerate(zip(words, weights, strict=True)):
        start_ms = round(acc * duration_ms / total_w)
        acc += w
        end_ms = duration_ms if idx == len(words) - 1 else round(acc * duration_ms / total_w)
        end_ms = max(end_ms, start_ms)
        timings.append(
            WordTiming(
                index=word.index,
                word=word.text,
                start_ms=start_ms,
                end_ms=end_ms,
            )
        )
    return timings


def pcm_to_int16_bytes(audio: np.ndarray) -> bytes:
    arr = np.clip(np.asarray(audio, dtype=np.float32).reshape(-1), -1.0, 1.0)
    return (arr * 32767.0).astype("<i2").tobytes()


def encode_wav(audio: np.ndarray, sample_rate: int = SAMPLE_RATE) -> bytes:
    """Encode mono float32 PCM as RIFF WAV bytes."""
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm_to_int16_bytes(audio))
    return buf.getvalue()


def _ffmpeg_encode(wav_bytes: bytes, codec_args: list[str]) -> bytes:
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg binary is not installed on PATH")
    proc = subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-loglevel",
            "error",
            "-f",
            "wav",
            "-i",
            "pipe:0",
            *codec_args,
            "pipe:1",
        ],
        input=wav_bytes,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"ffmpeg encoding failed: {err or proc.returncode}")
    return proc.stdout


def encode_audio(
    audio: np.ndarray,
    *,
    sample_rate: int = SAMPLE_RATE,
    fmt: str = "wav",
) -> tuple[bytes, str]:
    """Encode float32 PCM into wav, opus, mp3, or pcm bytes + MIME content-type."""
    fmt_norm = fmt.lower()
    if fmt_norm not in AUDIO_CONTENT_TYPES:
        raise ValueError(f"unsupported audio format {fmt!r}")
    if fmt_norm == "pcm":
        return pcm_to_int16_bytes(audio), AUDIO_CONTENT_TYPES["pcm"]
    wav_bytes = encode_wav(audio, sample_rate=sample_rate)
    if fmt_norm == "wav":
        return wav_bytes, AUDIO_CONTENT_TYPES["wav"]
    if fmt_norm == "opus":
        data = _ffmpeg_encode(
            wav_bytes,
            ["-c:a", "libopus", "-b:a", "48k", "-f", "ogg"],
        )
        return data, AUDIO_CONTENT_TYPES["opus"]
    data = _ffmpeg_encode(
        wav_bytes,
        ["-c:a", "libmp3lame", "-b:a", "96k", "-f", "mp3"],
    )
    return data, AUDIO_CONTENT_TYPES["mp3"]


def parse_range_header(header_value: str | None, total_bytes: int) -> ByteRange | None:
    """Parse single-range HTTP Range header (`bytes=start-end` or `bytes=start-`)."""
    if not header_value or total_bytes <= 0:
        return None
    raw = header_value.strip().lower()
    if not raw.startswith("bytes=") or "," in raw:
        return None
    spec = raw[6:].strip()
    if "-" not in spec:
        return None
    start_s, end_s = spec.split("-", 1)
    try:
        if not start_s:
            suffix = int(end_s)
            if suffix <= 0:
                return None
            start = max(0, total_bytes - suffix)
            end = total_bytes - 1
        else:
            start = int(start_s)
            end = int(end_s) if end_s else total_bytes - 1
    except ValueError:
        return None
    if start < 0 or start >= total_bytes or end < start:
        return None
    return ByteRange(start=start, end=min(end, total_bytes - 1))
