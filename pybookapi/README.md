# pybookapi

Federated, async reading-content API for personal research. One normalized
`Work` model over books, audiobooks, comics and papers, with fan-out search,
deduplication, TTL caching and request coalescing.

Requires Python 3.12+.

> Personal/testing project. Some connectors point at unofficial or
> public-domain mirrors. You are responsible for how you use it.

## Quick start

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt

# dev server (auto-reload)
.venv/bin/uvicorn app.main:app --reload --port 8000

# production: multi-worker ASGI server
.venv/bin/granian --interface asgi app.main:app --host 0.0.0.0 --port 8000 --workers 4
```

OpenAPI docs: `http://localhost:8000/docs` · schema: `/openapi.json`.

A bundled web UI lives at `http://localhost:8000/ui/` (static HTML/CSS/JS in
`web/`, served by the same process, no build step). Use it for search, filters,
source status, and work details. Asset buttons go through
`/api/v1/download/{id}?index=N`, so downloads work without hotlink/CORS issues.

## Endpoints

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/v1/search?q=&category=&downloadable=&format=&limit=&offset=&sources=&kinds=&sort=&year_from=&year_to=&language=` | Federated search (`q` optional when `category` is set) |
| GET | `/api/v1/top?category=&downloadable=&format=&limit=&offset=&sources=&kinds=&year_from=&year_to=&language=` | Top / popular works across all sources |
| GET | `/api/v1/categories` | Curated browse categories |
| GET | `/api/v1/works/{source}:{id}` | Detail for one work |
| GET | `/api/v1/download/{source}:{id}?index=0` | Stream an asset (range-aware; `&inline=1` to display) |
| GET | `/api/v1/sources` | Connector list and kinds |
| GET | `/healthz` | Liveness + cache size |

- `limit` default `20`, max `50`; `offset` defaults `0`.
- `downloadable=true` filters out results without a downloadable file attachment (e.g. metadata-only or HTML-only entries); `format=epub,pdf` filters by asset format.
- `category` filters a search by subject/category or browses top works in that category when `q` is omitted.
- `sources` is a comma list, e.g. `gutendex,openlibrary`.
- `kinds` is a comma list: `book,audiobook,comics,paper,article,magazine`.
- `sort` is `relevance` (default, ranks by title/author match; ties keep
  source diversity) or `interleave` (pure round-robin). Every result carries a
  `score`.
- `year_from`/`year_to` filter by publication year; `language` matches a code
  or name prefix (`en`, `eng`, `english`).
- Identifier queries are detected and looked up directly: ISBN-10/13
  (Open Library, Google Books, Internet Archive), DOI (Crossref, OpenAlex),
  arXiv id, and numeric Project Gutenberg ids. The exact work is scored `1.0`.
- `download` resolves the work, picks `assets[index]`, blocks private/loopback
  URLs, forwards `Range`, and streams the upstream file with a filename and
  `Content-Disposition` (`inline=1` for HTML/TXT reading).
- Federated paging fetches up to `BOOKAPI_MAX_FETCH` (default 100) items per
  source, then interleaves, dedupes (by ISBN/DOI/arXiv/OLID and by
  title+author) and applies filters. `next_offset` is `null` on the last page.

Responses carry `X-Request-Id` and `X-Response-Time-ms`. Errors use:

```json
{"error": {"code": "unknown_source", "message": "...", "hint": "...", "status": 400}}
```

## Sources

| id | Kinds | Notes |
|---|---|---|
| `gutendex` | book | Project Gutenberg JSON (EPUB/MOBI/TXT/HTML + cover) |
| `openlibrary` | book | Metadata, covers, archive.org borrow links |
| `standardebooks` | book | OPDS feed, high-quality public-domain EPUB/AZW3 |
| `googlebooks` | book | Metadata, covers, preview links |
| `internetarchive` | book, audiobook, comics | Texts, magazines, audio |
| `opentextbooks` | book | Open Textbook Library (openly licensed textbooks) |
| `planetebooks` | book | Public-domain classics, EPUB/PDF/MOBI |
| `librivox` | audiobook | Public-domain MP3 + cover art |
| `mangadex` | comics | Manga metadata + cover art |
| `wikisource` | book | Public-domain texts via the MediaWiki API |
| `openalex` | paper | Scholarly works + OA PDFs |
| `crossref` | paper, book | DOI metadata for papers, chapters and books |
| `doaj` | paper | DOAJ open-access journal articles |
| `arxiv` | paper | Preprints, official Atom API |
| `libgen` | book, paper | **Disabled by default**; unofficial HTML mirror |

Enable LibGen with `BOOKAPI_ENABLE_LIBGEN=1`. Disable any source with
`BOOKAPI_DISABLE_SOURCES=gutendex,mangadex`.

## TTS voices (Kokoro ONNX + Caramel-2)

Text-to-speech lives under `/api/v1/tts` (`/speak`, `/voices`,
`/voices/{voice_id}`, `/voices/{voice_id}/preview`, `/health`, `/scripts/...`,
`/stream`, `/switch`, and the live WebSocket `/live`). Both engines share the
same `voice` field, so switching between them needs no client changes;
`/api/v1/tts/health` reports each one under `engines` and keeps `"engine":
"kokoro-onnx"` as the primary engine.

| Engine | Voice ids | Notes |
|---|---|---|
| `kokoro-onnx` | 54 Kokoro v1.0 voices (`af_heart`, `bm_george`, ...) | Default; fast on CPU, 9 languages, word timings |
| `caramel-2` | 12 expressive voices: `caramel_female`, `caramel_male`, plus `_happy`, `_excited`, `_thinking`, `_serious`, `_shout` (e.g. `caramel_female_excited`) | 1.1B model, English only, rendered at 48 kHz → resampled to 24 kHz, slower than Kokoro, loaded lazily on first `caramel_*` request |

Caramel-2 is a PyTorch CPU port vendored in `app/tts/caramel/` (Apache-2.0;
see `LICENSE` / `NOTICE`, weights at
`https://huggingface.co/naklecha/caramel-2`). Enable it with:

```bash
pip install -r requirements-caramel.txt
mkdir -p /tmp/pybookapi-tts/models/caramel
for f in config.json tokenizer.json model.safetensors vocoder.safetensors voices.safetensors; do
  curl -fsSL -L -o "/tmp/pybookapi-tts/models/caramel/$f" \
    "https://huggingface.co/naklecha/caramel-2/resolve/main/$f"
done
```

Without the dependencies or weights the service still starts and the Caramel
voices stay listed; the first request for one returns `503
tts_model_missing` while `/health` stays `ready: true` for Kokoro. Caramel
takes are cached under their own engine tag (they never collide with Kokoro
entries), a take longer than `6 s + 0.6 s per word` is treated as a runaway and
retried once with `seed + 1` at ≥10 steps, `speed != 1` uses ffmpeg `atempo`,
and a non-English `lang` for a `caramel_*` voice returns `400
invalid_tts_request`. The scheduled `pybook-tunnel` workflow caches the
Caramel weights and runs a cold preview as a smoke test.

| Env var | Default | Meaning |
|---|---|---|
| `BOOKAPI_TTS_ENABLED` | `1` | Mount the TTS service |
| `BOOKAPI_TTS_PRELOAD` | `0` | Load Kokoro at startup |
| `BOOKAPI_TTS_CARAMEL_ENABLED` | `1` | Include the Caramel-2 engine and its 12 voices |
| `BOOKAPI_TTS_CARAMEL_DIR` | `/tmp/pybookapi-tts/models/caramel` | Caramel-2 weights directory |
| `BOOKAPI_TTS_CARAMEL_THREADS` | `2` | torch threads for Caramel (2 benchmarked fastest on 4 vCPUs) |
| `BOOKAPI_TTS_CARAMEL_MAX_CONCURRENCY` | `1` | Parallel Caramel generations |
| `BOOKAPI_TTS_CARAMEL_STEPS` | `10` | Flow-matching steps (lower is faster but can hallucinate) |
| `BOOKAPI_TTS_CARAMEL_BEST_OF` | `1` | Candidates per line (4 = upstream default, ~4x slower) |
| `BOOKAPI_TTS_CARAMEL_SEED` | `697` | Base seed (runaway retries use `seed + 1`) |

## Performance

- Single shared `httpx.AsyncClient` with HTTP/2, connection pooling and
  keep-alive; no per-request client creation.
- Connector fan-out runs concurrently (`asyncio.gather`) with a per-source
  timeout (`BOOKAPI_SOURCE_TIMEOUT`, default 9s).
- TTL + LRU cache with in-flight coalescing: 20 identical concurrent requests
  trigger one upstream fetch.
- Failed sources are negatively cached (`BOOKAPI_FAILURE_TTL`, default 60s) so a
  blocked upstream is not retried on every request.
- Multi-worker via `granian`/`uvicorn --workers`; run `python -m app` to use
  `WEB_CONCURRENCY` (defaults to CPU count).
- Load test: `python scripts/bench.py --requests 2000 --concurrency 100`.

Measured on a 4-core runner, 4 granian workers, hot cache, full 14-source feed:

| Concurrency | Throughput | p50 | p95 |
|---|---|---|---|
| 10 | ~277 req/s | 28 ms | 73 ms |
| 20 | ~273 req/s | 66 ms | 130 ms |
| 50 | ~192 req/s | 168 ms | 755 ms |

A single hot-cache request is ~7 ms; a cold federated search is ~300-700 ms
depending on upstream latency.

## Configuration

| Env var | Default | Meaning |
|---|---|---|
| `BOOKAPI_USER_AGENT` | `pybookapi/1.0 ...` | Outbound UA |
| `BOOKAPI_TIMEOUT` | `8` | Total request timeout |
| `BOOKAPI_CONNECT_TIMEOUT` | `5` | Connect timeout |
| `BOOKAPI_SOURCE_TIMEOUT` | `9` | Per-source search/detail deadline |
| `BOOKAPI_MAX_CONNECTIONS` | `200` | Pool size |
| `BOOKAPI_MAX_KEEPALIVE` | `50` | Keep-alive pool |
| `BOOKAPI_SEARCH_TTL` | `300` | Search cache seconds |
| `BOOKAPI_DETAIL_TTL` | `3600` | Detail cache seconds |
| `BOOKAPI_FAILURE_TTL` | `60` | Negative cache for failed sources |
| `BOOKAPI_CACHE_MAX_ENTRIES` | `4096` | LRU size |
| `BOOKAPI_DEFAULT_LIMIT` | `20` | Default `limit` |
| `BOOKAPI_MAX_LIMIT` | `50` | Max `limit` |
| `BOOKAPI_MAX_FETCH` | `100` | Per-source federated fetch cap |
| `BOOKAPI_ENABLE_LIBGEN` | `0` | Enable LibGen connector |
| `BOOKAPI_DISABLE_SOURCES` | empty | Comma list of disabled source ids |
| `BOOKAPI_LIBGEN_MIRROR` | `libgen.li` | LibGen host |
| `BOOKAPI_GOOGLE_BOOKS_KEY` | empty | Optional Google Books API key (avoids shared-IP 429s) |
| `BOOKAPI_CONTACT_EMAIL` | empty | Sent to Crossref/OpenAlex polite pools and Wikimedia |

## Hosted tunnel and OpenAPI

The scheduled `pybook-tunnel` / `remote-t3` GitHub Actions start this service
on a runner and publish its current Cloudflare quick-tunnel URL to the
`pybook` slot. The TubeLens deployment fronts it at
`https://tubelens-neon.vercel.app/pybook/*`, so a single stable base URL works
across restarts:

- UI: `https://tubelens-neon.vercel.app/pybook/ui/`
- OpenAPI schema: `https://tubelens-neon.vercel.app/pybook/openapi.json`
- Swagger UI: `https://tubelens-neon.vercel.app/pybook/docs`
- Raw pointer: `https://tubelens-neon.vercel.app/api/v1/tunnel-url?name=pybook`

When nothing is published the `/pybook/*` route returns a typed
`503 pybook_unavailable` error.

## Architecture

```
app/
  main.py          FastAPI app, middleware, error envelope
  service.py       federated search, interleave, dedupe, detail
  registry.py      connector registry + enable/disable rules
  cache.py         async TTL/LRU cache with coalescing
  http.py          shared httpx client
  models.py        Work / Asset / SearchResponse
  connectors/      one adapter per source
  tts/             TTS service (Kokoro ONNX + Caramel-2 in tts/caramel/), router, cache
```

Add a source by subclassing `Connector` (`search`, optional `detail`) and
registering it in `app/registry.py`.

## Tests

```bash
.venv/bin/pytest -q
```

Tests use `httpx.MockTransport` and never hit the network.
