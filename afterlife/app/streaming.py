"""Direct upstream streaming fast path.

The Antra engine's public API only produces finished files::

    download_tracks() -> DownloadResult(file_path=...)

so the current ``/track/download`` route downloads the whole song, optionally
transcodes it, embeds cover art/lyrics, and only then serves it with
``FileResponse``. That makes TTFB equal to the whole pipeline.

However, the mirror adapters Antra uses internally fetch the audio from a plain
HTTP ``/api/stream/{track_id}`` endpoint. When the resolver selects one of those
adapters we can relay the upstream body straight to the client instead of
writing it to disk first. That removes the download -> transcode -> tag -> serve
round trip:

* no local disk write or file copy
* no ffmpeg re-encode (the mirror already serves the requested codec)
* the first byte reaches the client as soon as the mirror responds

Sources that cannot be relayed stay on the existing download path:

* ``deezer_mirror`` serves an encrypted (Blowfish) stream that must be
  decrypted locally, so it cannot be proxied as-is.
* Apple's direct WebPlayback path is fragmented, encrypted HLS; only the
  FairPlay wrapper ``/api/stream/{id}`` is plain bytes.
* A requested output format that the source cannot serve natively (e.g. FLAC
  from Apple, MP3 from any mirror) would need a local transcode.

The tradeoff is metadata: a raw relayed stream keeps whatever tags the mirror
already put in the file, so cover art/lyrics that Antra would have embedded are
not added. Callers that need those should use the non-streaming path.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from functools import lru_cache
from typing import Any, Optional

import requests

logger = logging.getLogger(__name__)

# Adapters whose download() is a plain `GET <mirror>/api/stream/{id}` relay.
_STREAMABLE_SOURCES = {"apple", "qobuz_mirror", "tidal_mirror"}

# Output formats each source can serve without a local transcode.
_ALLOWED_FORMATS: dict[str, set[str]] = {
    # The FairPlay wrapper serves ALAC by default and native AAC with
    # ?format=aac. It cannot serve FLAC/MP3.
    "apple": {"source", "alac", "m4a", "aac"},
    # The Qobuz mirror serves FLAC (24-bit unless &strict_24 is off).
    "qobuz_mirror": {"source", "flac", "lossless", "lossless-24"},
    # The Tidal mirror serves FLAC or native AAC depending on the stream params.
    "tidal_mirror": {
        "source", "flac", "lossless", "lossless-16", "lossless-24", "m4a", "aac",
    },
}

# Keep only the headers the mirrors actually need; never forward cookies or
# caller-supplied headers upstream.
_FORWARD_REQUEST_HEADERS = ("X-API-Key", "User-Agent", "Accept")

# Upstream response headers worth exposing to the client.
# Content-Disposition is intentionally not forwarded: Apple's wrapper names the
# file after the numeric track id, and we already provide a sanitized title.
_FORWARD_RESPONSE_HEADERS = (
    "Accept-Ranges",
    "Content-Length",
    "Content-Range",
    "ETag",
    "Last-Modified",
    "Cache-Control",
)


@dataclass
class StreamTarget:
    """Everything needed to open one upstream audio stream."""

    url: str
    params: dict[str, str]
    headers: dict[str, str]
    media_type: str
    filename: str
    source: str
    # The adapter's TLS-fallback session, when available. Kept out of headers.
    session: Any = field(default=None, repr=False, compare=False)


def _format_key(output_format: Optional[str]) -> str:
    return (output_format or "source").strip().lower()


def can_stream_source(source: str, output_format: Optional[str]) -> bool:
    return (
        source in _STREAMABLE_SOURCES
        and _format_key(output_format) in _ALLOWED_FORMATS[source]
    )


def _session_headers(adapter: Any) -> dict[str, str]:
    session = getattr(adapter, "_session", None)
    raw = getattr(session, "headers", None) or {}
    try:
        items = raw.items()
    except AttributeError:
        return {}
    return {k: v for k, v in items if k in _FORWARD_REQUEST_HEADERS}


def _media_type_and_ext(source: str, result: Any) -> tuple[str, str]:
    if source == "qobuz_mirror":
        return "audio/flac", ".flac"
    if source == "tidal_mirror":
        audio_format = getattr(getattr(result, "audio_format", None), "value", "")
        if str(audio_format).lower() == "flac":
            return "audio/flac", ".flac"
        return "audio/mp4", ".m4a"
    # Apple: ALAC and AAC are both MP4 containers.
    return "audio/mp4", ".m4a"


def _safe_filename(title: Optional[str], ext: str) -> str:
    name = "".join(
        ch if ch.isalnum() or ch in " -_()[]." else "_"
        for ch in (title or "track")
    ).strip()
    return (name or "track")[:120] + ext


def _apple_mirror(adapter: Any) -> str:
    getter = getattr(adapter, "_get_working_mirror", None)
    if callable(getter):
        try:
            return str(getter() or "").rstrip("/")
        except Exception:  # noqa: BLE001 - fall through to the raw list
            pass
    mirrors = getattr(adapter, "_mirrors", None) or []
    return str(mirrors[0]).rstrip("/") if mirrors else ""


def build_stream_target(
    adapter: Any,
    result: Any,
    output_format: Optional[str],
    *,
    title: Optional[str] = None,
) -> Optional[StreamTarget]:
    """Map a resolved ``(SearchResult, adapter)`` pair to an upstream stream.

    Returns ``None`` when the source/format combination is not a plain relay,
    so the caller can fall back to the existing download pipeline.
    """
    source = str(getattr(adapter, "name", "") or getattr(result, "source", ""))
    stream_id = getattr(result, "stream_id", None)
    fmt = _format_key(output_format)

    if not stream_id or not can_stream_source(source, fmt):
        return None

    params: dict[str, str] = {}
    if source == "apple":
        base = _apple_mirror(adapter)
        if fmt in {"m4a", "aac"}:
            params = {"format": "aac", "progressive": "1"}
        else:
            params = {"progressive": "1"}
    elif source == "qobuz_mirror":
        base = str(getattr(adapter, "_base", "") or "").rstrip("/")
        if fmt == "lossless-24":
            params = {"strict_24": "1"}
    else:  # tidal_mirror
        base = str(getattr(adapter, "_base", "") or "").rstrip("/")
        stream_params = getattr(adapter, "_stream_params", None)
        if callable(stream_params):
            try:
                params = dict(stream_params() or {})
            except Exception:  # noqa: BLE001 - keep the default stream
                params = {}

    if not base:
        return None

    media_type, ext = _media_type_and_ext(source, result)
    filename = _safe_filename(title or getattr(result, "title", None), ext)
    return StreamTarget(
        url=f"{base}/api/stream/{stream_id}",
        params=params,
        headers=_session_headers(adapter),
        media_type=media_type,
        filename=filename,
        source=source,
        session=getattr(adapter, "_session", None),
    )


@lru_cache(maxsize=8)
def _get_engine(output_format: str):
    """Build (and reuse) the Antra engine for one output format.

    Building adapters performs mirror health probes and constructs a library
    organizer, so doing it per request would erase the streaming win.
    """
    from .engine import _import, get_service

    service = get_service()
    options_mod = _import("antra.core.service")
    options = options_mod.RuntimeOptions(output_format=output_format)
    cfg = service.build_runtime_config(options)
    return service.build_engine(cfg)


def resolve_stream_target(
    url: str,
    *,
    output_format: Optional[str] = None,
    fetch_lyrics: Optional[bool] = None,
    enrich_album_data: Optional[bool] = None,
) -> Optional[StreamTarget]:
    """Resolve the first track and return an upstream stream descriptor.

    This performs the same metadata fetch + adapter search as the download
    path, but stops before downloading. Runs blocking network I/O, so callers
    must invoke it from a worker thread (``run_in_threadpool``).
    """
    from .engine import _call, _import, get_service, require_feature

    require_feature("metadata")
    url = (url or "").strip()
    if not url:
        return None

    service = get_service()
    options_mod = _import("antra.core.service")
    options = options_mod.RuntimeOptions(
        fetch_lyrics=fetch_lyrics,
        enrich_album_data=enrich_album_data,
        output_format=output_format,
    )
    tracks = _call("metadata resolve", service.fetch_playlist_tracks, url, options=options)
    if not tracks:
        return None

    engine = _get_engine(_format_key(output_format))
    resolution = _call("stream resolve", engine.resolver.resolve, tracks[0])
    if not resolution:
        return None

    result, adapter = resolution
    target = build_stream_target(
        adapter, result, output_format, title=getattr(tracks[0], "title", None)
    )
    if target is None:
        logger.info(
            "[stream] source=%s format=%s is not directly streamable — using download path",
            getattr(adapter, "name", "?"),
            output_format,
        )
    return target


def open_stream(target: StreamTarget, range_header: Optional[str] = None) -> requests.Response:
    """Open the upstream body without buffering it.

    Mirrors can be slow to first byte (Apple's wrapper fetches lossless masters
    server-side), so only the connect phase is bounded; the read timeout is left
    open while bytes are flowing.
    """
    headers = dict(target.headers)
    if range_header:
        headers["Range"] = range_header
    session = target.session
    get = getattr(session, "get", None)
    if callable(get):
        return get(
            target.url,
            params=target.params or None,
            headers=headers,
            stream=True,
            timeout=(15, None),
        )
    return requests.get(
        target.url,
        params=target.params or None,
        headers=headers,
        stream=True,
        timeout=(15, None),
    )


def response_headers(response: requests.Response, target: StreamTarget) -> dict[str, str]:
    headers = {"Content-Disposition": f'inline; filename="{target.filename}"'}
    for name in _FORWARD_RESPONSE_HEADERS:
        value = response.headers.get(name)
        if value:
            headers[name] = value
    return headers


def iter_stream(response: requests.Response):
    """Yield upstream chunks and always release the connection."""
    from .scaler import get_load_tracker

    tracker = get_load_tracker()
    tracker.enter()
    try:
        for chunk in response.iter_content(131072):
            if chunk:
                yield chunk
    finally:
        tracker.exit()
        try:
            response.close()
        except Exception:  # noqa: BLE001 - closing must never mask the stream
            pass
