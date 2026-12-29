import { type NextRequest, NextResponse } from "next/server";
import { baseHeaders, CACHE_CONTROL, getRequestId } from "@/lib/envelope";

export const runtime = "nodejs";

// OpenAPI 3.1 full spec for Phase 10: documents all 40 shipped endpoints.
// Exported as a pure builder so tests can validate it without HTTP.
export function buildOpenApiDocument() {
  const envelopeRef = "#/components/schemas/Envelope";
  const errorRef = "#/components/schemas/ErrorBody";
  const channelIdParam = {
    name: "id",
    in: "path",
    required: true,
    schema: { type: "string" },
    description:
      "UC channel id (e.g. UC_x5XG1OV2P6uZZ5FSM9Ttw) or @handle (e.g. @veritasium).",
  };
  const playlistIdParam = {
    name: "id",
    in: "path",
    required: true,
    schema: { type: "string", pattern: "^[A-Za-z0-9_-]{2,64}$" },
    description: "Playlist id (e.g. PLplXQ2cg9B_qrCVd1J_iId5SvP8Kf_BfS).",
  };
  const limitParam = {
    name: "limit",
    in: "query",
    schema: { type: "integer", minimum: 1, maximum: 50, default: 20 },
  };
  const cursorParam = {
    name: "cursor",
    in: "query",
    schema: { type: "string" },
  };
  const regionParam = {
    name: "region",
    in: "query",
    schema: { type: "string", default: "US" },
  };
  const langParam = {
    name: "lang",
    in: "query",
    schema: { type: "string", default: "en" },
  };
  const rateLimitedResponse = {
    description:
      "rate_limited; retry after the Retry-After seconds. X-RateLimit-* headers are present on every response.",
    content: { "application/json": { schema: { $ref: errorRef } } },
  };
  const degradedResponse = {
    description:
      "upstream_degraded; YouTube Innertube call failed. Retry shortly.",
    content: { "application/json": { schema: { $ref: errorRef } } },
  };
  const timeoutResponse = {
    description: "upstream_timeout; the 8s fail-fast fired. Retry shortly.",
    content: { "application/json": { schema: { $ref: errorRef } } },
  };
  return {
    openapi: "3.1.0",
    info: {
      title: "TubeLens API",
      // Single service version: keep in sync with /health data.version and
      // package.json (0.1.0 until the v1 API is declared stable).
      version: "0.1.0",
      description:
        "API-first YouTube data API. Phase 10 ships utils and polish (channel RSS feeds for readers and webhooks, seed-to-mix id lookup with item reads via playlists, a pure thumbnail URL resolver, peer instance status for failover-aware clients, single-round-trip batch reads with per-item error isolation, and the monthly quota allowance balance — plus this full spec), Phase 9 ships flag-gated audio-first endpoints (signed-URL + Range-gateway audio proxy, autoplay radio continuation with >= 25 deduped tracks, and timed/plain lyrics), plus Phase 8 community-enriched data (SponsorBlock skip segments, ReturnYouTubeDislike stats, DeArrow crowd-sourced titles/thumbnails, and one combined call composing detail with all three layers, each degrading independently), plus Phase 7 explore verticals (Shorts discovery, cross-channel live discovery with viewer counts/scheduled times, and the gaming hub), plus Phase 6 music-native search (typed song vs album vs artist), charts snapshots, and artist profiles with top releases, plus Phase 5 playlist reads (metadata plus first items page, paginated items, and a channel's curated playlists), Phase 4 channel profiles, uploads, Shorts shelves, and live/upcoming/past streams, Phase 3 discovery (search autocomplete suggestions, hashtag feeds), Phase 2 watch essentials (related rail, comments, captions, transcript) and Phase 1 health, search, video details, URL resolving, and this spec.",
    },
    servers: [{ url: "https://tubelens-neon.vercel.app/api/v1" }],
    paths: {
      "/health": {
        get: {
          operationId: "getHealth",
          summary: "Liveness + YouTube session status",
          responses: {
            200: {
              description:
                "Service is alive; session may be ready or degraded.",
              content: {
                "application/json": { schema: { $ref: envelopeRef } },
              },
            },
          },
        },
      },
      "/search": {
        get: {
          operationId: "search",
          summary: "Unified search across videos, channels, and playlists",
          parameters: [
            {
              name: "q",
              in: "query",
              required: true,
              schema: { type: "string", minLength: 1 },
            },
            {
              name: "type",
              in: "query",
              schema: {
                type: "string",
                enum: ["video", "channel", "playlist", "all"],
                default: "all",
              },
            },
            {
              name: "limit",
              in: "query",
              schema: { type: "integer", minimum: 1, maximum: 50, default: 20 },
            },
            { name: "cursor", in: "query", schema: { type: "string" } },
            {
              name: "region",
              in: "query",
              schema: { type: "string", default: "US" },
              description:
                "Echo-only: the upstream session is fixed to US/en by the zero-cost shared-session design (single shared session), so region only affects meta and CDN cache variance.",
            },
            {
              name: "lang",
              in: "query",
              schema: { type: "string", default: "en" },
              description:
                "Echo-only: the upstream session is fixed to US/en by the zero-cost shared-session design (single shared session), so lang only affects meta and CDN cache variance.",
            },
          ],
          responses: {
            200: {
              description:
                "Paged search results. meta.cached reflects the origin L0 only — CDN L1 hits replay the stored JSON verbatim (including its meta).",
              content: {
                "application/json": { schema: { $ref: envelopeRef } },
              },
            },
            400: {
              description: "missing_query, invalid_type, or invalid_limit.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            429: {
              description:
                "rate_limited; retry after the Retry-After seconds. X-RateLimit-* headers are present on every response.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            502: {
              description:
                "upstream_degraded; YouTube Innertube call failed. Retry shortly.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            504: {
              description:
                "upstream_timeout; the 8s fail-fast fired. Retry shortly.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
          },
        },
      },
      "/videos/{id}": {
        get: {
          operationId: "getVideo",
          summary: "Canonical video detail and metadata",
          parameters: [
            {
              name: "id",
              in: "path",
              required: true,
              schema: { type: "string" },
            },
            {
              name: "region",
              in: "query",
              schema: { type: "string", default: "US" },
            },
            {
              name: "lang",
              in: "query",
              schema: { type: "string", default: "en" },
            },
          ],
          responses: {
            200: {
              description: "Video metadata.",
              content: {
                "application/json": { schema: { $ref: envelopeRef } },
              },
            },
            400: {
              description: "invalid_video_id.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            404: {
              description: "video_not_found.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            429: {
              description:
                "rate_limited; retry after the Retry-After seconds. X-RateLimit-* headers are present on every response.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            502: {
              description:
                "upstream_degraded; YouTube Innertube call failed (e.g. bot-guard). Retry shortly.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            504: {
              description:
                "upstream_timeout; the 8s fail-fast fired. Retry shortly.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
          },
        },
      },
      "/videos/{id}/related": {
        get: {
          operationId: "getRelated",
          summary: "Up-next / related videos rail",
          parameters: [
            {
              name: "id",
              in: "path",
              required: true,
              schema: { type: "string" },
            },
            {
              name: "limit",
              in: "query",
              schema: { type: "integer", minimum: 1, maximum: 50, default: 20 },
            },
            { name: "cursor", in: "query", schema: { type: "string" } },
            {
              name: "region",
              in: "query",
              schema: { type: "string", default: "US" },
            },
            {
              name: "lang",
              in: "query",
              schema: { type: "string", default: "en" },
            },
          ],
          responses: {
            200: {
              description: "Paged related videos.",
              content: {
                "application/json": { schema: { $ref: envelopeRef } },
              },
            },
            400: {
              description: "invalid_video_id or invalid_limit.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            404: {
              description: "video_not_found.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            429: {
              description:
                "rate_limited; retry after the Retry-After seconds. X-RateLimit-* headers are present on every response.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            502: {
              description:
                "upstream_degraded; YouTube Innertube call failed. Retry shortly.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            504: {
              description:
                "upstream_timeout; the 8s fail-fast fired. Retry shortly.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
          },
        },
      },
      "/videos/{id}/comments": {
        get: {
          operationId: "getComments",
          summary: "Top-level comments with continuation pagination",
          parameters: [
            {
              name: "id",
              in: "path",
              required: true,
              schema: { type: "string" },
            },
            {
              name: "limit",
              in: "query",
              schema: { type: "integer", minimum: 1, maximum: 50, default: 20 },
            },
            { name: "cursor", in: "query", schema: { type: "string" } },
            {
              name: "region",
              in: "query",
              schema: { type: "string", default: "US" },
            },
            {
              name: "lang",
              in: "query",
              schema: { type: "string", default: "en" },
            },
          ],
          responses: {
            200: {
              description: "Paged top-level comments.",
              content: {
                "application/json": { schema: { $ref: envelopeRef } },
              },
            },
            400: {
              description: "invalid_video_id or invalid_limit.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            404: {
              description:
                "comments_disabled or video_not_found; hide the comments panel when disabled.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            429: {
              description:
                "rate_limited; retry after the Retry-After seconds. X-RateLimit-* headers are present on every response.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            502: {
              description:
                "upstream_degraded; YouTube Innertube call failed. Retry shortly.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            504: {
              description:
                "upstream_timeout; the 8s fail-fast fired. Retry shortly.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
          },
        },
      },
      "/videos/{id}/captions": {
        get: {
          operationId: "getCaptions",
          summary: "List available caption tracks and languages",
          parameters: [
            {
              name: "id",
              in: "path",
              required: true,
              schema: { type: "string" },
            },
            {
              name: "region",
              in: "query",
              schema: { type: "string", default: "US" },
            },
            {
              name: "lang",
              in: "query",
              schema: { type: "string", default: "en" },
            },
          ],
          responses: {
            200: {
              description: "Caption track list.",
              content: {
                "application/json": { schema: { $ref: envelopeRef } },
              },
            },
            400: {
              description: "invalid_video_id.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            404: {
              description: "captions_disabled or video_not_found.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            429: {
              description:
                "rate_limited; retry after the Retry-After seconds. X-RateLimit-* headers are present on every response.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            502: {
              description:
                "upstream_degraded; YouTube Innertube call failed. Retry shortly.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            504: {
              description:
                "upstream_timeout; the 8s fail-fast fired. Retry shortly.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
          },
        },
      },
      "/videos/{id}/transcript": {
        get: {
          operationId: "getTranscript",
          summary: "Timed transcript text for reading and search",
          parameters: [
            {
              name: "id",
              in: "path",
              required: true,
              schema: { type: "string" },
            },
            {
              name: "region",
              in: "query",
              schema: { type: "string", default: "US" },
            },
            {
              name: "lang",
              in: "query",
              schema: { type: "string", default: "en" },
            },
          ],
          responses: {
            200: {
              description: "Timed transcript segments.",
              content: {
                "application/json": { schema: { $ref: envelopeRef } },
              },
            },
            400: {
              description: "invalid_video_id.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            404: {
              description: "transcript_unavailable or video_not_found.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            429: {
              description:
                "rate_limited; retry after the Retry-After seconds. X-RateLimit-* headers are present on every response.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            502: {
              description:
                "upstream_degraded; YouTube Innertube call failed. Retry shortly.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            504: {
              description:
                "upstream_timeout; the 8s fail-fast fired. Retry shortly.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
          },
        },
      },
      "/videos/{id}/sponsors": {
        get: {
          operationId: "getSponsors",
          summary: "SponsorBlock crowd-sourced skip segments",
          parameters: [
            {
              name: "id",
              in: "path",
              required: true,
              schema: { type: "string" },
            },
            {
              name: "region",
              in: "query",
              schema: { type: "string", default: "US" },
            },
            {
              name: "lang",
              in: "query",
              schema: { type: "string", default: "en" },
            },
          ],
          responses: {
            200: {
              description:
                "Skip segments as [{ start, end, category }]. A video with no submitted segments yields data:[] rather than 404.",
              content: {
                "application/json": { schema: { $ref: envelopeRef } },
              },
            },
            400: {
              description: "invalid_video_id.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            429: rateLimitedResponse,
            502: degradedResponse,
            504: timeoutResponse,
          },
        },
      },
      "/videos/{id}/dislikes": {
        get: {
          operationId: "getDislikes",
          summary: "ReturnYouTubeDislike estimated dislike stats",
          parameters: [
            {
              name: "id",
              in: "path",
              required: true,
              schema: { type: "string" },
            },
            {
              name: "region",
              in: "query",
              schema: { type: "string", default: "US" },
            },
            {
              name: "lang",
              in: "query",
              schema: { type: "string", default: "en" },
            },
          ],
          responses: {
            200: {
              description:
                "Estimated likes/dislikes/rating/viewCount, or data:null with a dislikes_unavailable warning when no crowd stats exist.",
              content: {
                "application/json": { schema: { $ref: envelopeRef } },
              },
            },
            400: {
              description: "invalid_video_id.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            429: rateLimitedResponse,
            502: degradedResponse,
            504: timeoutResponse,
          },
        },
      },
      "/videos/{id}/dearrow": {
        get: {
          operationId: "getDeArrow",
          summary: "DeArrow crowd-sourced titles and thumbnails",
          parameters: [
            {
              name: "id",
              in: "path",
              required: true,
              schema: { type: "string" },
            },
            {
              name: "region",
              in: "query",
              schema: { type: "string", default: "US" },
            },
            {
              name: "lang",
              in: "query",
              schema: { type: "string", default: "en" },
            },
          ],
          responses: {
            200: {
              description:
                "Top-voted crowd title plus thumbnail candidates, or data:null with a dearrow_unavailable warning when no crowd entry exists.",
              content: {
                "application/json": { schema: { $ref: envelopeRef } },
              },
            },
            400: {
              description: "invalid_video_id.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            429: rateLimitedResponse,
            502: degradedResponse,
            504: timeoutResponse,
          },
        },
      },
      "/videos/{id}/combined": {
        get: {
          operationId: "getCombinedVideo",
          summary: "Composed video detail plus all crowd layers",
          parameters: [
            {
              name: "id",
              in: "path",
              required: true,
              schema: { type: "string" },
            },
            {
              name: "region",
              in: "query",
              schema: { type: "string", default: "US" },
            },
            {
              name: "lang",
              in: "query",
              schema: { type: "string", default: "en" },
            },
          ],
          responses: {
            200: {
              description:
                "Composed { video, sponsors, dislikes, dearrow }. Each crowd part degrades independently to null/[] with a warnings entry; still HTTP 200 — except a nonexistent video id, which returns 404 video_not_found like /videos/{id}.",
              content: {
                "application/json": { schema: { $ref: envelopeRef } },
              },
            },
            400: {
              description: "invalid_video_id.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            404: {
              description: "video_not_found.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
          },
        },
      },
      "/videos/{id}/audio": {
        get: {
          operationId: "getAudio",
          summary: "Signed audio URL or proxied audio bytes (flag-gated)",
          description:
            "Flag-gated by TUBELENS_AUDIO_ENABLED (default off): when disabled answers 403 audio_disabled. Without token params returns a same-origin signed expiring URL (raw upstream URLs are never exposed); with valid token+exp params proxies audio bytes with Range support (206 partial content). Blocked/takedown videos answer 410 and are never re-served.",
          parameters: [
            {
              name: "id",
              in: "path",
              required: true,
              schema: { type: "string" },
            },
            {
              name: "token",
              in: "query",
              schema: { type: "string" },
              description:
                "HMAC token from the signed-URL mode; when present the route proxies bytes instead of JSON.",
            },
            {
              name: "exp",
              in: "query",
              schema: { type: "string" },
              description: "Unix-seconds expiry minted with the token.",
            },
            {
              name: "region",
              in: "query",
              schema: { type: "string", default: "US" },
            },
            {
              name: "lang",
              in: "query",
              schema: { type: "string", default: "en" },
            },
          ],
          responses: {
            200: {
              description:
                "Signed URL JSON ({ url, expiresAt, mimeType, ... }) or audio bytes (Range requests yield 206 with Content-Range + Accept-Ranges). Bytes responses are private, no-store.",
              content: {
                "application/json": { schema: { $ref: envelopeRef } },
                "audio/webm": {
                  schema: { type: "string", format: "binary" },
                },
                "audio/mp4": {
                  schema: { type: "string", format: "binary" },
                },
              },
            },
            206: {
              description:
                "Partial audio bytes for a satisfiable Range request.",
            },
            400: {
              description: "invalid_video_id.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            403: {
              description:
                "audio_disabled (flag off) or audio_invalid_token (bad/expired token).",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            410: {
              description:
                "audio_blocked or audio_unavailable; never re-served afterwards.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            416: {
              description:
                "invalid_range; the Range start is past the stream length.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            503: {
              description:
                "audio_not_configured; the flag is on but TUBELENS_AUDIO_SECRET is unset.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            429: rateLimitedResponse,
            502: degradedResponse,
            504: timeoutResponse,
          },
        },
      },
      "/videos/{id}/radio": {
        get: {
          operationId: "getRadio",
          summary: "Autoplay radio continuation queue (flag-gated)",
          description:
            "Flag-gated by TUBELENS_AUDIO_ENABLED (default off): when disabled answers 403 audio_disabled. Automix up-next first, watch-next continuation chain as fallback, related rail as shortfall fill; >= 25 deduped tracks with no repeats in the first 10.",
          parameters: [
            {
              name: "id",
              in: "path",
              required: true,
              schema: { type: "string" },
            },
            limitParam,
            cursorParam,
            regionParam,
            langParam,
          ],
          responses: {
            200: {
              description:
                "Paged radio tracks. A shortfall below 25 tracks returns what exists with next:null plus a radio_shortfall warning.",
              content: {
                "application/json": { schema: { $ref: envelopeRef } },
              },
            },
            400: {
              description: "invalid_video_id or invalid_limit.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            403: {
              description: "audio_disabled (flag off).",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            404: {
              description: "radio_unavailable or video_not_found.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            429: rateLimitedResponse,
            502: degradedResponse,
            504: timeoutResponse,
          },
        },
      },
      "/videos/{id}/lyrics": {
        get: {
          operationId: "getLyrics",
          summary: "Song lyrics where available (flag-gated)",
          description:
            "Flag-gated by TUBELENS_AUDIO_ENABLED (default off): when disabled answers 403 audio_disabled. Timed lines when the source provides them, otherwise plain text ({ lines, text }).",
          parameters: [
            {
              name: "id",
              in: "path",
              required: true,
              schema: { type: "string" },
            },
            regionParam,
            langParam,
          ],
          responses: {
            200: {
              description:
                "Lyrics as { lines, text }; lines is null for plain-text lyrics.",
              content: {
                "application/json": { schema: { $ref: envelopeRef } },
              },
            },
            400: {
              description: "invalid_video_id.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            403: {
              description: "audio_disabled (flag off).",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            404: {
              description:
                "lyrics_unavailable; fall back to /videos/{id}/transcript.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            429: rateLimitedResponse,
            502: degradedResponse,
            504: timeoutResponse,
          },
        },
      },
      "/search/suggestions": {
        get: {
          operationId: "getSearchSuggestions",
          summary: "Autocomplete suggestions for a partial query",
          parameters: [
            {
              name: "q",
              in: "query",
              required: true,
              schema: { type: "string", minLength: 1 },
            },
            {
              name: "limit",
              in: "query",
              schema: { type: "integer", minimum: 1, maximum: 50, default: 20 },
            },
            {
              name: "region",
              in: "query",
              schema: { type: "string", default: "US" },
              description:
                "Echo-only: the upstream session is fixed to US/en by the zero-cost shared-session design (single shared session), so region only affects meta and CDN cache variance.",
            },
            {
              name: "lang",
              in: "query",
              schema: { type: "string", default: "en" },
              description:
                "Echo-only: the upstream session is fixed to US/en by the zero-cost shared-session design (single shared session), so lang only affects meta and CDN cache variance.",
            },
          ],
          responses: {
            200: {
              description:
                "Suggestion strings. meta.cached reflects the origin L0 only — CDN L1 hits replay the stored JSON verbatim (including its meta).",
              content: {
                "application/json": { schema: { $ref: envelopeRef } },
              },
            },
            400: {
              description: "missing_query or invalid_limit.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            429: {
              description:
                "rate_limited; retry after the Retry-After seconds. X-RateLimit-* headers are present on every response.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            502: {
              description:
                "upstream_degraded; YouTube Innertube call failed. Retry shortly.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            504: {
              description:
                "upstream_timeout; the 8s fail-fast fired. Retry shortly.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
          },
        },
      },
      "/hashtags/{tag}": {
        get: {
          operationId: "getHashtagFeed",
          summary: "Video feed for a hashtag",
          parameters: [
            {
              name: "tag",
              in: "path",
              required: true,
              schema: {
                type: "string",
                pattern: "^[\\p{L}\\p{M}\\p{N}_-]{1,64}$",
                minLength: 1,
                maxLength: 65,
              },
              description:
                "Hashtag without the leading #, e.g. lofi. One leading # is also accepted (stripped server-side before validation, hence maxLength 65); charset is unicode letters/marks/numbers, underscore, and hyphen.",
            },
            {
              name: "limit",
              in: "query",
              schema: { type: "integer", minimum: 1, maximum: 50, default: 20 },
            },
            { name: "cursor", in: "query", schema: { type: "string" } },
            {
              name: "region",
              in: "query",
              schema: { type: "string", default: "US" },
              description:
                "Echo-only: the upstream session is fixed to US/en by the zero-cost shared-session design (single shared session), so region only affects meta and CDN cache variance.",
            },
            {
              name: "lang",
              in: "query",
              schema: { type: "string", default: "en" },
              description:
                "Echo-only: the upstream session is fixed to US/en by the zero-cost shared-session design (single shared session), so lang only affects meta and CDN cache variance.",
            },
          ],
          responses: {
            200: {
              description:
                "Paged hashtag videos. meta.cached reflects the origin L0 only — CDN L1 hits replay the stored JSON verbatim (including its meta).",
              content: {
                "application/json": { schema: { $ref: envelopeRef } },
              },
            },
            400: {
              description: "invalid_hashtag or invalid_limit.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            404: {
              description: "hashtag_not_found.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            429: {
              description:
                "rate_limited; retry after the Retry-After seconds. X-RateLimit-* headers are present on every response.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            502: {
              description:
                "upstream_degraded; YouTube Innertube call failed. Retry shortly.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            504: {
              description:
                "upstream_timeout; the 8s fail-fast fired. Retry shortly.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
          },
        },
      },
      "/feed/shorts": {
        get: {
          operationId: "getShortsFeed",
          summary: "Shorts discovery feed",
          parameters: [limitParam, cursorParam, regionParam, langParam],
          responses: {
            200: {
              description:
                "Paged Shorts discovery items (search-backed, Shorts-refined; falls back to base video results when the Shorts chip is absent). meta.cached reflects the origin L0 only — CDN L1 hits replay the stored JSON verbatim (including its meta).",
              content: {
                "application/json": { schema: { $ref: envelopeRef } },
              },
            },
            400: {
              description: "invalid_limit.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            429: rateLimitedResponse,
            502: degradedResponse,
            504: timeoutResponse,
          },
        },
      },
      "/feed/live": {
        get: {
          operationId: "getLiveFeed",
          summary: "Cross-channel live discovery",
          parameters: [limitParam, cursorParam, regionParam, langParam],
          responses: {
            200: {
              description:
                "Paged live/upcoming streams across channels (search-backed live filtering; per-channel state is also available via /channels/{id}/streams). Every item carries isLive/isUpcoming plus a live viewer count or scheduled start.",
              content: {
                "application/json": { schema: { $ref: envelopeRef } },
              },
            },
            400: {
              description: "invalid_limit.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            429: rateLimitedResponse,
            502: degradedResponse,
            504: timeoutResponse,
          },
        },
      },
      "/feed/gaming": {
        get: {
          operationId: "getGamingFeed",
          summary: "Gaming hub video discovery",
          parameters: [limitParam, cursorParam, regionParam, langParam],
          responses: {
            200: {
              description:
                "Paged gaming videos (search-backed; the /gaming browse feed is not servable logged-out, so the hub resolves to search). meta.cached reflects the origin L0 only — CDN L1 hits replay the stored JSON verbatim (including its meta).",
              content: {
                "application/json": { schema: { $ref: envelopeRef } },
              },
            },
            400: {
              description: "invalid_limit.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            429: rateLimitedResponse,
            502: degradedResponse,
            504: timeoutResponse,
          },
        },
      },
      "/music/search": {
        get: {
          operationId: "searchMusic",
          summary: "Music-native search with typed song/album/artist results",
          parameters: [
            {
              name: "q",
              in: "query",
              required: true,
              schema: { type: "string", minLength: 1 },
            },
            {
              name: "type",
              in: "query",
              schema: {
                type: "string",
                enum: ["song", "album", "artist", "video", "playlist", "all"],
                default: "all",
              },
              description:
                "YouTube Music–native typing: every item carries a kind discriminator (song vs album vs artist vs video vs playlist).",
            },
            limitParam,
            cursorParam,
            regionParam,
            langParam,
          ],
          responses: {
            200: {
              description:
                "Paged music results. meta.cached reflects the origin L0 only — CDN L1 hits replay the stored JSON verbatim (including its meta).",
              content: {
                "application/json": { schema: { $ref: envelopeRef } },
              },
            },
            400: {
              description: "missing_query, invalid_type, or invalid_limit.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            429: rateLimitedResponse,
            502: degradedResponse,
            504: timeoutResponse,
          },
        },
      },
      "/music/charts": {
        get: {
          operationId: "getMusicCharts",
          summary: "Charts snapshot for top songs, videos, and artists",
          parameters: [
            {
              name: "country",
              in: "query",
              schema: { type: "string", default: "US" },
              description:
                "Echo-only 2-letter country (defaults to US): the zero-cost shared session serves the default charts snapshot for any value, with a country_fallback warning when it is not US.",
            },
            limitParam,
            regionParam,
            langParam,
          ],
          responses: {
            200: {
              description:
                "Charts snapshot as { country, sections }. Single snapshot, no pagination (page.next is always null); limit caps items per section; an empty upstream yields data sections:[] rather than 404.",
              content: {
                "application/json": { schema: { $ref: envelopeRef } },
              },
            },
            400: {
              description: "invalid_limit.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            429: rateLimitedResponse,
            502: degradedResponse,
            504: timeoutResponse,
          },
        },
      },
      "/artists/{id}": {
        get: {
          operationId: "getArtist",
          summary: "Artist profile with top releases",
          parameters: [
            {
              name: "id",
              in: "path",
              required: true,
              schema: { type: "string", pattern: "^UC[A-Za-z0-9_-]{20,}$" },
              description:
                "UC artist id (e.g. UCRw0x9_EfawqmgDI2IgQLLg). Find ids via /music/search?type=artist.",
            },
            regionParam,
            langParam,
          ],
          responses: {
            200: {
              description:
                "Artist profile plus topSongs and albums (songs/albums shelves as served upstream).",
              content: {
                "application/json": { schema: { $ref: envelopeRef } },
              },
            },
            400: {
              description: "invalid_artist_id.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            404: {
              description: "artist_not_found.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            429: rateLimitedResponse,
            502: degradedResponse,
            504: timeoutResponse,
          },
        },
      },
      "/resolve": {
        get: {
          operationId: "resolveUrl",
          summary: "Resolve any YouTube URL to { type, id }",
          parameters: [
            {
              name: "url",
              in: "query",
              required: true,
              schema: { type: "string", minLength: 1 },
            },
            {
              name: "region",
              in: "query",
              schema: { type: "string", default: "US" },
              description: "Echo-only request context, mirrored in meta.",
            },
            {
              name: "lang",
              in: "query",
              schema: { type: "string", default: "en" },
              description: "Echo-only request context, mirrored in meta.",
            },
          ],
          responses: {
            200: {
              description: "Resolved type + id.",
              content: {
                "application/json": { schema: { $ref: envelopeRef } },
              },
            },
            400: {
              description: "missing_url or unresolvable_url.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            429: {
              description:
                "rate_limited; retry after the Retry-After seconds. X-RateLimit-* headers are present on every response.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            502: {
              description:
                "upstream_degraded; URL resolution failed. Retry shortly.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
          },
        },
      },
      "/channels/{id}": {
        get: {
          operationId: "getChannel",
          summary: "Channel profile, stats, and about info",
          parameters: [channelIdParam, regionParam, langParam],
          responses: {
            200: {
              description: "Channel profile.",
              content: {
                "application/json": { schema: { $ref: envelopeRef } },
              },
            },
            400: {
              description: "invalid_channel_id.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            404: {
              description: "channel_not_found.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            429: rateLimitedResponse,
            502: degradedResponse,
            504: timeoutResponse,
          },
        },
      },
      "/channels/{id}/videos": {
        get: {
          operationId: "getChannelVideos",
          summary: "Channel uploads (latest long-form videos)",
          parameters: [
            channelIdParam,
            limitParam,
            cursorParam,
            regionParam,
            langParam,
          ],
          responses: {
            200: {
              description:
                "Paged channel uploads. Long-form only — shorts never leak into this feed.",
              content: {
                "application/json": { schema: { $ref: envelopeRef } },
              },
            },
            400: {
              description: "invalid_channel_id or invalid_limit.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            404: {
              description: "channel_not_found.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            429: rateLimitedResponse,
            502: degradedResponse,
            504: timeoutResponse,
          },
        },
      },
      "/channels/{id}/shorts": {
        get: {
          operationId: "getChannelShorts",
          summary: "Channel Shorts shelf",
          parameters: [
            channelIdParam,
            limitParam,
            cursorParam,
            regionParam,
            langParam,
          ],
          responses: {
            200: {
              description:
                "Paged channel Shorts. Shorts only — long-form never leaks into this feed. A channel with no shorts tab yields data:[] + next:null, never 404.",
              content: {
                "application/json": { schema: { $ref: envelopeRef } },
              },
            },
            400: {
              description: "invalid_channel_id or invalid_limit.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            404: {
              description: "channel_not_found.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            429: rateLimitedResponse,
            502: degradedResponse,
            504: timeoutResponse,
          },
        },
      },
      "/channels/{id}/streams": {
        get: {
          operationId: "getChannelStreams",
          summary: "Live, upcoming, and past streams",
          parameters: [
            channelIdParam,
            limitParam,
            cursorParam,
            regionParam,
            langParam,
          ],
          responses: {
            200: {
              description:
                "Paged live/upcoming/past streams. Every item carries isLive/isUpcoming plus scheduled start and viewer counts where served. A channel with no live tab yields data:[] + next:null, never 404.",
              content: {
                "application/json": { schema: { $ref: envelopeRef } },
              },
            },
            400: {
              description: "invalid_channel_id or invalid_limit.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            404: {
              description: "channel_not_found.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            429: rateLimitedResponse,
            502: degradedResponse,
            504: timeoutResponse,
          },
        },
      },
      "/channels/{id}/playlists": {
        get: {
          operationId: "getChannelPlaylists",
          summary: "Playlists created by a channel",
          parameters: [
            channelIdParam,
            limitParam,
            cursorParam,
            regionParam,
            langParam,
          ],
          responses: {
            200: {
              description:
                "Paged channel playlists. A channel with no playlists shelf yields data:[] + next:null, never 404.",
              content: {
                "application/json": { schema: { $ref: envelopeRef } },
              },
            },
            400: {
              description: "invalid_channel_id or invalid_limit.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            404: {
              description: "channel_not_found.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            429: rateLimitedResponse,
            502: degradedResponse,
            504: timeoutResponse,
          },
        },
      },
      "/channels/{id}/rss": {
        get: {
          operationId: "getChannelRss",
          summary: "Channel RSS feed for readers and webhooks",
          description:
            "Raw RSS 2.0 (application/rss+xml, NOT the JSON envelope) built from the channel's latest uploads. X-Request-Id/X-RateLimit-* headers still apply.",
          parameters: [channelIdParam],
          responses: {
            200: {
              description:
                "RSS 2.0 feed with up to 20 latest uploads (watch URLs as item links/guids).",
              content: {
                "application/rss+xml": { schema: { type: "string" } },
              },
            },
            400: {
              description: "invalid_channel_id.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            404: {
              description: "channel_not_found.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            429: rateLimitedResponse,
            502: degradedResponse,
            504: timeoutResponse,
          },
        },
      },
      "/playlists/{id}": {
        get: {
          operationId: "getPlaylist",
          summary: "Playlist metadata plus first page of items",
          parameters: [playlistIdParam, limitParam, regionParam, langParam],
          responses: {
            200: {
              description:
                "Playlist metadata plus the first items page. data is { playlist, items }; the forked cursor is scoped playlist:{id} so it also resolves under /playlists/{id}/items for pages 2+. Deleted/private videos degrade to typed placeholders ({ kind: deleted|private }), never 500s.",
              content: {
                "application/json": { schema: { $ref: envelopeRef } },
              },
            },
            400: {
              description: "invalid_playlist_id or invalid_limit.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            404: {
              description: "playlist_not_found.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            429: rateLimitedResponse,
            502: degradedResponse,
            504: timeoutResponse,
          },
        },
      },
      "/playlists/{id}/items": {
        get: {
          operationId: "getPlaylistItems",
          summary: "Paginated playlist items",
          parameters: [
            playlistIdParam,
            limitParam,
            cursorParam,
            regionParam,
            langParam,
          ],
          responses: {
            200: {
              description:
                "Paged playlist items in stable upstream order. Deleted/private videos degrade to typed placeholders ({ kind: deleted|private }), never 500s.",
              content: {
                "application/json": { schema: { $ref: envelopeRef } },
              },
            },
            400: {
              description: "invalid_playlist_id or invalid_limit.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            404: {
              description: "playlist_not_found.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            429: rateLimitedResponse,
            502: degradedResponse,
            504: timeoutResponse,
          },
        },
      },
      "/mixes/{id}": {
        get: {
          operationId: "getMix",
          summary: "Seed to mix id lookup",
          description:
            "Pure resolver: RD mix ids pass through, any other mix/playlist-ish id maps to RD+seed. Read items via GET /api/v1/playlists/{mixId}.",
          parameters: [
            {
              name: "id",
              in: "path",
              required: true,
              schema: {
                type: "string",
                pattern: "^(RD[A-Za-z0-9_-]{1,62}|[A-Za-z0-9_-]{5,64})$",
              },
              description:
                "Video id seed (e.g. dQw4w9WgXcQ, 5+ chars) or RD mix id (e.g. RDdQw4w9WgXcQ).",
            },
          ],
          responses: {
            200: {
              description:
                "data is { mixId, seedId }. A mix_items_via_playlist warning points at /playlists/{id} for items.",
              content: {
                "application/json": { schema: { $ref: envelopeRef } },
              },
            },
            400: {
              description: "invalid_mix_id.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            429: rateLimitedResponse,
          },
        },
      },
      "/thumbnails": {
        get: {
          operationId: "getThumbnails",
          summary: "Thumbnail resolver at requested quality",
          description:
            "Pure i.ytimg.com pattern resolver (?videoId=&quality=) — no upstream call, and signed/proxied URLs are never involved. standard/maxres renditions do not exist for every video.",
          parameters: [
            {
              name: "videoId",
              in: "query",
              required: true,
              schema: { type: "string" },
            },
            {
              name: "quality",
              in: "query",
              schema: {
                type: "string",
                enum: ["default", "medium", "high"],
                default: "medium",
              },
            },
          ],
          responses: {
            200: {
              description:
                "data is { videoId, quality, urls, best }; urls carries default/medium/high/standard/maxres.",
              content: {
                "application/json": { schema: { $ref: envelopeRef } },
              },
            },
            400: {
              description: "invalid_video_id or invalid_quality.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            429: rateLimitedResponse,
          },
        },
      },
      "/instances": {
        get: {
          operationId: "getInstances",
          summary: "Peer instance status for failover-aware clients",
          description:
            "Static in-code list: the serving instance (self:true) plus TUBELENS_PEER_INSTANCES peers when configured, else a single self entry.",
          responses: {
            200: {
              description: "data is { instances: [{ url, self, status }] }.",
              content: {
                "application/json": { schema: { $ref: envelopeRef } },
              },
            },
            429: rateLimitedResponse,
          },
        },
      },
      "/batch": {
        post: {
          operationId: "postBatch",
          summary: "Batch multiple resource reads in one round-trip",
          description:
            "Body {requests:[{method,path}]} with at most 10 GET-only v1 paths (no nested /batch). Binary routes (audio bytes, RSS feed) are excluded — call them directly. Each item returns {status, body} with per-item error isolation — one failing item never fails the whole batch. Sub-requests dispatch to a trusted origin (never the request Host). Private, no-store.",
          requestBody: {
            required: true,
            content: {
              "application/json": {
                schema: {
                  type: "object",
                  required: ["requests"],
                  properties: {
                    requests: {
                      type: "array",
                      minItems: 1,
                      maxItems: 10,
                      items: {
                        type: "object",
                        required: ["method", "path"],
                        properties: {
                          method: { type: "string", example: "GET" },
                          path: {
                            type: "string",
                            example: "/api/v1/health",
                          },
                        },
                      },
                    },
                  },
                },
              },
            },
          },
          responses: {
            200: {
              description:
                "data is { results: [{ status, body }] } in request order.",
              content: {
                "application/json": { schema: { $ref: envelopeRef } },
              },
            },
            400: {
              description:
                "invalid_batch (malformed body or more than 10 requests).",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            429: rateLimitedResponse,
          },
        },
      },
      "/quota": {
        get: {
          operationId: "getQuota",
          summary: "Current monthly quota allowance and usage",
          description:
            "Monthly weighted-credit balance for the caller's identity/window: {allowance, used, remaining, reset, windowId, tier, policyVersion}. Read-only — a balance check never consumes. Private, no-store.",
          responses: {
            200: {
              description:
                "data is { allowance, used, remaining, reset, windowId, tier, policyVersion }. In-memory counters by default (reset on deploy); durable Postgres ledger when opted in.",
              content: {
                "application/json": { schema: { $ref: envelopeRef } },
              },
            },
            429: rateLimitedResponse,
            503: {
              description:
                "service_unavailable; quota accounting unavailable. Retry shortly.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
          },
        },
      },
      "/tunnel-url": {
        get: {
          operationId: "getTunnelUrl",
          summary: "Read a published throwaway tunnel URL",
          description:
            "Public read of one named tunnel slot (?name=t3, ?name=t3-phone, ?name=t3-space, ?name=transcript, ?name=decision, ?name=afterlife, ?name=pybook, or ?name=my-browser, always required): { data: { url, runId, updatedAt } } or { data: null } when nothing has published that slot yet. Private, no-store. /dev/t3 redirects to the t3 slot (or t3-phone on mobile / ?device=phone, t3-space on ?device=space); /afterlife/* redirects to the afterlife slot's Antra API tunnel; /pybook/* redirects to the pybook slot's pybookapi tunnel; my-browser exposes only the bare relay tunnel host (no secret).",
          parameters: [
            {
              name: "name",
              in: "query",
              required: true,
              schema: {
                type: "string",
                enum: [
                  "t3",
                  "t3-phone",
                  "t3-space",
                  "transcript",
                  "decision",
                  "afterlife",
                  "pybook",
                  "my-browser",
                ],
              },
              description:
                "Tunnel slot: t3 (T3 remote-dev laptop pairing URL), t3-phone (T3 mobile pairing URL), t3-space (on-demand Space pairing URL), transcript (throwaway tts-test helper), decision (throwaway Qwen3-0.6B decision helper), afterlife (Antra API helper fronted by /afterlife/*), pybook (pybookapi helper fronted by /pybook/*), or my-browser (bare quick-tunnel host for the My Browser CDP relay).",
            },
          ],
          responses: {
            200: {
              description:
                "Stored tunnel record, or data:null when the slot is empty (or no tunnel store is configured, with a blob_unconfigured warning).",
              content: {
                "application/json": { schema: { $ref: envelopeRef } },
              },
            },
            400: {
              description: "missing_name or invalid_name.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            429: rateLimitedResponse,
            502: degradedResponse,
            504: timeoutResponse,
          },
        },
        post: {
          operationId: "postTunnelUrl",
          summary: "Publish a throwaway tunnel URL (bearer-gated)",
          description:
            "Publisher write: body {name, url, runId?} with Authorization: Bearer <TUNNEL_UPDATE_TOKEN> overwrites one slot's pointer. PUT is an alias. url must be an https://*.trycloudflare.com URL (t3, t3-phone, and t3-space also accept https://<machine>.<tailnet>.ts.net). Private, no-store.",
          requestBody: {
            required: true,
            content: {
              "application/json": {
                schema: {
                  type: "object",
                  required: ["name", "url"],
                  properties: {
                    name: {
                      type: "string",
                      enum: [
                        "t3",
                        "t3-phone",
                        "t3-space",
                        "transcript",
                        "decision",
                        "afterlife",
                        "pybook",
                        "my-browser",
                      ],
                    },
                    url: {
                      type: "string",
                      example: "https://<name>.trycloudflare.com",
                    },
                    runId: { type: "string", example: "123" },
                  },
                },
              },
            },
          },
          responses: {
            200: {
              description: "data is the saved { url, runId, updatedAt }.",
              content: {
                "application/json": { schema: { $ref: envelopeRef } },
              },
            },
            400: {
              description:
                "missing_name, invalid_name, invalid_tunnel_url, or invalid_body.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            401: {
              description: "unauthorized; missing or invalid bearer token.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            429: rateLimitedResponse,
            502: degradedResponse,
          },
        },
      },
      "/decide": {
        post: {
          operationId: "postDecide",
          summary: "Ask the lite decision model for a labeled decision",
          description:
            "Forwards one input plus an allowed option list to the ephemeral Qwen3-0.6B decision helper published on the `decision` tunnel slot (GitHub Actions + Cloudflare quick tunnel). Returns a decision constrained to `options`, an optional confidence, and a one-sentence reason. Private, no-store. When no run has published the slot, returns 503 decision_unavailable.",
          requestBody: {
            required: true,
            content: {
              "application/json": {
                schema: {
                  type: "object",
                  required: ["input"],
                  properties: {
                    input: {
                      type: "string",
                      maxLength: 2000,
                      example: "Is this video safe for a general audience?",
                    },
                    options: {
                      type: "array",
                      minItems: 1,
                      maxItems: 20,
                      items: { type: "string", maxLength: 40 },
                      example: ["allow", "review", "block"],
                    },
                    context: { type: "string", maxLength: 500 },
                  },
                },
              },
            },
          },
          responses: {
            200: {
              description:
                "data is { decision, confidence, reason }; confidence is null when the model omitted it.",
              content: {
                "application/json": { schema: { $ref: envelopeRef } },
              },
            },
            400: {
              description:
                "invalid_body, invalid_decision_input, or invalid_decision_options.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            429: rateLimitedResponse,
            502: degradedResponse,
            503: {
              description:
                "decision_unavailable; no model URL is currently published for the decision slot.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            504: timeoutResponse,
          },
        },
      },
      "/jev": {
        post: {
          operationId: "postJev",
          summary: "Recommend the next 5 songs from 10 recently played songs",
          description:
            "Takes exactly 10 recently played songs, finds related song candidates with YouTube Music search, then ranks them. `provider: auto` (default) uses the same Qwen decision model/tunnel as /api/v1/decide when configured, otherwise OpenCode's free Jev System One model; `decision` forces the decision backend and `jev` forces Jev. Returns the top `limit` (default 5). Private, no-store.",
          requestBody: {
            required: true,
            content: {
              "application/json": {
                schema: {
                  type: "object",
                  required: ["songs"],
                  properties: {
                    songs: {
                      type: "array",
                      minItems: 10,
                      maxItems: 10,
                      items: { type: "string", minLength: 1, maxLength: 200 },
                      example: [
                        "Karma Police - Radiohead",
                        "No Surprises - Radiohead",
                        "Weird Fishes - Radiohead",
                        "Lucky - Radiohead",
                        "Everything In Its Right Place - Radiohead",
                        "Pyramid Song - Radiohead",
                        "How to Disappear Completely - Radiohead",
                        "Nude - Radiohead",
                        "Fake Plastic Trees - Radiohead",
                        "Street Spirit - Radiohead",
                      ],
                    },
                    limit: {
                      type: "integer",
                      minimum: 1,
                      maximum: 10,
                      default: 5,
                    },
                    provider: {
                      type: "string",
                      enum: ["auto", "decision", "jev"],
                      default: "auto",
                    },
                  },
                },
              },
            },
          },
          responses: {
            200: {
              description:
                "data is an array of { id, title, artists, score }. With provider=decision, items are in recommendation order and score is the model's confidence in each pick. With provider=jev, items are sorted by score descending and score is Jev's Noul probability (0..1).",
              content: {
                "application/json": { schema: { $ref: envelopeRef } },
              },
            },
            400: {
              description: "invalid_jev_body or invalid_body.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            429: rateLimitedResponse,
            502: {
              description:
                "recommend_no_candidates, decision_invalid_output, jev_invalid_output, jev_auth_error, or upstream_degraded.",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            503: {
              description:
                "decision_unavailable (provider=decision and no decision model is published) or jev_unavailable (OPENCODE_API_KEY missing / JEV_URL invalid).",
              content: { "application/json": { schema: { $ref: errorRef } } },
            },
            504: timeoutResponse,
          },
        },
      },
      "/openapi.json": {
        get: {
          operationId: "getOpenApi",
          summary: "Full machine-readable spec",
          responses: {
            200: {
              description: "OpenAPI 3.1 document.",
              content: { "application/json": { schema: { type: "object" } } },
            },
          },
        },
      },
    },
    components: {
      schemas: {
        Envelope: {
          type: "object",
          required: ["data", "page", "meta", "warnings"],
          properties: {
            data: {},
            page: {
              type: "object",
              required: ["next"],
              properties: { next: { type: ["string", "null"] } },
            },
            meta: {
              type: "object",
              required: ["region", "lang", "cached", "requestId"],
              properties: {
                region: { type: "string" },
                lang: { type: "string" },
                cached: {
                  type: "boolean",
                  description:
                    "True when served from the origin L0 cache (fresh or stale). CDN L1 hits replay stored JSON verbatim, so a replayed true does not mean the CDN revalidated.",
                },
                requestId: {
                  type: "string",
                  description:
                    "Mirrors the X-Request-Id response header. CDN L1 replays the origin requestId verbatim.",
                },
              },
            },
            warnings: { type: "array", items: { type: "object" } },
          },
        },
        ErrorBody: {
          type: "object",
          required: ["error", "meta"],
          properties: {
            error: {
              type: "object",
              required: ["code", "message", "hint", "status"],
              properties: {
                code: { type: "string" },
                message: { type: "string" },
                hint: { type: "string" },
                status: { type: "integer" },
              },
            },
            meta: {
              type: "object",
              required: ["requestId"],
              properties: {
                requestId: {
                  type: "string",
                  description: "Mirrors the X-Request-Id response header.",
                },
              },
            },
          },
        },
      },
    },
  };
}

export async function GET(req: NextRequest) {
  const requestId = getRequestId(req);
  // Served RAW (not inside the success envelope) so OpenAPI tooling can
  // consume the URL directly. Tracing/rate-limit/cache headers still apply.
  // X-Request-Id-only exception: with no envelope there is no meta.requestId,
  // so correlate via the X-Request-Id response header (echoed or minted).
  const headers = baseHeaders(requestId);
  headers.set("Content-Type", "application/json");
  headers.set("Cache-Control", CACHE_CONTROL.openapi);
  return new NextResponse(JSON.stringify(buildOpenApiDocument()), {
    status: 200,
    headers,
  });
}
