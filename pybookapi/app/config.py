from __future__ import annotations

import os
from dataclasses import dataclass, field


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def _env_set(name: str, default: str = "") -> frozenset[str]:
    raw = os.environ.get(name, default)
    return frozenset(part.strip() for part in raw.split(",") if part.strip())


@dataclass(slots=True)
class Settings:
    user_agent: str = os.environ.get(
        "BOOKAPI_USER_AGENT",
        "pybookapi/1.0 (personal research; +https://example.invalid)",
    )
    request_timeout: float = _env_float("BOOKAPI_TIMEOUT", 8.0)
    connect_timeout: float = _env_float("BOOKAPI_CONNECT_TIMEOUT", 5.0)
    source_timeout: float = _env_float("BOOKAPI_SOURCE_TIMEOUT", 9.0)
    max_connections: int = _env_int("BOOKAPI_MAX_CONNECTIONS", 200)
    max_keepalive: int = _env_int("BOOKAPI_MAX_KEEPALIVE", 50)
    search_ttl: float = _env_float("BOOKAPI_SEARCH_TTL", 300.0)
    detail_ttl: float = _env_float("BOOKAPI_DETAIL_TTL", 3600.0)
    failure_ttl: float = _env_float("BOOKAPI_FAILURE_TTL", 60.0)
    cache_max_entries: int = _env_int("BOOKAPI_CACHE_MAX_ENTRIES", 4096)
    default_limit: int = _env_int("BOOKAPI_DEFAULT_LIMIT", 20)
    max_limit: int = _env_int("BOOKAPI_MAX_LIMIT", 50)
    max_fetch: int = _env_int("BOOKAPI_MAX_FETCH", 100)
    contact_email: str | None = os.environ.get("BOOKAPI_CONTACT_EMAIL") or None
    libgen_mirror: str = os.environ.get("BOOKAPI_LIBGEN_MIRROR", "libgen.li")
    google_books_key: str | None = os.environ.get("BOOKAPI_GOOGLE_BOOKS_KEY") or None
    enable_libgen: bool = os.environ.get("BOOKAPI_ENABLE_LIBGEN", "0") == "1"
    disabled_sources: frozenset[str] = field(
        default_factory=lambda: _env_set("BOOKAPI_DISABLE_SOURCES")
    )
    tts_enabled: bool = os.environ.get("BOOKAPI_TTS_ENABLED", "1") == "1"
    tts_model_path: str = os.environ.get(
        "BOOKAPI_TTS_MODEL_PATH", "/tmp/pybookapi-tts/models/kokoro-v1.0.onnx"
    )
    tts_voices_path: str = os.environ.get(
        "BOOKAPI_TTS_VOICES_PATH", "/tmp/pybookapi-tts/models/voices-v1.0.bin"
    )
    tts_cache_dir: str = os.environ.get(
        "BOOKAPI_TTS_CACHE_DIR", "/tmp/pybookapi-tts/cache"
    )
    tts_cache_max_entries: int = _env_int("BOOKAPI_TTS_CACHE_MAX_ENTRIES", 512)
    tts_cache_max_bytes: int = _env_int(
        "BOOKAPI_TTS_CACHE_MAX_BYTES", 512 * 1024 * 1024
    )
    tts_threads: int = _env_int("BOOKAPI_TTS_THREADS", 4)
    tts_max_concurrency: int = _env_int("BOOKAPI_TTS_MAX_CONCURRENCY", 2)
    tts_preload: bool = os.environ.get("BOOKAPI_TTS_PRELOAD", "0") == "1"
    tts_auto_download: bool = os.environ.get("BOOKAPI_TTS_AUTO_DOWNLOAD", "1") == "1"
    tts_default_voice: str = os.environ.get("BOOKAPI_TTS_DEFAULT_VOICE", "af_heart")
    tts_model_url: str = os.environ.get(
        "BOOKAPI_TTS_MODEL_URL",
        "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/kokoro-v1.0.onnx",
    )
    tts_voices_url: str = os.environ.get(
        "BOOKAPI_TTS_VOICES_URL",
        "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0/voices-v1.0.bin",
    )
    # Caramel-2 expressive voices (PyTorch CPU port, ~2.4 GB weights, slow on CPU).
    tts_caramel_enabled: bool = os.environ.get("BOOKAPI_TTS_CARAMEL_ENABLED", "1") == "1"
    tts_caramel_dir: str = os.environ.get(
        "BOOKAPI_TTS_CARAMEL_DIR", "/tmp/pybookapi-tts/models/caramel"
    )
    tts_caramel_threads: int = _env_int("BOOKAPI_TTS_CARAMEL_THREADS", 2)
    tts_caramel_max_concurrency: int = _env_int("BOOKAPI_TTS_CARAMEL_MAX_CONCURRENCY", 1)
    tts_caramel_steps: int = _env_int("BOOKAPI_TTS_CARAMEL_STEPS", 10)
    tts_caramel_best_of: int = _env_int("BOOKAPI_TTS_CARAMEL_BEST_OF", 1)
    tts_caramel_seed: int = _env_int("BOOKAPI_TTS_CARAMEL_SEED", 697)
    extra: dict[str, str] = field(default_factory=dict)


settings = Settings()
