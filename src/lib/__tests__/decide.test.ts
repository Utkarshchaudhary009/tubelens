import { describe, expect, test } from "bun:test";
import { NextRequest } from "next/server";
import {
  DEFAULT_DECISION_OPTIONS,
  type DecideDeps,
  handleDecide,
} from "../decide";
import type { SafeFetchFn } from "../safe-fetch";

function req(body: unknown, rawBody?: string): NextRequest {
  return new NextRequest("http://localhost/api/v1/decide", {
    method: "POST",
    headers: {
      "content-type": "application/json",
      "x-request-id": "decide-test",
    },
    body: rawBody ?? JSON.stringify(body),
  });
}

/** Fake OpenAI-compatible response carrying `content` as the model text. */
function chatFetch(
  content: string,
  init?: { status?: number; capture?: (body: unknown) => void },
): SafeFetchFn {
  return async (_input, requestInit) => {
    if (init?.capture && typeof requestInit?.body === "string") {
      init.capture(JSON.parse(requestInit.body));
    }
    return new Response(
      JSON.stringify({ choices: [{ message: { content } }] }),
      {
        status: init?.status ?? 200,
        headers: { "content-type": "application/json" },
      },
    );
  };
}

function deps(overrides: Partial<DecideDeps> = {}): DecideDeps {
  return {
    resolveFn: null,
    resolveBase: async () => "https://model.example",
    env: {},
    ...overrides,
  };
}

describe("handleDecide", () => {
  test("200 returns the canonical option and strips code fences", async () => {
    const res = await handleDecide(
      req({ input: "Is this safe?", options: ["allow", "block"] }),
      deps({
        fetchFn: chatFetch(
          '```json\n{"decision":"ALLOW","confidence":0.91,"reason":"benign"}\n```',
        ),
      }),
    );
    expect(res.status).toBe(200);
    expect(res.headers.get("X-Request-Id")).toBe("decide-test");
    expect(res.headers.get("Cache-Control")).toContain("no-store");
    const body = (await res.json()) as {
      data: { decision: string; confidence: number | null; reason: string };
      page: { next: null };
      warnings: unknown[];
    };
    expect(body.data).toEqual({
      decision: "allow",
      confidence: 0.91,
      reason: "benign",
    });
    expect(body.page.next).toBeNull();
    expect(body.warnings).toEqual([]);
  });

  test("uses default options and forwards a constrained prompt", async () => {
    let sent: {
      model?: string;
      messages?: Array<{ role: string; content: string }>;
    } = {};
    const res = await handleDecide(
      req({ input: "Will it rain?" }),
      deps({
        env: { DECISION_MODEL_ID: "qwen3:0.6b" },
        fetchFn: chatFetch(
          '{"decision":"uncertain","confidence":0.4,"reason":"unknown"}',
          {
            capture: (body) => {
              sent = body as typeof sent;
            },
          },
        ),
      }),
    );
    expect(res.status).toBe(200);
    const body = (await res.json()) as {
      data: { decision: string; confidence: number | null };
    };
    expect(body.data.decision).toBe("uncertain");
    expect(sent.model).toBe("qwen3:0.6b");
    expect(sent.messages?.[0]?.content).toContain(
      DEFAULT_DECISION_OPTIONS.join(", "),
    );
  });

  test("confidence is null when the model omits it", async () => {
    const res = await handleDecide(
      req({ input: "x", options: ["yes", "no"] }),
      deps({ fetchFn: chatFetch('{"decision":"yes","reason":"ok"}') }),
    );
    expect(res.status).toBe(200);
    const body = (await res.json()) as {
      data: { confidence: number | null };
    };
    expect(body.data.confidence).toBeNull();
  });

  test("accepts a numeric-string confidence from small models", async () => {
    const res = await handleDecide(
      req({ input: "x", options: ["yes", "no"] }),
      deps({
        fetchFn: chatFetch(
          '{"decision":"yes","confidence":"0.72","reason":"ok"}',
        ),
      }),
    );
    expect(res.status).toBe(200);
    const body = (await res.json()) as {
      data: { confidence: number | null };
    };
    expect(body.data.confidence).toBe(0.72);
  });

  test("400 invalid_decision_input on empty input", async () => {
    const res = await handleDecide(
      req({ input: "   " }),
      deps({ fetchFn: chatFetch("{}") }),
    );
    expect(res.status).toBe(400);
    const body = (await res.json()) as {
      error: { code: string; hint: string; status: number };
    };
    expect(body.error.code).toBe("invalid_decision_input");
    expect(body.error.status).toBe(400);
    expect(body.error.hint.length).toBeGreaterThan(0);
  });

  test("400 invalid_decision_input on over-long input", async () => {
    const res = await handleDecide(
      req({ input: "x".repeat(2001) }),
      deps({ fetchFn: chatFetch("{}") }),
    );
    expect(res.status).toBe(400);
    const body = (await res.json()) as { error: { code: string } };
    expect(body.error.code).toBe("invalid_decision_input");
  });

  test("400 invalid_decision_options when options are out of bounds", async () => {
    const res = await handleDecide(
      req({ input: "x", options: Array.from({ length: 21 }, () => "a") }),
      deps({ fetchFn: chatFetch("{}") }),
    );
    expect(res.status).toBe(400);
    const body = (await res.json()) as { error: { code: string } };
    expect(body.error.code).toBe("invalid_decision_options");
  });

  test("400 invalid_body on malformed JSON", async () => {
    const res = await handleDecide(
      req(null, "{not json"),
      deps({ fetchFn: chatFetch("{}") }),
    );
    expect(res.status).toBe(400);
    const body = (await res.json()) as { error: { code: string } };
    expect(body.error.code).toBe("invalid_body");
  });

  test("503 decision_unavailable when no slot or env URL exists", async () => {
    const res = await handleDecide(
      req({ input: "x" }),
      deps({ resolveBase: async () => undefined }),
    );
    expect(res.status).toBe(503);
    const body = (await res.json()) as {
      error: { code: string; hint: string; status: number };
    };
    expect(body.error.code).toBe("decision_unavailable");
    expect(body.error.status).toBe(503);
    expect(body.error.hint).toContain("decision-tunnel-test");
  });

  test("502 decision_invalid_output when the decision is not an option", async () => {
    const res = await handleDecide(
      req({ input: "x", options: ["allow", "block"] }),
      deps({
        fetchFn: chatFetch(
          '{"decision":"maybe","confidence":0.5,"reason":"unsure"}',
        ),
      }),
    );
    expect(res.status).toBe(502);
    const body = (await res.json()) as { error: { code: string } };
    expect(body.error.code).toBe("decision_invalid_output");
  });

  test("502 decision_invalid_output when the content is not JSON", async () => {
    const res = await handleDecide(
      req({ input: "x" }),
      deps({ fetchFn: chatFetch("I think the answer is yes.") }),
    );
    expect(res.status).toBe(502);
    const body = (await res.json()) as { error: { code: string } };
    expect(body.error.code).toBe("decision_invalid_output");
  });

  test("504 upstream_timeout when the model call times out", async () => {
    const res = await handleDecide(
      req({ input: "x" }),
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

  test("502 upstream_degraded on a non-ok upstream response", async () => {
    const res = await handleDecide(
      req({ input: "x" }),
      deps({ fetchFn: chatFetch("", { status: 500 }) }),
    );
    expect(res.status).toBe(502);
    const body = (await res.json()) as { error: { code: string } };
    expect(body.error.code).toBe("upstream_degraded");
  });

  test("429 rate_limited preserves Retry-After", async () => {
    const res = await handleDecide(
      req({ input: "x" }),
      deps({ fetchFn: chatFetch("", { status: 429 }) }),
    );
    expect(res.status).toBe(429);
    expect(res.headers.get("Retry-After")).toBe("30");
    const body = (await res.json()) as { error: { code: string } };
    expect(body.error.code).toBe("rate_limited");
  });
});
