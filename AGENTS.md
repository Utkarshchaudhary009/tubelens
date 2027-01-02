<!-- BEGIN:nextjs-agent-rules -->

# This is NOT the Next.js you know

This version has breaking changes — APIs, conventions, and file structure may all differ from your training data. Read the relevant guide in `node_modules/next/dist/docs/` (resolved from this file's directory; in monorepos the `next` package may not be visible from the repo root) before writing any code. Heed deprecation notices.

This block is written and re-added by `next dev` — verify at `node_modules/next/dist/server/lib/generate-agent-files.js`. Removing it from a diff only re-creates the uncommitted change; committing it with your work keeps the tree clean.

<!-- END:nextjs-agent-rules -->

# TubeLens AGENTS.md

API-first YouTube data API: **Next.js App Router Route Handlers + youtubei.ts on Vercel, $0 spend**.

## Project map

- `src/app/api/v1/` — all endpoints (Route Handlers only, no pages per phase).
- `src/lib/youtube.ts` — youtubei.ts **singleton, `import "server-only"`**; never instantiate per request.
- `src/lib/{envelope,cache,errors}.ts` — shared envelope, cache headers, typed errors.
- `plans/PLAN.md` — **owner-only single source of truth** (10 phases, 37 endpoints); `plans/DX_PRINCIPLES.md` (envelope, cursor, error+hint); `plans/CACHING.md` (L0/L1/L2 ladder + TTLs).
- `docs/*.mdx` — **public developer docs** (Fumadocs/MDX); docs bot owns `docs/**`, never `plans/`.

## Commands

- `bun run lint` (`biome check`) — must pass.
- `bun run build` — must pass.
- `bun test` — must pass.
- `npx tsc --noEmit` — must pass.
- NEVER run a local dev server (`bun run dev`) for e2e. Real e2e happens only on the GitHub Action; the e2e bot starts the dev server on the PR and comments on the PR (see `AGENTS.E2E.md`).

## Code style rules

Simple over clever; small abstractions; no paid infra; `limit` default 20/max 50, `region` US, `lang` en; cursor pagination (`?cursor=&limit=`), opaque cursors, empty page = `data: []` + `next: null` (never 404); every response carries `X-Request-Id` (+ `meta.requestId`) and `X-RateLimit-*`; 429s include `Retry-After` + `code: rate_limited`.

## API route checklist (every route)

1. `export const runtime = "nodejs"` (Innertube needs Node, never edge).
2. Validate query/path with zod; failures → 400 `{ error: { code, message, hint, status } }`.
3. Upstream call wrapped in 8s fail-fast (`AbortSignal.timeout(8000)`).
4. Set `Cache-Control` per `plans/CACHING.md` TTL table; stale responses set `meta.cached: true` + `warnings[]`.
5. Success shape `{ data, page: { next }, meta, warnings }`; errors use code + one-sentence `hint`, never stack traces.

### Review checklist

Review MUST check: bugs, incorrect behavior, missing edge cases, reliability problems, overly complex implementation, incorrect error handling (bare 500s, missing hints), UX/DX inconsistencies (envelope, cursor, header drift), missing or inadequate tests, regressions. Fix genuine issues only — do not blindly apply review feedback; judge whether each finding is actually valid, keep the fix simple, then re-run validation gates.

## Remote compute (Colab/Kaggle)

- Return a working representative artifact fast. For media/rendering tasks start with `--help`, `--lint`/`--params`, one frame, or `--draft`/`--preview`; never launch an unmeasured full-resolution render or long job in a synchronous `colab exec` cell.
- Time one frame/step, multiply by total, keep synchronous cells under ~60s, and report the ETA or detach (background PID + log/status file + keepalive) anything longer. Full workflow: `.agents/skills/colab-operator/SKILL.md`; Kaggle: `.agents/skills/kaggle-cli/SKILL.md`.

| Rule | Enforced by |
|---|---|
| Fast representative artifact before full render | `.agents/skills/colab-operator/SKILL.md` (loaded for every Colab task); no repo code path intercepts arbitrary remote render commands |
| Measure one frame/step before long work; keep synchronous cells under ~60s | Same skill plus this rule; timing/ETA must be shown before launching anything projected >60s |

## Verification steps (no local e2e)

1. `bun run lint` + `npx tsc --noEmit` + `bun test` pass before PR/after genuine fixes.
2. `bun run build` passes before merge.
3. `openapi.json` lists the new endpoints and lints clean.
4. Route e2e is owned by the GitHub Action e2e bot on the PR/preview (see `AGENTS.E2E.md`) — do not substitute local dev-server curl.
