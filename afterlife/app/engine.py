"""Thin, defensive adapter around the Antra Python engine.

Every function here is intentionally side-effect free until it is called and
imports the engine lazily. Importing this module never requires the engine or
its heavy dependencies to be installed, so the API can boot, serve ``/health``
and report which features are available even on a bare machine.

Design rules:
* Audio downloads are delegated to Antra through download_by_url; the
  requested output format is passed through RuntimeOptions.
* Every engine exception is wrapped in an :class:`AppError` so callers receive
  a stable JSON error envelope instead of a traceback.
* Returned objects are normalised to JSON-safe primitives.
"""
from __future__ import annotations

import base64
import dataclasses
import functools
import importlib
import io
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Iterable, Optional
from urllib.parse import urlparse

import requests

from .config import get_settings
from .errors import (
    BadRequest,
    EngineUnavailable,
    FeatureUnavailable,
    Forbidden,
    NotFound,
    UnsafeRequest,
    UpstreamError,
)

# Feature -> module that must import for the feature to be usable.
_FEATURE_MODULES: dict[str, str] = {
    "search": "antra.core.service",
    "metadata": "antra.core.service",
    "discography": "antra.core.apple_fetcher",
    "discovery": "antra.core.discovery",
    "availability": "antra.core.availability",
    "library": "antra.utils.library_maintenance",
    "cleanup": "antra.utils.cleanup",
    "files": "antra.utils.inspector",
    "lyrics": "antra.utils.lyrics",
    "tagger": "antra.utils.tagger",
    "playlist": "antra.utils.playlist_export",
    "loudness": "antra.utils.replaygain",
}

_engine_path_ready = False


# ── engine resolution ──────────────────────────────────────────────────────
def ensure_engine_on_path() -> str:
    """Put the engine checkout on ``sys.path`` once and return its path."""
    global _engine_path_ready
    path = get_settings().engine_path
    if path and path not in sys.path:
        sys.path.insert(0, path)
    _engine_path_ready = True
    return path


def _import(dotted: str):
    ensure_engine_on_path()
    try:
        return importlib.import_module(dotted)
    except ModuleNotFoundError as exc:
        raise EngineUnavailable(
            f"Antra engine module '{dotted}' is not importable from "
            f"ANTRA_ENGINE_PATH={get_settings().engine_path!r}: {exc}"
        ) from exc
    except Exception as exc:  # pragma: no cover - engine import side effects
        raise EngineUnavailable(
            f"Antra engine module '{dotted}' failed to import: {exc}"
        ) from exc


def engine_status() -> dict[str, Any]:
    """Report whether the engine and each feature module are importable."""
    status: dict[str, Any] = {
        "engine_path": get_settings().engine_path,
        "engine_found": os.path.isdir(get_settings().engine_path),
        "features": {},
    }
    for feature, module in _FEATURE_MODULES.items():
        try:
            _import(module)
            status["features"][feature] = {"available": True}
        except Exception as exc:  # noqa: BLE001 - report, never raise here
            status["features"][feature] = {
                "available": False,
                "error": str(exc),
            }
    status["available"] = all(f["available"] for f in status["features"].values())
    return status


def require_feature(feature: str) -> None:
    module = _FEATURE_MODULES.get(feature)
    if not module:
        raise FeatureUnavailable(f"Unknown feature '{feature}'")
    try:
        _import(module)
    except EngineUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001
        raise FeatureUnavailable(f"Feature '{feature}' is unavailable: {exc}") from exc


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {k: _jsonable(v) for k, v in dataclasses.asdict(value).items()}
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(v) for v in value]
    if hasattr(value, "isoformat"):
        try:
            return value.isoformat()
        except Exception:  # noqa: BLE001
            pass
    return str(value)


# ── config / service ───────────────────────────────────────────────────────
@functools.lru_cache(maxsize=1)
def get_config():
    mod = _import("antra.core.config")
    try:
        return mod.load_config()
    except Exception as exc:  # pragma: no cover - config parsing
        raise EngineUnavailable(f"Could not load Antra config: {exc}") from exc


@functools.lru_cache(maxsize=1)
def get_service():
    mod = _import("antra.core.service")
    try:
        return mod.AntraService(config=get_config())
    except Exception as exc:  # pragma: no cover - construction side effects
        raise EngineUnavailable(f"Could not construct AntraService: {exc}") from exc


def reset_engine_cache() -> None:
    get_config.cache_clear()
    get_service.cache_clear()


def _call(feature: str, fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except (BadRequest, Forbidden, NotFound, UnsafeRequest):
        raise
    except EngineUnavailable:
        raise
    except ValueError as exc:
        raise BadRequest(str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise UpstreamError(f"{feature} failed: {exc}") from exc


# ── search / artists / discography ─────────────────────────────────────────
def search_catalog(query: str, kind: str = "song", source: str = "apple",
                   limit: int = 25) -> list[dict]:
    require_feature("search")
    service = get_service()
    rows = _call("catalog search", service.search_catalog, query,
                 kind=kind, source=source, limit=limit)
    return _jsonable(rows or [])


def search_artists(query: str, source: str = "spotify") -> list[dict]:
    require_feature("search")
    service = get_service()
    rows = _call("artist search", service.search_artists, query, source=source)
    return _jsonable(rows or [])


def get_discography(artist_url: str) -> dict:
    """Resolve an artist discography, mirroring the desktop app's fallbacks."""
    require_feature("discography")
    url = (artist_url or "").strip()
    if not url:
        raise BadRequest("artist_url is required")
    cfg = get_config()

    if "music.apple.com" in url and "/artist/" in url:
        fetcher = _import("antra.core.apple_fetcher").AppleFetcher()
        info = _call("discography", fetcher.fetch_artist_discography_info, url)
        return _jsonable(info or {})

    if "music.amazon." in url and "/artists/" in url:
        mod = _import("antra.core.amazon_music_fetcher")
        fetcher = mod.AmazonMusicFetcher(mirrors=getattr(cfg, "amazon_mirrors", None))
        info = _call("discography", fetcher.fetch_artist_discography_info, url)
        return _jsonable(info or {})

    sp_dc = (getattr(cfg, "spotify_sp_dc", "") or "").strip()
    if sp_dc:
        try:
            partner = _import("antra.core.spotify_partner").SpotifyPartnerClient(sp_dc)
            info = partner.fetch_artist_discography_info(url)
            if info and info.get("albums"):
                return _jsonable(info)
        except Exception:  # noqa: BLE001 - fall through to public client
            pass

    spotify_mod = _import("antra.core.spotify")
    client = spotify_mod.SpotifyClient(
        cfg.spotify_client_id,
        cfg.spotify_client_secret,
        cfg.spotify_market,
        redirect_uri=cfg.spotify_redirect_uri,
        auth_storage_path=cfg.spotify_auth_path,
    )
    info = _call("discography", client.fetch_artist_discography_info, url)
    return _jsonable(info or {})


# ── discovery ──────────────────────────────────────────────────────────────
def get_discovery(source: str = "apple", storefront: str = "us",
                  genre_id: Optional[str] = None,
                  genre_name: Optional[str] = None) -> dict:
    require_feature("discovery")
    mod = _import("antra.core.discovery")
    cfg = get_config()
    if source == "spotify":
        sp_dc = (getattr(cfg, "spotify_sp_dc", "") or "").strip()
        if sp_dc:
            try:
                data = mod.SpotifyDiscovery(sp_dc).get_discovery_data(
                    storefront=storefront, genre_id=genre_id, genre_name=genre_name)
                if isinstance(data, dict) and (data.get("top_albums") or data.get("top_playlists")):
                    return {"source": "spotify", "data": _jsonable(data)}
            except Exception:  # noqa: BLE001
                pass
    data = mod.AppleDiscovery().get_discovery_data(
        storefront=storefront, genre_id=genre_id, genre_name=genre_name)
    return {"source": "apple", "data": _jsonable(data)}


def get_discovery_genres(source: str = "apple", storefront: str = "us") -> list:
    require_feature("discovery")
    mod = _import("antra.core.discovery")
    cfg = get_config()
    if source == "spotify":
        sp_dc = (getattr(cfg, "spotify_sp_dc", "") or "").strip()
        if sp_dc:
            try:
                return _jsonable(mod.SpotifyDiscovery(sp_dc).get_genres(storefront=storefront))
            except Exception:  # noqa: BLE001
                pass
    return _jsonable(mod.AppleDiscovery().get_genres(storefront=storefront))


# ── track metadata ─────────────────────────────────────────────────────────
def _to_track(data: dict):
    mod = _import("antra.core.models")
    track_cls = mod.TrackMetadata
    allowed = {f.name for f in dataclasses.fields(track_cls)}
    payload = {k: v for k, v in (data or {}).items() if k in allowed}
    artists = payload.get("artists")
    if isinstance(artists, str):
        payload["artists"] = [artists]
    if not payload.get("title"):
        raise BadRequest("track.title is required")
    payload.setdefault("artists", [])
    payload.setdefault("album", "")
    return track_cls(**payload)


def track_to_dict(track) -> dict:
    out = _jsonable(track)
    if isinstance(out, dict):
        if "artists" in out and "artist_string" not in out:
            artists = out.get("artists") or []
            out["artist_string"] = ", ".join(str(a) for a in artists)
    return out


def resolve_metadata(url: str, *, fetch_lyrics: Optional[bool] = None,
                     enrich_album_data: Optional[bool] = None) -> dict:
    require_feature("metadata")
    url = (url or "").strip()
    if not url:
        raise BadRequest("url is required")
    service = get_service()
    options_mod = _import("antra.core.service")
    options = options_mod.RuntimeOptions(
        fetch_lyrics=fetch_lyrics, enrich_album_data=enrich_album_data)
    tracks = _call("metadata resolve", service.fetch_playlist_tracks, url, options=options)
    rows = [track_to_dict(t) for t in (tracks or [])]
    first = rows[0] if rows else {}
    return {
        "url": url,
        "track_count": len(rows),
        "playlist_name": first.get("playlist_name"),
        "playlist_owner": first.get("playlist_owner"),
        "cover_art_url": first.get("playlist_artwork_url") or first.get("artwork_url"),
        "tracks": rows,
    }


def download_by_url(url: str, *, fetch_lyrics: Optional[bool] = None,
                    enrich_album_data: Optional[bool] = None,
                    output_format: Optional[str] = None) -> list[dict]:
    require_feature("metadata")
    url = (url or "").strip()
    if not url:
        raise BadRequest("url is required")
    service = get_service()
    options_mod = _import("antra.core.service")
    options = options_mod.RuntimeOptions(
        fetch_lyrics=fetch_lyrics,
        enrich_album_data=enrich_album_data,
        output_format=output_format,
    )
    tracks = _call("metadata resolve", service.fetch_playlist_tracks, url, options=options)
    if not tracks:
        raise BadRequest("no tracks resolved from url")
    results = _call("download", service.download_tracks, tracks, options=options)
    out = []
    for r in (results or []):
        out.append(_jsonable(r))
    return out


def lookup_availability(url: str) -> dict:
    require_feature("availability")
    url = (url or "").strip()
    if not url:
        raise BadRequest("url is required")
    mod = _import("antra.core.availability")
    cfg = get_config()
    info = _call("availability", mod.lookup_album_availability, url, cfg)
    return _jsonable(info or {})
    require_feature("availability")
    url = (url or "").strip()
    if not url:
        raise BadRequest("url is required")
    mod = _import("antra.core.availability")
    cfg = get_config()
    info = _call("availability", mod.lookup_album_availability, url, cfg)
    return _jsonable(info or {})


# ── artwork proxy ──────────────────────────────────────────────────────────
_MZSTATIC_SIZE_RE = None


def _is_allowed_artwork_host(host: str) -> bool:
    host = (host or "").lower()
    return any(host == allowed or host.endswith("." + allowed)
               for allowed in get_settings().artwork_hosts)


def _rewrite_artwork_size(url: str, size: Optional[int]) -> str:
    if not size:
        return url
    # Apple/iTunes thumbnails: .../100x100bb.jpg -> .../{size}x{size}bb.jpg
    import re
    if "mzstatic.com" in url:
        return re.sub(r"/\d+x\d+bb\.jpg$", f"/{size}x{size}bb.jpg", url)
    return url


def _maybe_resize(data: bytes, content_type: str, size: Optional[int]) -> tuple[bytes, str]:
    if not size or not content_type.startswith("image/"):
        return data, content_type
    try:
        from PIL import Image
    except Exception:  # noqa: BLE001 - Pillow optional
        return data, content_type
    try:
        img = Image.open(io.BytesIO(data))
        if max(img.size) <= size:
            return data, content_type
        img.thumbnail((size, size))
        buf = io.BytesIO()
        fmt = "PNG" if "png" in content_type else "JPEG"
        img.convert("RGB").save(buf, format=fmt, quality=90)
        return buf.getvalue(), f"image/{fmt.lower()}"
    except Exception:  # noqa: BLE001
        return data, content_type


def fetch_artwork(url: str, size: Optional[int] = None) -> tuple[bytes, str]:
    url = (url or "").strip()
    if not url:
        raise BadRequest("url is required")
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        raise UnsafeRequest("artwork url must be http(s)")
    if not _is_allowed_artwork_host(parsed.hostname or ""):
        raise UnsafeRequest(f"artwork host '{parsed.hostname}' is not allowlisted")

    target = _rewrite_artwork_size(url, size)
    limit = get_settings().max_artwork_bytes
    try:
        resp = requests.get(target, timeout=get_settings().request_timeout_seconds,
                            stream=True, headers={"User-Agent": "AntraAPI/1.0"})
        resp.raise_for_status()
        content_type = resp.headers.get("content-type", "application/octet-stream").split(";")[0]
        if not content_type.startswith("image/"):
            raise UpstreamError(f"artwork url returned {content_type!r}, not an image")
        chunks: list[bytes] = []
        total = 0
        for chunk in resp.iter_content(64 * 1024):
            total += len(chunk)
            if total > limit:
                raise UpstreamError("artwork exceeds configured size limit")
            chunks.append(chunk)
        data = b"".join(chunks)
    except requests.RequestException as exc:
        raise UpstreamError(f"artwork fetch failed: {exc}") from exc
    return _maybe_resize(data, content_type, size)


# ── library maintenance ────────────────────────────────────────────────────
def find_duplicate_albums(root: str) -> list[dict]:
    require_feature("library")
    mod = _import("antra.utils.library_maintenance")
    return _jsonable(_call("duplicate albums", mod.find_duplicate_albums, root))


def dedupe_duplicate_albums(root: str, *, dry_run: bool = True) -> dict:
    require_feature("library")
    mod = _import("antra.utils.library_maintenance")
    if dry_run:
        groups = _jsonable(mod.find_duplicate_albums(root))
        return {"dry_run": True, "groups": groups,
                "duplicate_albums": sum(len(g.get("duplicates", [])) for g in groups)}
    _require_writes()
    report = _call("dedupe albums", mod.dedupe_duplicate_albums, root)
    return {"dry_run": False, **_jsonable(report)}


def find_duplicate_songs(root: str) -> list[dict]:
    require_feature("library")
    mod = _import("antra.utils.library_maintenance")
    return _jsonable(_call("duplicate songs", mod.find_duplicate_songs, root))


def dedupe_duplicate_songs(root: str, *, dry_run: bool = True) -> dict:
    require_feature("library")
    mod = _import("antra.utils.library_maintenance")
    if dry_run:
        groups = _jsonable(mod.find_duplicate_songs(root))
        return {"dry_run": True, "groups": groups,
                "duplicate_songs": sum(len(g.get("duplicates", [])) for g in groups)}
    _require_writes()
    report = _call("dedupe songs", mod.dedupe_duplicate_songs, root)
    return {"dry_run": False, **_jsonable(report)}


def find_cleanup_candidates(root: str) -> list[dict]:
    require_feature("cleanup")
    mod = _import("antra.utils.cleanup")
    return _jsonable(_call("cleanup scan", mod.find_cleanup_candidates, root))


def cleanup_project_junk(root: str, *, dry_run: bool = True) -> dict:
    require_feature("cleanup")
    mod = _import("antra.utils.cleanup")
    if dry_run:
        candidates = _jsonable(mod.find_cleanup_candidates(root))
        return {"dry_run": True, "candidates": candidates,
                "reclaimable_bytes": sum(int(c.get("size_bytes") or 0) for c in candidates)}
    _require_writes()
    report = _call("cleanup", mod.cleanup_project_junk, root)
    return {"dry_run": False, **_jsonable(report)}


# ── files: inspect / analyze / lyrics / tag ────────────────────────────────
def inspect_file(path: str) -> dict:
    require_feature("files")
    p = _safe_local_path(path)
    if not p.exists():
        raise NotFound(f"file not found: {p}")
    mod = _import("antra.utils.inspector")
    return _jsonable(_call("inspect", mod.inspect_audio_file, str(p)))


def analyze_file(path: str, *, spectrogram: bool = True,
                 spectrogram_size: str = "1200x300") -> dict:
    import base64 as _b64
    require_feature("files")
    p = _safe_local_path(path)
    if not p.exists():
        raise NotFound(f"file not found: {p}")
    result: dict[str, Any] = {"path": str(p)}

    inspector = _import("antra.utils.inspector")
    result["inspection"] = _jsonable(inspector.inspect_audio_file(str(p)))

    try:
        rg = _import("antra.utils.replaygain")
        loudness = rg.measure(str(p))
        result["loudness"] = _jsonable(loudness) if loudness else None
    except Exception as exc:  # noqa: BLE001 - loudness is best-effort
        result["loudness"] = None
        result["loudness_error"] = str(exc)

    if spectrogram:
        try:
            runtime = _import("antra.utils.runtime")
            ffmpeg = runtime.get_ffmpeg_exe()
            if not ffmpeg:
                raise FeatureUnavailable("ffmpeg is not available")
            fd, tmp_path = tempfile.mkstemp(suffix=".png")
            os.close(fd)
            try:
                proc = subprocess.run(
                    [ffmpeg, "-y", "-i", str(p),
                     "-lavfi", f"showspectrumpic=s={spectrogram_size}:mode=combined:"
                               "legend=0:color=viridis:scale=log:gain=4",
                     "-frames:v", "1", tmp_path],
                    capture_output=True, timeout=120,
                )
                if proc.returncode != 0 or not os.path.exists(tmp_path):
                    raise UpstreamError(
                        "spectrogram failed: "
                        + proc.stderr.decode("utf-8", errors="replace")[-500:])
                with open(tmp_path, "rb") as fh:
                    result["spectrogram_png_base64"] = _b64.b64encode(fh.read()).decode()
            finally:
                if os.path.exists(tmp_path):
                    os.unlink(tmp_path)
        except (FeatureUnavailable, UpstreamError):
            raise
        except Exception as exc:  # noqa: BLE001
            raise UpstreamError(f"spectrogram failed: {exc}") from exc
    return result


def get_lyrics(track: dict) -> dict:
    require_feature("lyrics")
    t = _to_track(track)
    cfg = get_config()
    lyrics_mod = _import("antra.utils.lyrics")
    kwargs: dict[str, Any] = {}
    for key in ("musixmatch_api_key", "genius_api_key", "apple_mirrors",
                "deezer_mirrors"):
        if hasattr(cfg, key):
            kwargs[key] = getattr(cfg, key)
    mirror_key = getattr(cfg, "mirror_api_key", None)
    if mirror_key:
        kwargs["mirror_api_key"] = mirror_key
    try:
        fetcher = lyrics_mod.LyricsFetcher(**kwargs)
    except TypeError:
        fetcher = lyrics_mod.LyricsFetcher()
    plain, synced = _call("lyrics", fetcher.fetch, t)
    from antra.utils.lyrics import count_synced_lines
    return {
        "plain": plain,
        "synced": synced,
        "has_timing": bool(synced),
        "line_count": count_synced_lines(synced) if synced else 0,
    }


def tag_file(path: str, track: dict, *, provenance: bool = False) -> dict:
    require_feature("tagger")
    _require_writes()
    p = _safe_local_path(path)
    if not p.exists():
        raise NotFound(f"file not found: {p}")
    t = _to_track(track)
    tagger_mod = _import("antra.utils.tagger")
    tagger = tagger_mod.FileTagger()
    ok = _call("tag", tagger.tag, str(p), t, provenance=provenance)
    return {"path": str(p), "tagged": bool(ok)}


# ── playlists ──────────────────────────────────────────────────────────────
def export_playlist(tracks: Iterable[dict], fmt: str, out_path: str, *,
                    playlist_title: Optional[str] = None,
                    source_url: Optional[str] = None,
                    audio_extension: str = ".flac") -> dict:
    require_feature("playlist")
    mod = _import("antra.utils.playlist_export")
    track_objs = [_to_track(t) for t in (tracks or [])]
    if not track_objs:
        raise BadRequest("no tracks to export")
    summary = _call("playlist export", mod.export_playlist, track_objs, fmt, out_path,
                    playlist_title=playlist_title, source_url=source_url,
                    audio_extension=audio_extension)
    return _jsonable(summary)


def import_playlist(path: str, *, confine: bool = True) -> dict:
    require_feature("playlist")
    p = _safe_local_path(path) if confine else Path(path).expanduser().resolve()
    if not p.exists():
        raise NotFound(f"file not found: {p}")
    mod = _import("antra.utils.playlist_import")
    payload = _call("playlist import", mod.load_import_payload, str(p))
    # load_import_payload already validates rows into TrackMetadata objects and
    # returns the canonical ``name``; do not re-sanitise them here.
    tracks = payload.get("tracks") or []
    name = payload.get("name") or "Imported Playlist"
    return {
        "name": name,
        "track_count": len(tracks),
        "dropped": payload.get("dropped", 0),
        "tracks": [track_to_dict(t) for t in tracks],
    }


# ── guards ─────────────────────────────────────────────────────────────────
def _require_writes() -> None:
    if not get_settings().allow_writes:
        raise Forbidden(
            "write operations are disabled; set ANTRA_ALLOW_WRITES=1 to enable")


def _safe_local_path(path: str) -> Path:
    """Resolve a user path and confine it to the configured library root."""
    if not path:
        raise BadRequest("path is required")
    root = get_settings().library_path()
    try:
        p = Path(path).expanduser().resolve()
    except (OSError, RuntimeError) as exc:
        raise BadRequest(f"invalid path: {exc}") from exc
    try:
        p.relative_to(root)
    except ValueError:
        raise UnsafeRequest(
            f"path must live inside the library root ({root})") from None
    return p
