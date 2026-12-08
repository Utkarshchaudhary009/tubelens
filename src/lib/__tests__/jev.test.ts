import { describe, expect, test } from "bun:test";
import { NextRequest } from "next/server";
import {
  DEFAULT_JEV_LIMIT,
  DEFAULT_JEV_MODEL,
  handleJev,
  type JevCandidate,
  type JevDeps,
} from "../jev";
import type { SafeFetchFn } from "../safe-fetch";

const SONGS = [
  "Alpha - A",
  "Bravo - B",
  "Charlie - C",
  "Delta - D",
  "Echo - E",
  "Foxtrot - F",
  "Golf - G",
  "Hotel - H",
  "India - I",
  "Juliet - J",
];

const CANDIDATES: JevCandidate[] = [
  { id: "a", title: "Alpha", artists: "A" },
  { id: "b", title: "Bravo", artists: "B" },
  { id: "c", title: "Charlie", artists: "C" },
  { id: "d", title: "Delta", artists: "D" },
  { id: "e", title: "Echo", artists: "E" },
  { id: "f", title: "Foxtrot", artists: "F" },
];

function req(body: unknown, rawBody?: string): NextRequest {
  return new NextRequest("http://localhost/api/v1/jev", {
    method: "POST",
    headers: {
      "content-type": "application/json",
      "x-request-id": "jev-test",
    },
    body: rawBody ?? JSON.stringify(body),
  });
}

/** Fake Jev response: one Noul answer per `cand_<index>` entry. */
function jevFetch(
  answers: Record<string, number>,
  init?: { status?: number; retryAfter?: string },
): SafeFetchFn {
  return async () =>
    new Response(
      JSON.stringify({
        model: "jev-test",
        answers: Object.fromEntries(
          Object.entries(answers).map(([id, noul]) => [
            id,
            { type: "noul", noul },
          ]),
        ),
      }),
      {
        status: init?.status ?? 200,
        headers: {
          "content-type": "application/json",
          ...(init?.retryAfter ? { "retry-after": init.retryAfter } : {}),
        },
      },
    );
}

/** Fake OpenAI-compatible decision reply carrying `content` as model text. */
function chatReply(content: string, status = 200): Response {
  return new Response(JSON.stringify({ choices: [{ message: { content } }] }), {
    status,
    headers: { "content-type": "application/json" },
  });
}

function deps(overrides: Partial<JevDeps> = {}): JevDeps {
  return {
    resolveFn: null,
    env: { OPENCODE_API_KEY: "test-key" },
    searchCandidates: async () => CANDIDATES,
    ...overrides,
  };
}

describe("handleJev", () => {
  test("200 ranks candidates by Jev probability and returns the top limit", async () => {
    const res = await handleJev(
      req({ songs: SONGS, limit: 2 }),
      deps({
        fetchFn: jevFetch({ cand_0: 0.2, cand_1: 0.9, cand_2: 0.5 }),
      }),
    );
    expect(res.status).toBe(200);
    expect(res.headers.get("X-Request-Id")).toBe("jev-test");
    expect(res.headers.get("Cache-Control")).toContain("no-store");
    const body = (await res.json()) as {
      data: Array<{
        id: string;
        title: string;
        artists: string | null;
        score: number;
      }>;
      page: { next: null };
      warnings: unknown[];
    };
    expect(body.data).toEqual([
      { id: "b", title: "Bravo", artists: "B", score: 0.9 },
      { id: "c", title: "Charlie", artists: "C", score: 0.5 },
    ]);
    expect(body.page.next).toBeNull();
    expect(body.warnings).toEqual([]);
  });

  test("defaults to 5 recommendations", async () => {
    const res = await handleJev(
      req({ songs: SONGS }),
      deps({
        fetchFn: jevFetch({
          cand_0: 0.1,
          cand_1: 0.2,
          cand_2: 0.3,
          cand_3: 0.4,
          cand_4: 0.5,
          cand_5: 0.6,
        }),
      }),
    );
    expect(res.status).toBe(200);
    const body = (await res.json()) as { data: unknown[] };
    expect(body.data).toHaveLength(DEFAULT_JEV_LIMIT);
  });

  test("forwards state, model, bearer key, and one Noul per candidate", async () => {
    let sent: {
      state?: { recently_played?: string[] };
      model?: string;
      questions?: Record<string, { type?: string; instructions?: unknown }>;
    } = {};
    const captured: { authorization: string | null } = { authorization: null };
    const res = await handleJev(
      req({ songs: SONGS }),
      deps({
        fetchFn: async (_input, init) => {
          if (init?.body && typeof init.body === "string") {
            sent = JSON.parse(init.body);
          }
          captured.authorization = new Headers(init?.headers).get(
            "authorization",
          );
          return new Response(
            JSON.stringify({
              answers: Object.fromEntries(
                CANDIDATES.map((_, i) => [
                  `cand_${i}`,
                  { type: "noul", noul: 0.5 },
                ]),
              ),
            }),
            { status: 200, headers: { "content-type": "application/json" } },
          );
        },
      }),
    );
    expect(res.status).toBe(200);
    expect(sent.model).toBe(DEFAULT_JEV_MODEL);
    expect(sent.state?.recently_played).toEqual(SONGS);
    expect(Object.keys(sent.questions ?? {})).toHaveLength(CANDIDATES.length);
    expect(sent.questions?.cand_0?.type).toBe("noul");
    expect(captured.authorization).toBe("Bearer test-key");
  });

  test("honors JEV_MODEL and JEV_URL overrides", async () => {
    let model: string | undefined;
    const res = await handleJev(
      req({ songs: SONGS }),
      deps({
        env: {
          OPENCODE_API_KEY: "test-key",
          JEV_MODEL: "jev-1.14",
          JEV_URL: "https://opencode.ai/inference/systemone/v1/systemone",
        },
        fetchFn: async (_input, init) => {
          if (init?.body && typeof init.body === "string") {
            model = (JSON.parse(init.body) as { model?: string }).model;
          }
          return new Response(
            JSON.stringify({ answers: { cand_0: { noul: 0.8 } } }),
            { status: 200, headers: { "content-type": "application/json" } },
          );
        },
      }),
    );
    expect(res.status).toBe(200);
    expect(model).toBe("jev-1.14");
  });

  test("drops unplayed candidates that Jev did not score and warns", async () => {
    const res = await handleJev(
      req({ songs: SONGS, limit: 5 }),
      deps({ fetchFn: jevFetch({ cand_0: 0.8, cand_1: 0.7 }) }),
    );
    expect(res.status).toBe(200);
    const body = (await res.json()) as {
      data: unknown[];
      warnings: Array<{ code?: string; message: string }>;
    };
    expect(body.data).toHaveLength(2);
    expect(body.warnings[0]?.code).toBe("few_recommendations");
  });

  test("400 invalid_jev_body unless exactly 10 songs are sent", async () => {
    const res = await handleJev(
      req({ songs: SONGS.slice(0, 9) }),
      deps({ fetchFn: jevFetch({}) }),
    );
    expect(res.status).toBe(400);
    const body = (await res.json()) as {
      error: { code: string; hint: string; status: number };
    };
    expect(body.error.code).toBe("invalid_jev_body");
    expect(body.error.status).toBe(400);
    expect(body.error.hint).toContain("10");
  });

  test("400 invalid_jev_body on an out-of-range limit", async () => {
    const res = await handleJev(
      req({ songs: SONGS, limit: 11 }),
      deps({ fetchFn: jevFetch({}) }),
    );
    expect(res.status).toBe(400);
    const body = (await res.json()) as { error: { code: string } };
    expect(body.error.code).toBe("invalid_jev_body");
  });

  test("400 invalid_body on malformed JSON", async () => {
    const res = await handleJev(
      req(null, "{not json"),
      deps({ fetchFn: jevFetch({}) }),
    );
    expect(res.status).toBe(400);
    const body = (await res.json()) as { error: { code: string } };
    expect(body.error.code).toBe("invalid_body");
  });

  test("503 jev_unavailable when OPENCODE_API_KEY is missing", async () => {
    let called = false;
    const res = await handleJev(
      req({ songs: SONGS }),
      deps({
        env: {},
        fetchFn: async () => {
          called = true;
          return new Response("{}", {
            status: 200,
            headers: { "content-type": "application/json" },
          });
        },
      }),
    );
    expect(res.status).toBe(503);
    expect(called).toBe(false);
    const body = (await res.json()) as {
      error: { code: string; hint: string };
    };
    expect(body.error.code).toBe("jev_unavailable");
    expect(body.error.hint).toContain("OPENCODE_API_KEY");
  });

  test("502 recommend_no_candidates when the search pool is empty", async () => {
    const res = await handleJev(
      req({ songs: SONGS }),
      deps({ searchCandidates: async () => [] }),
    );
    expect(res.status).toBe(502);
    const body = (await res.json()) as { error: { code: string } };
    expect(body.error.code).toBe("recommend_no_candidates");
  });

  test("504 upstream_timeout when the candidate search times out", async () => {
    const res = await handleJev(
      req({ songs: SONGS }),
      deps({
        searchCandidates: async () => {
          throw Object.assign(new Error("timed out"), { name: "TimeoutError" });
        },
      }),
    );
    expect(res.status).toBe(504);
    const body = (await res.json()) as { error: { code: string } };
    expect(body.error.code).toBe("upstream_timeout");
  });

  test("504 upstream_timeout when the Jev call times out", async () => {
    const res = await handleJev(
      req({ songs: SONGS }),
      deps({
        fetchFn: async () => {
          throw Object.assign(new Error("timed out"), { name: "TimeoutError" });
        },
      }),
    );
    expect(res.status).toBe(504);
    const body = (await res.json()) as { error: { code: string } };
    expect(body.error.code).toBe("upstream_timeout");
  });

  test("502 upstream_degraded on a 500 from Jev", async () => {
    const res = await handleJev(
      req({ songs: SONGS }),
      deps({ fetchFn: jevFetch({}, { status: 500 }) }),
    );
    expect(res.status).toBe(502);
    const body = (await res.json()) as { error: { code: string } };
    expect(body.error.code).toBe("upstream_degraded");
  });

  test("502 jev_auth_error on a 401 from Jev", async () => {
    const res = await handleJev(
      req({ songs: SONGS }),
      deps({ fetchFn: jevFetch({}, { status: 401 }) }),
    );
    expect(res.status).toBe(502);
    const body = (await res.json()) as { error: { code: string } };
    expect(body.error.code).toBe("jev_auth_error");
  });

  test("429 rate_limited preserves the upstream Retry-After", async () => {
    const res = await handleJev(
      req({ songs: SONGS }),
      deps({ fetchFn: jevFetch({}, { status: 429, retryAfter: "12" }) }),
    );
    expect(res.status).toBe(429);
    expect(res.headers.get("Retry-After")).toBe("12");
    const body = (await res.json()) as { error: { code: string } };
    expect(body.error.code).toBe("rate_limited");
  });

  test("502 jev_invalid_output when no candidate answers come back", async () => {
    const res = await handleJev(
      req({ songs: SONGS }),
      deps({ fetchFn: jevFetch({}) }),
    );
    expect(res.status).toBe(502);
    const body = (await res.json()) as { error: { code: string } };
    expect(body.error.code).toBe("jev_invalid_output");
  });

  const DECISION_ENV = { DECISION_MODEL_URL: "https://model.example" };

  test("provider=decision ranks via the decision endpoint and excludes prior picks", async () => {
    const captured: Array<{
      messages: Array<{ role: string; content: string }>;
      reasoning_effort?: string;
    }> = [];
    const replies = [
      '{"decision":"c1","confidence":0.9,"reason":"similar"}',
      '{"decision":"c0","confidence":0.8,"reason":"next"}',
    ];
    let call = 0;
    const res = await handleJev(
      req({ songs: SONGS, limit: 2, provider: "decision" }),
      deps({
        env: DECISION_ENV,
        fetchFn: async (_input, init) => {
          captured.push(
            JSON.parse(String(init?.body)) as {
              messages: Array<{ role: string; content: string }>;
              reasoning_effort?: string;
            },
          );
          const content = replies[call] ?? "{}";
          call += 1;
          return chatReply(content);
        },
      }),
    );
    expect(res.status).toBe(200);
    const body = (await res.json()) as {
      data: Array<{ title: string; score: number }>;
      warnings: unknown[];
    };
    expect(body.data.map((item) => item.title)).toEqual(["Bravo", "Alpha"]);
    expect(body.data[0]?.score).toBe(0.9);
    expect(captured).toHaveLength(2);
    expect(captured[0]?.reasoning_effort).toBe("none");
    const firstSystem = captured[0]?.messages[0]?.content ?? "";
    expect(firstSystem).toContain("Allowed decisions: c0, c1, c2, c3, c4, c5");
    const secondUser = captured[1]?.messages[1]?.content ?? "";
    expect(secondUser).toContain("c0. Alpha — A");
    expect(secondUser).not.toContain("Bravo — B");
    expect(body.warnings).toEqual([]);
  });

  test("provider=decision returns 503 decision_unavailable when unconfigured", async () => {
    let called = false;
    const res = await handleJev(
      req({ songs: SONGS, provider: "decision" }),
      deps({
        env: {},
        fetchFn: async () => {
          called = true;
          return chatReply("{}");
        },
      }),
    );
    expect(res.status).toBe(503);
    expect(called).toBe(false);
    const body = (await res.json()) as { error: { code: string } };
    expect(body.error.code).toBe("decision_unavailable");
  });

  test("auto falls back to Jev when the configured decision backend fails", async () => {
    const res = await handleJev(
      req({ songs: SONGS, limit: 2 }),
      deps({
        env: {
          DECISION_MODEL_URL: "https://model.example",
          OPENCODE_API_KEY: "k",
        },
        fetchFn: async (input) => {
          if (input.includes("model.example")) {
            return new Response("{}", {
              status: 500,
              headers: { "content-type": "application/json" },
            });
          }
          return new Response(
            JSON.stringify({
              answers: {
                cand_0: { noul: 0.9 },
                cand_1: { noul: 0.2 },
              },
            }),
            { status: 200, headers: { "content-type": "application/json" } },
          );
        },
      }),
    );
    expect(res.status).toBe(200);
    const body = (await res.json()) as {
      data: Array<{ title: string }>;
      warnings: Array<{ code?: string }>;
    };
    expect(body.data.map((item) => item.title)).toEqual(["Alpha", "Bravo"]);
    expect(body.warnings.map((w) => w.code)).toContain("decision_fallback");
  });

  test("decision backend returns partial picks when it times out mid-run", async () => {
    let call = 0;
    const res = await handleJev(
      req({ songs: SONGS, limit: 3, provider: "decision" }),
      deps({
        env: DECISION_ENV,
        fetchFn: async () => {
          const current = call;
          call += 1;
          if (current === 0) {
            return chatReply('{"decision":"c0","confidence":0.7}');
          }
          throw Object.assign(new Error("timed out"), { name: "TimeoutError" });
        },
      }),
    );
    expect(res.status).toBe(200);
    const body = (await res.json()) as {
      data: Array<{ title: string }>;
      warnings: Array<{ code?: string }>;
    };
    expect(body.data.map((item) => item.title)).toEqual(["Alpha"]);
    expect(body.warnings.map((w) => w.code)).toContain("decision_partial");
  });
});
