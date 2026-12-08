"""Runtime configuration for the Antra API.

Everything is environment driven so the same image works for local development
and for "mission" consumers that need to point at a different engine checkout
or library root. Nothing here imports the Antra engine; the engine is resolved
lazily in :mod:`app.engine`.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "").strip())
    except (TypeError, ValueError):
        return default


def _env_positive_int(name: str, default: int) -> int:
    value = _env_int(name, default)
    return value if value > 0 else default


def _env_list(name: str, default: list[str]) -> list[str]:
    raw = os.environ.get(name)
    if not raw:
        return default
    return [part.strip() for part in raw.split(",") if part.strip()]


@dataclass(frozen=True)
class Settings:
    """Immutable, process-wide settings snapshot."""

    # Where the Antra Python engine lives (the checkout that contains ``antra/``).
    engine_path: str = field(default_factory=lambda: os.environ.get(
        "ANTRA_ENGINE_PATH", "/tmp/antra"))

    # Writable library root. File / cleanup endpoints are confined to this tree.
    library_root: str = field(default_factory=lambda: str(
        Path(os.environ.get("ANTRA_LIBRARY_ROOT", "~/Music")).expanduser()))

    # Destructive operations (dedupe, cleanup, tag) are OFF unless explicitly
    # enabled. A mission that only reads metadata can never accidentally delete
    # a user's library.
    allow_writes: bool = field(default_factory=lambda: _env_bool("ANTRA_ALLOW_WRITES", False))

    # CORS origins for browser callers.
    cors_origins: list[str] = field(default_factory=lambda: _env_list(
        "ANTRA_API_CORS_ORIGINS", ["*"]))

    # Simple in-process rate limit, per client IP, requests per minute.
    rate_limit_per_minute: int = field(default_factory=lambda: _env_int(
        "ANTRA_API_RATE_LIMIT", 120))

    # Upper bound for a single proxied artwork download.
    max_artwork_bytes: int = field(default_factory=lambda: _env_int(
        "ANTRA_API_MAX_ARTWORK_BYTES", 8 * 1024 * 1024))

    request_timeout_seconds: int = field(default_factory=lambda: _env_int(
        "ANTRA_API_REQUEST_TIMEOUT", 60))

    # Locally running OpenCode server (`opencode serve`) used by /api/v1/suggest.
    # The server owns provider credentials and answers with its default model
    # unless OPENCODE_MODEL pins one (provider/model format).
    opencode_base_url: str = field(default_factory=lambda: (
        os.environ.get("OPENCODE_BASE_URL", "").strip().rstrip("/")
        or "http://127.0.0.1:4096"))
    opencode_model: str = field(default_factory=lambda: os.environ.get(
        "OPENCODE_MODEL", "").strip())
    opencode_server_username: str = field(default_factory=lambda: os.environ.get(
        "OPENCODE_SERVER_USERNAME", "opencode").strip() or "opencode")
    opencode_server_password: str = field(default_factory=lambda: os.environ.get(
        "OPENCODE_SERVER_PASSWORD", "").strip())
    opencode_timeout_seconds: int = field(default_factory=lambda: _env_positive_int(
        "OPENCODE_TIMEOUT", 90))

    # Ollama local/remote endpoint, consumed through Vercel AI SDK's
    # OpenAI-compatible provider adapter (Ollama exposes /v1/chat/completions).
    ollama_base_url: str = field(default_factory=lambda: (
        os.environ.get("OLLAMA_BASE_URL", "").strip().rstrip("/")
        or "http://127.0.0.1:11434/v1"))
    ollama_api_key: str = field(default_factory=lambda: os.environ.get(
        "OLLAMA_API_KEY", "").strip())
    ollama_model: str = field(default_factory=lambda: (
        os.environ.get("OLLAMA_MODEL", "").strip()
        or "qwen3.5:0.8b-mlx"))
    ollama_timeout_seconds: int = field(default_factory=lambda: _env_positive_int(
        "OLLAMA_TIMEOUT", 120))

    # Allowlisted hosts for the artwork proxy (SSRF guard).
    artwork_hosts: list[str] = field(default_factory=lambda: _env_list(
        "ANTRA_API_ARTWORK_HOSTS",
        [
            "mzstatic.com",
            "scdn.co",
            "spotifycdn.com",
            "dzcdn.net",
            "deezer.com",
            "qobuz.com",
            "tidal.com",
            "amazon.com",
            "media-amazon.com",
        ],
    ))

    def library_path(self) -> Path:
        return Path(self.library_root).expanduser().resolve()


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def reset_settings_cache() -> None:
    """Test helper: force the next ``get_settings`` call to re-read the env."""
    get_settings.cache_clear()
