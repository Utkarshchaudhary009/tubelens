import type { NextRequest, NextResponse } from "next/server";
import { z } from "zod";
import { parseDecisionReply, resolveDecisionBase } from "./decide";
import {
  CACHE_CONTROL,
  getRequestId,
  successResponse,
  type Warning,
} from "./envelope";
import { errorResponse } from "./errors";
import { adaptMusicSearch, mapMusicItem, toUpstreamMusicFilter } from "./music";
import {
  type ResolveFn,
  type SafeFetchFn,
  type SafeFetchResponse,
  safeFetch,
} from "./safe-fetch";
import { readBoundedJson } from "./validate";

// Song recommender: exactly 10 recently played songs in, the top `limit`
// (default 5) next-song recommendations out. Candidates come from the
// existing YouTube Music search; a decision model then ranks them.
//
// Two ranking backends:
// - "decision": the same Qwen decision helper (and `decision` tunnel slot)
//   that POST /api/v1/decide uses. One chat-completion call per pick, each
//   choosing the best remaining candidate (shared 8s deadline; partial
//   results are returned with a warning).
// - "jev": OpenCode's free System One endpoint, one Noul question per
//   candidate, ranked by probability.
//
// "auto" (default) uses the decision backend when a decision model is
// configured, otherwise Jev; if a configured decision backend fails it falls
// back to Jev with a warning. Private, no-store: the input is user-specific.

/** Default OpenCode (free) System One endpoint. */
export const DEFAULT_JEV_URL =
  "https://opencode.ai/inference/systemone/v1/systemone";
/** Free Jev model; override with JEV_MODEL for another plan. */
export const DEFAULT_JEV_MODEL = "jev-1.13-free";
/** Default decision model id (matches /api/v1/decide). */
export const DEFAULT_DECISION_MODEL = "qwen3:0.6b";
/** How many recommendations are returned when the caller omits `limit`. */
export const DEFAULT_JEV_LIMIT = 5;
/** Candidate pool cap (one Noul question each; Jev scores them in parallel). */
export const JEV_CANDIDATE_CAP = 30;
/** Decision `options` cap (matches /api/v1/decide). */
const DECISION_OPTION_CAP = 20;
/** How many played songs seed the candidate search (bounds upstream calls). */
const JEV_SEED_SONGS = 3;
/** Max songs / limit accepted by the schema. */
export const JEV_MAX_SONGS = 10;
export const JEV_MAX_LIMIT = 10;
/** Ranking backends; "auto" prefers the decision endpoint, then Jev. */
export const JEV_PROVIDERS = ["auto", "decision", "jev"] as const;
export type JevProvider = (typeof JEV_PROVIDERS)[number];

export const jevBodySchema = z.object({
  songs: z
    .array(z.string().trim().min(1).max(200))
    .length(
      JEV_MAX_SONGS,
      `songs must contain exactly ${JEV_MAX_SONGS} non-empty strings.`,
    ),
  limit: z
    .number()
    .int("limit must be an integer.")
    .min(1, "limit must be at least 1.")
    .max(JEV_MAX_LIMIT, `limit must be at most ${JEV_MAX_LIMIT}.`)
    .optional(),
  provider: z.enum(JEV_PROVIDERS).optional(),
});

export interface JevCandidate {
  id: string;
  title: string;
  artists: string;
}

export interface JevDeps {
  /** Injected transport for tests (default global fetch). */
  fetchFn?: SafeFetchFn;
  /** `null` skips DNS validation for injected test transports only. */
  resolveFn?: ResolveFn | null;
  /** Environment override seam for tests. */
  env?: Record<string, string | undefined>;
  /** Candidate-pool seam (tests inject; production uses music search). */
  searchCandidates?: (songs: readonly string[]) => Promise<JevCandidate[]>;
}

interface RankedItem {
  candidate: JevCandidate;
  score: number;
  order: number;
}

type RankResult =
  | { ok: true; items: RankedItem[]; warnings: Warning[] }
  | { ok: false; configured?: boolean; response: NextResponse };

const jevResponseSchema = z.object({
  answers: z.record(
    z.string(),
    z.object({
      type: z.string().optional(),
      noul: z.number().min(0).max(1).optional(),
    }),
  ),
});

/** Lowercase/depunctuate a song string so near-duplicate titles dedupe. */
function normalizeKey(raw: string): string {
  return raw
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, " ")
    .trim();
}

/** The "Artist" half of a commonly formatted "Title - Artist" string. */
function seedArtistKey(raw: string): string | null {
  const parts = raw.split(/\s+[-—–]\s+/);
  if (parts.length < 2) {
    return null;
  }
  const artist = normalizeKey(parts[parts.length - 1] ?? "");
  return artist === "" ? null : artist;
}

/** Karaoke, tribute, and cover uploads that pollute music search results. */
const LOW_QUALITY_TITLE =
  /\b(karaoke|tribute|in the style of|originally performed|made famous|cover|backing track|chiptune|8-bit|yoga pop|lullaby|string quartet|piano tribute)\b/i;

/** The "Title" half of a commonly formatted "Title - Artist" string. */
function titleKey(raw: string): string {
  const cut = raw.split(/\s+[-—–]\s+/)[0] ?? raw;
  return normalizeKey(cut);
}

function formatCandidate(candidate: JevCandidate): string {
  return candidate.artists === ""
    ? candidate.title
    : `${candidate.title} — ${candidate.artists}`;
}

/** One music search per seed song (in parallel); dedupes and drops played songs. */
async function defaultSearchCandidates(
  songs: readonly string[],
): Promise<JevCandidate[]> {
  const { getInnertube, withTimeout } = await import("./youtube");
  return withTimeout(async () => {
    const innertube = await getInnertube();
    const played = new Set(songs.map(normalizeKey));
    const playedTitles = new Set(songs.map(titleKey));
    const playedArtists = new Set(
      songs
        .map(seedArtistKey)
        .filter((artist): artist is string => artist !== null),
    );
    const seen = new Set<string>();
    const collected: Array<{ candidate: JevCandidate; seedMatch: boolean }> =
      [];
    const filters = toUpstreamMusicFilter("song");

    // Parallel searches keep the whole candidate build inside one 8s budget;
    // a single failed seed degrades to fewer candidates rather than a 502.
    const pages = await Promise.all(
      songs.slice(0, JEV_SEED_SONGS).map(async (song) => {
        try {
          const search = await innertube.music.search(song, filters);
          return adaptMusicSearch(
            search as unknown as Parameters<typeof adaptMusicSearch>[0],
          );
        } catch {
          return null;
        }
      }),
    );

    for (const page of pages) {
      if (page === null) {
        continue;
      }
      for (const node of page.results) {
        const item = mapMusicItem(node);
        if (item === null || item.kind !== "song") {
          continue;
        }
        const key = normalizeKey(item.title);
        if (key === "" || played.has(key) || playedTitles.has(key)) {
          continue;
        }
        if (seen.has(key) || LOW_QUALITY_TITLE.test(item.title)) {
          continue;
        }
        seen.add(key);
        const artists =
          item.artists?.map((artist) => artist.name).join(", ") ??
          item.subtitle ??
          "";
        const artistKey = normalizeKey(artists);
        collected.push({
          candidate: { id: item.id, title: item.title, artists },
          seedMatch: [...playedArtists].some((artist) =>
            artistKey.includes(artist),
          ),
        });
        if (collected.length >= JEV_CANDIDATE_CAP * 2) {
          break;
        }
      }
    }
    // Prefer artists the listener already played so covers do not crowd out
    // legitimate next tracks from the same/adjacent artists.
    collected.sort((a, b) => Number(b.seedMatch) - Number(a.seedMatch));
    return collected
      .slice(0, JEV_CANDIDATE_CAP)
      .map((entry) => entry.candidate);
  }, 8000);
}

function isTimeout(err: unknown): boolean {
  if (!(err instanceof Error)) {
    return false;
  }
  return (
    err.name === "TimeoutError" ||
    err.name === "AbortError" ||
    /timed out|timeout/i.test(err.message)
  );
}

function resolveProvider(
  raw: JevProvider | undefined,
  env: Record<string, string | undefined>,
): JevProvider {
  const value = (raw ?? env.JEV_PROVIDER ?? "auto").trim().toLowerCase();
  return value === "decision" || value === "jev" ? value : "auto";
}

function searchUpstreamError(requestId: string, err: unknown) {
  const timeout = isTimeout(err);
  return errorResponse(requestId, {
    code: timeout ? "upstream_timeout" : "upstream_degraded",
    message: timeout
      ? "The song candidate search timed out."
      : "Could not reach the song search.",
    hint: timeout
      ? "Retry shortly; the 8s candidate-search fail-fast fired."
      : "Retry shortly; if this persists, check YouTube upstream health.",
    status: timeout ? 504 : 502,
  });
}

function jevUpstreamError(requestId: string, err: unknown) {
  const timeout = isTimeout(err);
  return errorResponse(requestId, {
    code: timeout ? "upstream_timeout" : "upstream_degraded",
    message: timeout
      ? "The Jev endpoint timed out."
      : "Could not reach the Jev endpoint.",
    hint: timeout
      ? "Retry shortly; the 8s fail-fast fired."
      : "Retry shortly; verify OPENCODE_API_KEY and JEV_MODEL if this persists.",
    status: timeout ? 504 : 502,
  });
}

function decisionUpstreamError(requestId: string, err: unknown) {
  const timeout = isTimeout(err);
  return errorResponse(requestId, {
    code: timeout ? "upstream_timeout" : "upstream_degraded",
    message: timeout
      ? "The decision model timed out."
      : "Could not reach the decision model.",
    hint: timeout
      ? "Retry shortly; the decision tunnel may be slow."
      : "Retry shortly; rerun the decision-tunnel-test Action if the tunnel is stale.",
    status: timeout ? 504 : 502,
  });
}

function invalidJevOutput(requestId: string) {
  return errorResponse(requestId, {
    code: "jev_invalid_output",
    message: "The Jev endpoint returned no usable song scores.",
    hint: "Retry once; if it persists, verify JEV_MODEL is available on your OpenCode plan.",
    status: 502,
  });
}

function invalidDecisionOutput(requestId: string) {
  return errorResponse(requestId, {
    code: "decision_invalid_output",
    message: "The decision model returned an unparseable recommendation.",
    hint: "Retry once; if it persists, rerun the decision-tunnel-test Action.",
    status: 502,
  });
}

function parseRetryAfter(raw: string | null): number | undefined {
  if (raw === null) {
    return undefined;
  }
  const seconds = Number.parseInt(raw.trim(), 10);
  if (!Number.isFinite(seconds) || seconds < 0) {
    return undefined;
  }
  return seconds;
}

function partialWarning(code: string, picked: number, detail: string): Warning {
  return {
    code,
    message: `${detail} Returning ${picked} recommendation(s) collected so far.`,
  };
}

interface DecisionOption {
  id: string;
  label: string;
}

function buildDecisionMessages(
  songs: readonly string[],
  options: readonly DecisionOption[],
  rank: number,
): Array<{ role: "system" | "user"; content: string }> {
  const ids = options.map((option) => option.id);
  const system = [
    "You are a deterministic music recommendation engine.",
    'Reply with ONLY a JSON object and no markdown: {"decision":"<allowed id>","confidence":<number 0..1>,"reason":"<one short sentence>"}.',
    `Allowed decisions: ${ids.join(", ")}.`,
    "The decision MUST be exactly one of the allowed ids.",
    "Pick the single best NEXT song the listener is likely to want, based on the recently played songs.",
    "Keep reason under 20 words.",
  ].join(" ");
  const user = [
    "Recently played:",
    songs.map((song, index) => `${index + 1}. ${song}`).join("\n"),
    "",
    "Options:",
    options.map((option) => `${option.id}. ${option.label}`).join("\n"),
    "",
    `Choose recommendation #${rank + 1}. Reply with the id only.`,
  ].join("\n");
  return [
    { role: "system", content: system },
    { role: "user", content: user },
  ];
}

/** Ranks candidates by repeatedly asking the decision model for the best pick. */
async function rankWithDecision(
  requestId: string,
  songs: readonly string[],
  candidates: readonly JevCandidate[],
  limit: number,
  env: Record<string, string | undefined>,
  deps: JevDeps,
): Promise<RankResult> {
  let base: string | undefined;
  try {
    base = await resolveDecisionBase(env);
  } catch {
    base = undefined;
  }
  if (base === undefined) {
    return {
      ok: false,
      configured: false,
      response: errorResponse(requestId, {
        code: "decision_unavailable",
        message: "No decision model is currently published.",
        hint: "Run the decision-tunnel-test GitHub Action to publish a tunnel URL to the `decision` slot, then retry.",
        status: 503,
      }),
    };
  }

  const host = new URL(base).hostname.toLowerCase();
  const loopback =
    host === "localhost" ||
    host === "127.0.0.1" ||
    host === "::1" ||
    host === "[::1]";
  const model =
    (env.DECISION_MODEL_ID ?? DEFAULT_DECISION_MODEL).trim() ||
    DEFAULT_DECISION_MODEL;
  // One shared deadline bounds the whole sequential pick loop.
  const deadline = AbortSignal.timeout(8000);
  const remaining = candidates.map((candidate, order) => ({
    candidate,
    order,
  }));
  const items: RankedItem[] = [];

  for (let rank = 0; rank < limit && remaining.length > 0; rank += 1) {
    const slice = remaining.slice(0, DECISION_OPTION_CAP);
    // Short per-call ids ("c0", "c1") keep the tiny model from echoing an
    // artist name instead of an option; labels stay in the user message.
    const options: DecisionOption[] = slice.map(({ candidate }, index) => ({
      id: `c${index}`,
      label: formatCandidate(candidate),
    }));
    let res: SafeFetchResponse;
    try {
      res = await safeFetch(`${base}/v1/chat/completions`, {
        allowHosts: [host, /^[a-z0-9-]+\.trycloudflare\.com$/],
        allowLoopback: loopback,
        timeoutMs: 8000,
        signal: deadline,
        method: "POST",
        headers: {
          "content-type": "application/json",
          "x-request-id": requestId,
        },
        body: JSON.stringify({
          model,
          temperature: 0,
          max_tokens: 200,
          stream: false,
          // Ollama's OpenAI endpoint ignores `think:false` but honors this;
          // without it qwen3:0.6b burns the budget on reasoning and returns
          // an empty content string.
          reasoning_effort: "none",
          response_format: { type: "json_object" },
          messages: buildDecisionMessages(songs, options, rank),
        }),
        fetchFn: deps.fetchFn,
        resolveFn: deps.resolveFn,
      });
    } catch (err) {
      if (items.length > 0) {
        return {
          ok: true,
          items,
          warnings: [
            partialWarning(
              "decision_partial",
              items.length,
              isTimeout(err)
                ? "The decision model timed out."
                : "The decision model became unreachable.",
            ),
          ],
        };
      }
      return {
        ok: false,
        configured: true,
        response: decisionUpstreamError(requestId, err),
      };
    }

    if (!res.ok) {
      if (items.length > 0) {
        return {
          ok: true,
          items,
          warnings: [
            partialWarning(
              "decision_partial",
              items.length,
              `The decision model returned HTTP ${res.status}.`,
            ),
          ],
        };
      }
      const rateLimited = res.status === 429;
      return {
        ok: false,
        configured: true,
        response: errorResponse(requestId, {
          code: rateLimited ? "rate_limited" : "upstream_degraded",
          message: rateLimited
            ? "The decision model is rate limited."
            : "The decision model did not return a usable response.",
          hint: "Retry shortly; rerun the decision-tunnel-test Action if the tunnel is gone.",
          status: rateLimited ? 429 : 502,
          retryAfter: rateLimited
            ? (parseRetryAfter(res.headers.get("retry-after")) ?? 30)
            : undefined,
        }),
      };
    }

    let payload: unknown;
    try {
      payload = await res.json();
    } catch {
      payload = null;
    }
    const reply = parseDecisionReply(
      payload,
      options.map((option) => option.id),
    );
    if (reply === null) {
      if (items.length > 0) {
        return {
          ok: true,
          items,
          warnings: [
            partialWarning(
              "decision_partial",
              items.length,
              "The decision model returned an unparseable pick.",
            ),
          ],
        };
      }
      return {
        ok: false,
        configured: true,
        response: invalidDecisionOutput(requestId),
      };
    }

    const pickedIndex = options.findIndex(
      (option) => option.id === reply.decision,
    );
    if (pickedIndex === -1) {
      if (items.length > 0) {
        return {
          ok: true,
          items,
          warnings: [
            partialWarning(
              "decision_partial",
              items.length,
              "The decision model picked an unknown option.",
            ),
          ],
        };
      }
      return {
        ok: false,
        configured: true,
        response: invalidDecisionOutput(requestId),
      };
    }
    const picked = slice[pickedIndex];
    if (picked === undefined) {
      return {
        ok: false,
        configured: true,
        response: invalidDecisionOutput(requestId),
      };
    }
    remaining.splice(remaining.indexOf(picked), 1);
    items.push({
      candidate: picked.candidate,
      score: reply.confidence ?? 0,
      order: picked.order,
    });
  }

  return { ok: true, items, warnings: [] };
}

/** Ranks candidates with one Noul probability question each on Jev. */
async function rankWithJev(
  requestId: string,
  songs: readonly string[],
  candidates: readonly JevCandidate[],
  limit: number,
  env: Record<string, string | undefined>,
  deps: JevDeps,
): Promise<RankResult> {
  const apiKey = (env.OPENCODE_API_KEY ?? "").trim();
  if (apiKey === "") {
    return {
      ok: false,
      response: errorResponse(requestId, {
        code: "jev_unavailable",
        message: "The Jev endpoint is not configured.",
        hint: "Set OPENCODE_API_KEY in the Vercel environment, then retry.",
        status: 503,
      }),
    };
  }
  const model =
    (env.JEV_MODEL ?? DEFAULT_JEV_MODEL).trim() || DEFAULT_JEV_MODEL;
  const url = (env.JEV_URL ?? DEFAULT_JEV_URL).trim() || DEFAULT_JEV_URL;

  let host: string;
  try {
    host = new URL(url).hostname.toLowerCase();
  } catch {
    return {
      ok: false,
      response: errorResponse(requestId, {
        code: "jev_unavailable",
        message: "The Jev endpoint URL is invalid.",
        hint: "Set JEV_URL to an https URL (default: opencode.ai System One).",
        status: 503,
      }),
    };
  }

  const questions: Record<string, unknown> = {};
  candidates.forEach((candidate, index) => {
    questions[`cand_${index}`] = {
      type: "noul",
      instructions: {
        candidate: formatCandidate(candidate),
        question:
          "Would this be a good next song for the user, given their recently played songs in the state?",
      },
    };
  });

  let res: SafeFetchResponse;
  try {
    res = await safeFetch(url, {
      allowHosts: [host],
      allowLoopback:
        host === "localhost" || host === "127.0.0.1" || host === "[::1]",
      timeoutMs: 8000,
      method: "POST",
      headers: {
        "content-type": "application/json",
        authorization: `Bearer ${apiKey}`,
        "x-request-id": requestId,
      },
      body: JSON.stringify({
        state: { recently_played: songs },
        model,
        questions,
      }),
      fetchFn: deps.fetchFn,
      resolveFn: deps.resolveFn,
    });
  } catch (err) {
    return { ok: false, response: jevUpstreamError(requestId, err) };
  }

  if (!res.ok) {
    const rateLimited = res.status === 429;
    const authFailed = res.status === 401 || res.status === 403;
    return {
      ok: false,
      response: errorResponse(requestId, {
        code: rateLimited
          ? "rate_limited"
          : authFailed
            ? "jev_auth_error"
            : "upstream_degraded",
        message: rateLimited
          ? "The Jev endpoint is rate limited."
          : authFailed
            ? "The Jev endpoint rejected the API key."
            : "The Jev endpoint did not return a usable response.",
        hint: rateLimited
          ? "Retry after the Retry-After seconds."
          : authFailed
            ? "Set a valid OPENCODE_API_KEY in the Vercel environment and retry."
            : "Retry shortly; verify JEV_MODEL is available on your OpenCode plan.",
        status: rateLimited ? 429 : 502,
        retryAfter: rateLimited
          ? (parseRetryAfter(res.headers.get("retry-after")) ?? 30)
          : undefined,
      }),
    };
  }

  let payload: unknown;
  try {
    payload = await res.json();
  } catch {
    payload = null;
  }
  const output = jevResponseSchema.safeParse(payload);
  if (!output.success) {
    return { ok: false, response: invalidJevOutput(requestId) };
  }

  const scored: RankedItem[] = [];
  candidates.forEach((candidate, index) => {
    const answer = output.data.answers[`cand_${index}`];
    if (answer?.noul !== undefined) {
      scored.push({ candidate, score: answer.noul, order: index });
    }
  });
  if (scored.length === 0) {
    return { ok: false, response: invalidJevOutput(requestId) };
  }

  // Stable sort: score desc, then original candidate order for ties.
  scored.sort((a, b) => b.score - a.score || a.order - b.order);
  return { ok: true, items: scored.slice(0, limit), warnings: [] };
}

export async function handleJev(req: NextRequest, deps: JevDeps = {}) {
  const requestId = getRequestId(req);
  const env = deps.env ?? process.env;

  const body = await readBoundedJson(req);
  if (!body.ok) {
    return errorResponse(requestId, body.error);
  }
  const parsed = jevBodySchema.safeParse(body.value);
  if (!parsed.success) {
    const first = parsed.error.issues[0];
    return errorResponse(requestId, {
      code: "invalid_jev_body",
      message: first?.message ?? "Request body is invalid.",
      hint: `Send {"songs":["<10 song titles>"],"limit":5,"provider":"auto"} with exactly ${JEV_MAX_SONGS} non-empty songs.`,
      status: 400,
    });
  }
  const songs = parsed.data.songs;
  const limit = parsed.data.limit ?? DEFAULT_JEV_LIMIT;
  const provider = resolveProvider(parsed.data.provider, env);

  let candidates: JevCandidate[];
  try {
    candidates = await (deps.searchCandidates ?? defaultSearchCandidates)(
      songs,
    );
  } catch (err) {
    return searchUpstreamError(requestId, err);
  }
  if (candidates.length === 0) {
    return errorResponse(requestId, {
      code: "recommend_no_candidates",
      message: "No related songs could be found for the played songs.",
      hint: "Use fuller 'Title - Artist' strings in songs and retry.",
      status: 502,
    });
  }

  let result: RankResult;
  if (provider === "jev") {
    result = await rankWithJev(requestId, songs, candidates, limit, env, deps);
  } else {
    const decision = await rankWithDecision(
      requestId,
      songs,
      candidates,
      limit,
      env,
      deps,
    );
    if (decision.ok) {
      result = decision;
    } else if (provider === "decision") {
      result = decision;
    } else if (decision.configured === false) {
      // Nothing to fall back from: no decision model is configured.
      result = await rankWithJev(
        requestId,
        songs,
        candidates,
        limit,
        env,
        deps,
      );
    } else {
      // A configured decision backend failed; fall back to Jev with a warning.
      const jev = await rankWithJev(
        requestId,
        songs,
        candidates,
        limit,
        env,
        deps,
      );
      result = jev.ok
        ? {
            ...jev,
            warnings: [
              ...jev.warnings,
              {
                code: "decision_fallback",
                message:
                  "The decision endpoint failed; ranked with Jev instead.",
              },
            ],
          }
        : decision;
    }
  }

  if (!result.ok) {
    return result.response;
  }

  const data = result.items.map(({ candidate, score }) => ({
    id: candidate.id,
    title: candidate.title,
    artists: candidate.artists === "" ? null : candidate.artists,
    score: Math.round(score * 10000) / 10000,
  }));

  const warnings = [...result.warnings];
  if (data.length < limit) {
    warnings.push({
      code: "few_recommendations",
      message: `Only ${data.length} candidate(s) could be scored; requested ${limit}.`,
    });
  }

  return successResponse(data, {
    requestId,
    cacheControl: CACHE_CONTROL.noStore,
    warnings,
  });
}
