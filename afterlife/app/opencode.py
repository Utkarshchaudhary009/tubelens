"""Adapter around a locally running OpenCode server.

The API never shells out to the CLI: it talks to ``opencode serve`` over its v1
HTTP API using the official ``opencode-ai`` Python SDK. The server owns provider
credentials and answers with its default model unless ``OPENCODE_MODEL`` pins
one. Tools are disabled for every suggestion request so the model can only
produce text.
"""
from __future__ import annotations

import base64
import json
import re
from typing import Any, Callable, Optional
from urllib.parse import urlsplit, urlunsplit

from .config import get_settings
from .errors import FeatureUnavailable, UpstreamError

# Baseline tool set for opencode v1.19.x. The client also asks the server for
# its current IDs so newer tools are disabled too.
_BASELINE_TOOL_IDS = (
    "apply_patch",
    "bash",
    "edit",
    "glob",
    "grep",
    "invalid",
    "question",
    "read",
    "skill",
    "task",
    "todowrite",
    "webfetch",
    "websearch",
    "write",
)

_SYSTEM_PROMPT = (
    "You are a music recommendation engine. Answer with a single JSON object "
    "and no prose. Every track, playlist, artist and song must be a real, "
    "well-known release. Never invent catalog IDs or URLs."
)

_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.S | re.I)
_MAX_TEXT = 500


def _safe_url(url: str) -> str:
    """Render a base URL without userinfo/query/fragment for logs and errors."""
    try:
        parts = urlsplit(url)
        if not parts.hostname:
            return "<configured OpenCode server>"
        netloc = parts.hostname
        if parts.port:
            netloc = f"{netloc}:{parts.port}"
        return urlunsplit((parts.scheme, netloc, parts.path, "", ""))
    except ValueError:
        return "<configured OpenCode server>"


def _sdk():
    """Import the SDK lazily so the API can boot even without it installed."""
    try:
        import opencode_ai
    except ModuleNotFoundError as exc:  # pragma: no cover - pinned dependency
        raise FeatureUnavailable(
            "the opencode-ai SDK is not installed; run "
            "`pip install -r afterlife/requirements.txt`"
        ) from exc
    return opencode_ai


def _user_prompt(artist: str, song: str) -> str:
    return (
        "Build a listening plan from this seed.\n"
        f"Seed artist: {artist}\n"
        f"Seed song: {song}\n\n"
        "Return JSON with exactly these keys:\n"
        '{"mix": {"title": str, "description": str, '
        '"tracks": [{"title": str, "artist": str}]}, '
        '"playlists": [{"title": str, "description": str, "tracks": [...]}], '
        '"artists": [{"name": str, "reason": str}], '
        '"songs": [{"title": str, "artist": str, "reason": str}]}\n'
        "The mix is a 15-25 track flow that starts near the seed and widens out. "
        "Each playlist is a themed 10-20 track set; give 3-5 playlists, 5-8 "
        "artists and 8-15 songs. Prefer real, well-known tracks. No URLs, IDs or "
        "markdown."
    )


def _text(value: Any, limit: int = _MAX_TEXT) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        parts = [_text(item, limit) for item in value]
        return ", ".join(part for part in parts if part)[:limit]
    if isinstance(value, dict):
        for key in ("name", "title", "text"):
            if key in value:
                return _text(value[key], limit)
        return ""
    return str(value).strip()[:limit]


def _dump(item: Any) -> Any:
    if isinstance(item, dict):
        return item
    dump = getattr(item, "model_dump", None)
    if callable(dump):
        try:
            return dump(by_alias=True)
        except TypeError:  # pragma: no cover - defensive for older Pydantic
            return dump()
    return item


def _assistant_text(payload: Any) -> str:
    """Extract assistant text from a chat payload or a messages list."""
    parts: Any = []
    if isinstance(payload, dict):
        parts = payload.get("parts") or []
    elif isinstance(payload, list):
        for item in payload:
            info = item.get("info") if isinstance(item, dict) else None
            if isinstance(info, dict) and info.get("role") == "assistant":
                parts = item.get("parts") or []
    chunks = []
    for part in parts if isinstance(parts, list) else []:
        if isinstance(part, dict) and part.get("type") == "text":
            text = part.get("text")
            if isinstance(text, str) and text.strip():
                chunks.append(text)
    return "\n".join(chunks).strip()


def extract_json(text: str) -> dict[str, Any]:
    """Parse the model's JSON, tolerating markdown fences and stray prose."""
    text = (text or "").strip()
    if not text:
        raise UpstreamError("OpenCode returned an empty response")
    match = _FENCE_RE.search(text)
    if match:
        text = match.group(1).strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            raise UpstreamError("OpenCode response was not JSON") from None
        try:
            data = json.loads(text[start:end + 1])
        except json.JSONDecodeError as exc:
            raise UpstreamError(
                f"OpenCode response was not valid JSON: {exc.msg}") from exc
    if not isinstance(data, dict):
        raise UpstreamError("OpenCode response JSON was not an object")
    return data


def _track(raw: Any) -> Optional[dict[str, Any]]:
    if isinstance(raw, str):
        title = _text(raw, 200)
        return {"title": title, "artist": None} if title else None
    if not isinstance(raw, dict):
        return None
    title = _text(raw.get("title") or raw.get("name") or raw.get("song"), 200)
    if not title:
        return None
    artist = _text(raw.get("artist") or raw.get("artists"), 200) or None
    return {"title": title, "artist": artist}


def _tracks(raw: Any, limit: int) -> list[dict[str, Any]]:
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for item in raw:
        track = _track(item)
        if not track:
            continue
        key = (track["title"].lower(), (track["artist"] or "").lower())
        if key in seen:
            continue
        seen.add(key)
        out.append(track)
        if len(out) >= limit:
            break
    return out


def _playlist(raw: Any) -> Optional[dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    title = _text(raw.get("title") or raw.get("name"), 200) or "Playlist"
    return {
        "title": title,
        "description": _text(raw.get("description") or raw.get("reason")) or None,
        "tracks": _tracks(raw.get("tracks") or raw.get("songs"), 50),
    }


def _artist(raw: Any) -> Optional[dict[str, Any]]:
    if isinstance(raw, str):
        name = _text(raw, 200)
        return {"name": name, "reason": None} if name else None
    if not isinstance(raw, dict):
        return None
    name = _text(raw.get("name") or raw.get("artist"), 200)
    if not name:
        return None
    return {
        "name": name,
        "reason": _text(raw.get("reason") or raw.get("why")) or None,
    }


def _song(raw: Any) -> Optional[dict[str, Any]]:
    if isinstance(raw, str):
        title = _text(raw, 200)
        return {"title": title, "artist": None, "reason": None} if title else None
    if not isinstance(raw, dict):
        return None
    track = _track(raw)
    if not track:
        return None
    return {
        **track,
        "reason": _text(raw.get("reason") or raw.get("why")) or None,
    }


def _collect(
    raw: Any,
    parse: Callable[[Any], Optional[dict[str, Any]]],
    limit: int,
    key: str,
    key_fn: Optional[Callable[[dict[str, Any]], Any]] = None,
) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        raw = [raw]
    if not raw:
        return []
    out: list[dict[str, Any]] = []
    seen: set[Any] = set()
    for item in raw:
        value = parse(item)
        if not value:
            continue
        marker = key_fn(value) if key_fn else (value.get(key) or "").lower()
        if marker in seen:
            continue
        seen.add(marker)
        out.append(value)
        if len(out) >= limit:
            break
    return out


def normalize_suggestions(data: dict[str, Any]) -> dict[str, Any]:
    """Coerce a model response into the documented suggestion shape."""
    raw_mix = data.get("mix")
    if not isinstance(raw_mix, dict):
        raw_mix = {"tracks": raw_mix if isinstance(raw_mix, list) else []}
    mix = {
        "title": _text(raw_mix.get("title") or raw_mix.get("name"), 200)
        or "Suggested mix",
        "description": _text(raw_mix.get("description") or raw_mix.get("reason"))
        or None,
        "tracks": _tracks(
            raw_mix.get("tracks") or raw_mix.get("songs") or raw_mix.get("mix"),
            30,
        ),
    }
    playlists = _collect(
        data.get("playlists") or data.get("playlist"),
        _playlist,
        6,
        "title",
        key_fn=lambda value: (
            (value.get("title") or "").lower(),
            tuple(
                (track.get("title") or "").lower()
                for track in value.get("tracks", [])
            ),
        ),
    )
    artists = _collect(
        data.get("artists") or data.get("artist"), _artist, 10, "name")
    songs = _collect(
        data.get("songs") or data.get("song"),
        _song,
        20,
        "title",
        key_fn=lambda value: (
            (value.get("title") or "").lower(),
            (value.get("artist") or "").lower(),
        ),
    )
    if not (mix["tracks"] or playlists or artists or songs):
        raise UpstreamError("OpenCode returned no usable suggestions")
    return {
        "mix": mix,
        "playlists": playlists,
        "artists": artists,
        "songs": songs,
    }


class OpenCodeClient:
    """Small async client around one local OpenCode server."""

    def __init__(
        self,
        base_url: Optional[str] = None,
        model: Optional[str] = None,
        password: Optional[str] = None,
        username: Optional[str] = None,
        timeout: Optional[int] = None,
    ):
        settings = get_settings()
        self.base_url = (base_url or settings.opencode_base_url).rstrip("/")
        self.model = (model or settings.opencode_model).strip()
        self.password = (
            password if password is not None
            else settings.opencode_server_password
        )
        self.username = (username or settings.opencode_server_username) or "opencode"
        self.timeout = timeout or settings.opencode_timeout_seconds

    def _headers(self) -> dict[str, str]:
        if not self.password:
            return {}
        token = base64.b64encode(
            f"{self.username}:{self.password}".encode()).decode()
        return {"Authorization": f"Basic {token}"}

    @staticmethod
    def _split_model(model: str) -> tuple[str, str]:
        provider, sep, name = model.partition("/")
        if not sep or not provider.strip() or not name.strip():
            raise FeatureUnavailable(
                "OPENCODE_MODEL must use the provider/model format, e.g. "
                "opencode/big-pickle"
            )
        return provider.strip(), name.strip()

    async def _resolve_model(self, client) -> tuple[str, str]:
        if self.model:
            return self._split_model(self.model)
        try:
            config = await client.config.get()
        except Exception as exc:
            raise FeatureUnavailable(
                "could not read the OpenCode server config to find its "
                "default model"
            ) from exc
        model = getattr(config, "model", None) or ""
        if not model.strip():
            raise FeatureUnavailable(
                "OpenCode server has no default model; set OPENCODE_MODEL or "
                "configure `model` on the server"
            )
        return self._split_model(model)

    async def _tool_ids(self, client) -> set[str]:
        names = set(_BASELINE_TOOL_IDS)
        try:
            ids = await client.get("/experimental/tool/ids", cast_to=list)
        except Exception as exc:
            raise FeatureUnavailable(
                "could not enumerate OpenCode tools; refusing to run with "
                "tools enabled"
            ) from exc
        if not isinstance(ids, list) or not ids:
            raise FeatureUnavailable(
                "OpenCode returned no tool ids; refusing to run with tools "
                "enabled"
            )
        for entry in ids:
            if isinstance(entry, str) and entry.strip():
                names.add(entry.strip())
            elif isinstance(entry, dict):
                value = entry.get("id") or entry.get("name")
                if isinstance(value, str) and value.strip():
                    names.add(value.strip())
        return names

    async def suggest(self, artist: str, song: str) -> dict[str, Any]:
        """Ask the local server for mixes, playlists, artists and songs."""
        sdk = _sdk()
        kwargs: dict[str, Any] = {
            "base_url": self.base_url,
            "timeout": float(self.timeout),
            "max_retries": 0,
        }
        headers = self._headers()
        if headers:
            kwargs["default_headers"] = headers
        try:
            async with sdk.AsyncOpencode(**kwargs) as client:
                session = await client.session.create()
                session_id = getattr(session, "id", None)
                try:
                    if not session_id:
                        raise UpstreamError(
                            "OpenCode did not return a session id")
                    provider_id, model_id = await self._resolve_model(client)
                    tools = {name: False for name in await self._tool_ids(client)}
                    response = await client.session.with_raw_response.chat(
                        session_id,
                        provider_id=provider_id,
                        model_id=model_id,
                        system=_SYSTEM_PROMPT,
                        tools=tools,
                        parts=[{
                            "type": "text",
                            "text": _user_prompt(artist, song),
                        }],
                    )
                    text = _assistant_text(await response.json())
                    if not text:
                        messages = await client.session.messages(session_id)
                        text = _assistant_text([_dump(item) for item in messages])
                    if not text:
                        raise UpstreamError("OpenCode returned no assistant text")
                    return normalize_suggestions(extract_json(text))
                finally:
                    if session_id:
                        try:
                            await client.session.delete(session_id)
                        except Exception:  # noqa: BLE001 - cleanup must never mask errors
                            pass
        except sdk.APITimeoutError as exc:
            raise UpstreamError(
                f"OpenCode did not answer within {self.timeout}s; try again"
            ) from exc
        except sdk.APIConnectionError as exc:
            raise FeatureUnavailable(
                f"OpenCode server is not reachable at {_safe_url(self.base_url)}"
            ) from exc
        except sdk.APIStatusError as exc:
            raise UpstreamError(
                f"OpenCode server returned HTTP {exc.status_code}"
            ) from exc
        except sdk.APIError as exc:
            raise UpstreamError(
                f"OpenCode request failed ({type(exc).__name__})"
            ) from exc
