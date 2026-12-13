# Antra API

A robust, typed FastAPI service wrapping the [Antra](https://github.com/anandprtp/antra)
engine. It exposes metadata, artwork, lyrics, playlist, audio-analysis and local
library-maintenance features as endpoints for "mission" consumers, with async
jobs and SSE progress for long operations.

> **Audio downloads:** the /api/v1/track/download route delegates downloads
> to Antra. It requests m4a (AAC) by default to balance quality and file size;
> clients can override the output using the format query parameter.

## Quick start

```bash
cd backend/antra-api
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt

# Point at the Antra engine checkout (the folder containing `antra/`)
export ANTRA_ENGINE_PATH=/path/to/antra
export ANTRA_LIBRARY_ROOT=~/Music
export ANTRA_ALLOW_WRITES=0          # keep destructive ops off by default

# Optional: run the local OpenCode server used by /api/v1/suggest.
npm install --global opencode-ai@1.19.6
opencode serve --hostname 127.0.0.1 --port 4096 &

uvicorn app.main:app --host 0.0.0.0 --port 8080 --reload
```

OpenAPI docs: <http://localhost:8080/docs> · health: <http://localhost:8080/health>

Run the tests (offline, engine monkeypatched):

```bash
pip install pytest httpx
ANTRA_ENGINE_PATH=/path/to/antra python -m pytest -q
```

## Configuration (environment)

| Variable | Default | Meaning |
|---|---|---|
| `ANTRA_ENGINE_PATH` | `/tmp/antra` | Checkout containing the `antra` package |
| `ANTRA_LIBRARY_ROOT` | `~/Music` | Writable root; file/library paths are confined to it |
| `ANTRA_ALLOW_WRITES` | `0` | Enables dedupe/cleanup/tag/save-path operations |
| `ANTRA_API_CORS_ORIGINS` | `*` | Comma-separated allowed origins |
| `ANTRA_API_RATE_LIMIT` | `120` | Requests per minute per client IP |
| `ANTRA_API_MAX_ARTWORK_BYTES` | `8388608` | Max proxied artwork payload |
| `ANTRA_API_REQUEST_TIMEOUT` | `60` | Upstream HTTP timeout (seconds) |
| `ANTRA_API_ARTWORK_HOSTS` | image CDNs | Comma-separated SSRF allowlist |
| `OLLAMA_BASE_URL` | `http://127.0.0.1:11434/v1` | Ollama OpenAI-compatible API base URL; must be reachable from Afterlife |
| `OLLAMA_API_KEY` | `ollama` (fallback) | Optional API key for a protected Ollama-compatible endpoint |
| `OLLAMA_MODEL` | `qwen3.5:0.8b-mlx` | Ollama model tag |
| `OLLAMA_TIMEOUT` | `120` | Maximum model request duration in seconds |
| `OPENCODE_BASE_URL` | `http://127.0.0.1:4096` | Legacy local `opencode serve` base URL (GET compatibility route) |
| `OPENCODE_MODEL` | server default | Optional `provider/model` override |
| `OPENCODE_SERVER_USERNAME` | `opencode` | Basic-auth user for `opencode serve` |
| `OPENCODE_SERVER_PASSWORD` | empty | Basic-auth password for `opencode serve` |
| `OPENCODE_TIMEOUT` | `90` | Suggestion timeout (seconds) |

The engine reads its own credentials (`SPOTIFY_*`, `sp_dc` cookie, mirror
manifest, etc.) as usual; the API never returns secrets. The OpenCode server
owns model/provider credentials and uses its default model unless
`OPENCODE_MODEL` pins one.

## Endpoints

All routes are under `/api/v1` unless noted. Every response carries an
`X-Request-ID`; errors use a stable envelope:

```json
{"error": {"code": "bad_request", "message": "...", "details": null}, "request_id": "..."}
```

### System
| Method | Path | Description |
|---|---|---|
| GET | `/health` (root) | Liveness + engine/feature availability |
| GET | `/api/v1/system/health` | Same health payload |
| GET | `/api/v1/system/status` | Per-feature engine status |
| GET | `/api/v1/system/config` | Non-secret runtime config |

### Catalog
| Method | Path | Description |
|---|---|---|
| GET | `/api/v1/search?q=&kind=song\|album\|artist&source=apple\|spotify&limit=` | Catalogue search |
| GET | `/api/v1/artists/search?q=&source=` | Artist search |
| GET | `/api/v1/discography?artist_url=` | Full artist discography |
| GET | `/api/v1/discovery?source=&storefront=&genre_id=&genre_name=` | Charts / home feed |
| GET | `/api/v1/discovery/genres?source=&storefront=` | Genre facets |

### Metadata & artwork
| Method | Path | Description |
|---|---|---|
| GET | `/api/v1/track/metadata?url=&fetch_lyrics=&enrich_album_data=` | Resolve a track/album/playlist link to tracks |
| GET | `/api/v1/track/download?url=&format=m4a&stream=false` | Download the first resolved track; defaults to M4A/AAC |
| GET | `/api/v1/track/download?url=&format=m4a&stream=true` | Opt-in: relay the source's native stream (no local download/transcode/tag); much lower TTFB, tags limited to what the source provides |
| GET | `/api/v1/artwork?url=&size=` | Proxied, size-selectable cover art |
| GET | `/api/v1/availability?url=` | Album region/label availability |

The download route accepts these Antra output formats: source, flac, alac,
m4a, aac, mp3, lossless-16, lossless-24, alac-16, and alac-24. Antra may
preserve an already-lossy source rather than re-encode it, so requesting m4a
does not guarantee that every input is re-encoded to 256 kbps.

With `stream=true` the route resolves the first track, then relays the mirror's
native `/api/stream/{id}` body straight to the caller instead of downloading,
transcoding and tagging it first. This only applies when the resolved source can
serve the requested format without a local transcode (Apple ALAC/AAC, Qobuz
FLAC, Tidal FLAC/AAC). Encrypted sources (Deezer), unsupported formats and any
upstream error fall back to the normal download path. Raw relays keep only the
tags the source already contains, so cover art/lyrics that Antra would embed are
not added.

### Files (confined to `ANTRA_LIBRARY_ROOT`)
| Method | Path | Description |
|---|---|---|
| POST | `/api/v1/files/inspect` | Read tags / embedded art / sidecars |
| POST | `/api/v1/files/analyze` | Inspection + loudness + spectrogram PNG (base64) |
| POST | `/api/v1/files/lyrics` | Synced (LRC) + plain lyrics for a track |
| POST | `/api/v1/files/tag` | Write tags to an existing file (needs writes) |

### Library maintenance
| Method | Path | Description |
|---|---|---|
| GET | `/api/v1/library/duplicates/albums` | Duplicate album folders |
| GET | `/api/v1/library/duplicates/songs` | Duplicate songs |
| GET | `/api/v1/library/cleanup/candidates` | Reclaimable cache/temp files |
| POST | `/api/v1/library/dedupe/albums` | Async dedupe (dry-run by default) |
| POST | `/api/v1/library/dedupe/songs` | Async dedupe |
| POST | `/api/v1/library/cleanup` | Async cleanup |

### Playlists
| Method | Path | Description |
|---|---|---|
| GET | `/api/v1/playlists/formats` | Supported export formats |
| POST | `/api/v1/playlists/export` | Export to file download or `save_path` |
| POST | `/api/v1/playlists/import` | Import an Antra JSON playlist payload (multipart) |

### AI music suggestions

| Method | Path | Description |
|---|---|---|
| POST | `/api/v1/suggest` | Interpret one natural-language string and return an AI-curated song list or mix |

Request body is one raw JSON string (no profile object or extra parameters):

```json
"Make me a dreamy late-night mix with Radiohead, Beach House and similar artists"
```

The AI chooses `mode: "songs"` for a recommendation list or `mode: "mix"`
for a sequenced playlist-style mix. The response includes a title, description,
track reasons, and catalogue enrichment:

```json
{
  "input": "...",
  "mode": "mix",
  "title": "After Hours, Slowly",
  "description": "...",
  "count": 16,
  "tracks": [
    {
      "title": "Example Track",
      "artist": "Example Artist",
      "reason": "Fits the hazy, slow-building mood.",
      "catalog_verified": true,
      "catalog": {
        "title": "Example Track",
        "artist": "Example Artist",
        "album": "...",
        "duration_ms": 240000,
        "artwork_url": "...",
        "url": "...",
        "catalog_id": "...",
        "source": "apple"
      }
    }
  ],
  "catalog_candidates": 20,
  "catalog_matches": 12
}
```

Before calling the model, Afterlife searches the Apple and Spotify catalogues
in parallel using the supplied text and passes up to 20 real catalogue
candidates as context. AI-selected tracks are matched back to that data; the
`catalog_verified` flag is true only for an exact normalized title + artist
match. A track without a match can still be a useful model suggestion, but
clients should resolve it through `/api/v1/search` before playback. Catalogue
lookup is best-effort, so suggestions still work when Antra's catalogue engine
is unavailable.

The implementation uses Vercel's AI SDK for Python with its OpenAI-compatible
provider adapter pointed at Ollama's `/v1` API. The default model is
`qwen3.5:0.8b-mlx`; override it with `OLLAMA_MODEL`. The Ollama server must be
reachable from the Afterlife host. The `-mlx` model variant is an MLX build,
so run it on a compatible Apple Silicon Ollama host and set `OLLAMA_BASE_URL`
to that host when Afterlife runs elsewhere (for example, in the GitHub Actions
tunnel runner). Do not expose an unauthenticated Ollama port to the public
internet. The Vercel AI SDK for Python currently offers an OpenAI-compatible
adapter rather than a dedicated native Ollama provider; this service uses that
adapter against Ollama's compatible `/v1` endpoint. The separate TypeScript
community Ollama provider is not used by this Python FastAPI service. The
previous GET `/api/v1/suggest?artist=&song=` route remains hidden from the new
OpenAPI schema for backwards compatibility and still uses local OpenCode.

### Jobs
Long tasks return `202 Accepted`:

```json
{"job_id": "...", "status": "queued", "poll_url": "/api/v1/jobs/<id>", "events_url": "/api/v1/jobs/<id>/events"}
```

| Method | Path | Description |
|---|---|---|
| GET | `/api/v1/jobs` | Recent jobs |
| GET | `/api/v1/jobs/{id}` | Job status + result |
| GET | `/api/v1/jobs/{id}/events` | Server-Sent Events progress stream |

## Design

- `app/engine.py` — lazy, defensive adapter; no engine import at boot, so the API
  runs and reports per-feature availability even on a bare host.
- `app/errors.py` + global handlers — every failure is a typed JSON envelope.
- `app/deps.py` — sliding-window rate limiting and path confinement (SSRF/zipslip
  style guards for artwork and local paths).
- `app/jobs.py` — bounded in-process thread pool; swap for Redis behind the same
  interface for multi-replica deployments.
- `app/opencode.py` — async client for a local `opencode serve`; disables tools,
  resolves the server's default model, and normalizes model JSON defensively.
- Pydantic models in `app/models.py` generate a complete OpenAPI schema.
