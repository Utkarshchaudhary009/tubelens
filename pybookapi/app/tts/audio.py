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
_VOWEL_GROUP_RE = re.compile(r"[aeiouyáéíóúàèìòùâêîôûäëïöü]+", re.IGNORECASE)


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
    """Join two PCM clips with a cosine crossfade at the boundary."""
    a = np.asarray(prefix, dtype=np.float32).reshape(-1)
    b = np.asarray(suffix, dtype=np.float32).reshape(-1)
    if a.size == 0:
        return b
    if b.size == 0:
        return a
    fade = min(int(sample_rate * max(0, fade_ms) / 1000), a.size, b.size)
    if fade <= 1:
        return np.concatenate([a, b])
    theta = np.linspace(0.0, np.pi * 0.5, fade, dtype=np.float32)
    fade_out = np.cos(theta)
    fade_in = np.sin(theta)
    blend = a[-fade:] * fade_out + b[:fade] * fade_in
    return np.concatenate([a[:-fade], blend, b[fade:]])


def _word_acoustic_weight(text: str) -> float:
    alnum = sum(1 for ch in text if ch.isalnum())
    syllables = len(_VOWEL_GROUP_RE.findall(text))
    base = max(1.6, syllables * 1.45 + alnum * 0.45 + 0.8)
    if _END_PAUSE_RE.search(text):
        base += 2.6
    elif _PUNCT_PAUSE_RE.search(text):
        base += 1.6
    return base


def estimate_word_timings(words: list[WordSpan], duration_ms: int) -> list[WordTiming]:
    """Estimate monotonic word timings across duration_ms weighted by syllables & pauses."""
    if not words or duration_ms <= 0:
        return []
    weights = [_word_acoustic_weight(word.text) for word in words]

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


def align_word_timings(
    words: list[WordSpan],
    pcm: np.ndarray,
    sample_rate: int = SAMPLE_RATE,
    *,
    search_window_ms: int = 160,
) -> list[WordTiming]:
    """Align word boundaries to local acoustic energy valleys in the synthesized PCM."""
    arr = np.asarray(pcm, dtype=np.float32).reshape(-1)
    duration_ms = round(arr.size * 1000 / sample_rate) if sample_rate > 0 else 0
    prior = estimate_word_timings(words, duration_ms)
    if len(prior) <= 1 or arr.size == 0 or sample_rate <= 0:
        return prior

    hop = max(1, int(sample_rate * 0.01))  # 10 ms frames
    n_frames = arr.size // hop
    if n_frames < 4:
        return prior
    trimmed = arr[: n_frames * hop].reshape(n_frames, hop)
    rms = np.sqrt(np.mean(np.square(trimmed), axis=1))
    # Smooth slightly with 3-frame moving average to avoid single-sample dips
    if n_frames >= 3:
        kernel = np.array([0.25, 0.5, 0.25], dtype=np.float32)
        rms = np.convolve(rms, kernel, mode="same")

    boundaries_ms: list[int] = [0]
    min_word_ms = 65
    for idx in range(1, len(prior)):
        expected_ms = prior[idx].start_ms
        prev_ms = boundaries_ms[-1] + min_word_ms
        remaining_words = len(prior) - idx
        max_ms = max(prev_ms, duration_ms - remaining_words * min_word_ms)
        lo_ms = max(prev_ms, expected_ms - search_window_ms)
        hi_ms = min(max_ms, expected_ms + search_window_ms)
        if hi_ms <= lo_ms:
            boundaries_ms.append(min(max_ms, max(prev_ms, expected_ms)))
            continue
        f_lo = max(0, min(n_frames - 1, lo_ms // 10))
        f_hi = max(f_lo + 1, min(n_frames, (hi_ms // 10) + 1))
        segment = rms[f_lo:f_hi]
        best_frame = f_lo + int(np.argmin(segment))
        snapped_ms = max(prev_ms, min(max_ms, best_frame * 10))
        boundaries_ms.append(snapped_ms)
    boundaries_ms.append(duration_ms)

    return [
        WordTiming(
            index=word.index,
            word=word.text,
            start_ms=boundaries_ms[idx],
            end_ms=max(boundaries_ms[idx], boundaries_ms[idx + 1]),
        )
        for idx, word in enumerate(words)
    ]


def _nearest_zero_crossing(arr: np.ndarray, target_sample: int, radius: int) -> int:
    if arr.size <= 1:
        return max(0, min(target_sample, arr.size))
    lo = max(1, target_sample - radius)
    hi = min(arr.size - 1, target_sample + radius)
    if hi <= lo:
        return max(0, min(target_sample, arr.size))
    window = arr[lo : hi + 1]
    crossings = np.where((window[:-1] <= 0.0) & (window[1:] >= 0.0) | (window[:-1] >= 0.0) & (window[1:] <= 0.0))[0]
    if crossings.size == 0:
        # Fall back to minimum absolute amplitude sample
        return lo + int(np.argmin(np.abs(window)))
    candidates = lo + crossings
    return int(candidates[int(np.argmin(np.abs(candidates - target_sample)))])


def slice_pcm_at_ms(
    pcm: np.ndarray,
    *,
    start_ms: int = 0,
    end_ms: int | None = None,
    sample_rate: int = SAMPLE_RATE,
    fade_ms: int = 10,
) -> np.ndarray:
    """Slice PCM on a zero-crossing near start_ms..end_ms with click-free edge fades."""
    arr = np.asarray(pcm, dtype=np.float32).reshape(-1)
    if arr.size == 0 or sample_rate <= 0:
        return arr
    radius = int(sample_rate * 0.008)
    raw_start = max(0, min(arr.size, int(start_ms * sample_rate / 1000)))
    raw_end = arr.size if end_ms is None else max(raw_start, min(arr.size, int(end_ms * sample_rate / 1000)))
    s_idx = 0 if start_ms <= 0 else _nearest_zero_crossing(arr, raw_start, radius)
    e_idx = arr.size if end_ms is None else _nearest_zero_crossing(arr, raw_end, radius)
    if e_idx <= s_idx:
        return np.zeros(0, dtype=np.float32)
    sliced = arr[s_idx:e_idx].copy()
    fade = min(int(sample_rate * max(0, fade_ms) / 1000), sliced.size // 4)
    if fade > 1:
        ramp = np.linspace(0.0, 1.0, fade, dtype=np.float32)
        if s_idx > 0:
            sliced[:fade] *= ramp
        if e_idx < arr.size:
            sliced[-fade:] *= ramp[::-1]
    return sliced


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
