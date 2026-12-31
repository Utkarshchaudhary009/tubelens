# tubelens

API-first YouTube data API built with Next.js Route Handlers, `youtubei.js`, Drizzle ORM, Neon Postgres, Upstash Redis, Clerk, and OpenTelemetry.

Developer documentation lives in `docs/`.

## API surface

Routes live under `/api/v1` (`src/app/api/v1/`), with an OpenAPI schema endpoint at `/api/v1/openapi.json`:

- Videos (`videos/[id]`, `audio`, `captions`, `combined`, `comments`, `dearrow`, `dislikes`, `lyrics`, `radio`, `related`, `sponsors`, `transcript`)
- Channels (`channels/[id]`, `playlists`, `rss`, `shorts`, `streams`, `videos`)
- Playlists and mixes (`playlists/[id]`, `playlists/[id]/items`, `mixes/[id]`)
- Search and discovery (`search`, `search/suggestions`, `resolve`, `batch`, `hashtags/[tag]`, `feed/gaming`, `feed/live`, `feed/shorts`, `music/charts`, `music/search`, `artists/[id]`)
- Platform and admin (`health`, `me`, `quota`, `instances`, `decide`, `jev`, `thumbnails`, `tunnel-url`, `admin/keys`, `admin/users`)

Companion services also live in `afterlife/` (Python API with its own README) and `pybookapi/`.

## Stack

- Next.js 16 and React 19
- `youtubei.js` 18
- Drizzle ORM with `@neondatabase/serverless` (pooled runtime URL and direct migration URL)
- Upstash Redis for caching and rate limiting
- Clerk for authentication
- Vercel Blob for tunnel pointer storage
- `@vercel/otel` and `@opentelemetry/api` for optional Datadog OTLP tracing
- Biome for linting and formatting, Bun for runtime and tests

## Environment variables

Copy `.env.example` to `.env` and fill in values for your environment.

- `DATABASE_URL` (pooled Neon connection string for runtime queries)
- `DATABASE_DIRECT_URL` (direct Neon connection string for `bun run db:migrate`)
- `UPSTASH_REDIS_REST_URL` and `UPSTASH_REDIS_REST_TOKEN`
- `BLOB_READ_WRITE_TOKEN` and `TUNNEL_UPDATE_TOKEN` (for tunnel pointer endpoints)
- `DATADOG_API_KEY`, `DD_SITE`, `DD_SERVICE`, `DD_ENV`, `DD_VERSION`, and `OTEL_EXPORTER_OTLP_ENDPOINT` (optional tracing)

## Local development

```sh
bun install --frozen-lockfile
bun run db:migrate
bun run dev
```

## Checks

These match `.github/workflows/unit-test.yml`:

```sh
bun run lint
bunx tsc --noEmit
bun test
bun run build
```

Other scripts in `package.json`:

- `bun run format` formats files with Biome.
- `bun run db:generate` generates Drizzle migrations.
