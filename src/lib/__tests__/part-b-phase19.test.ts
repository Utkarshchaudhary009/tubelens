// Phase 19: structured request logs + centralized redaction.
//
// Proves every pipeline outcome emits one bounded JSON record correlated to
// X-Request-Id with safe auth/rate-limit/cache/upstream/error fields, and
// that fake secrets pasted into headers, cookies, request ids, or thrown
// errors never reach the log stream.

import { afterEach, describe, expect, test } from "bun:test";
import { NextRequest, NextResponse } from "next/server";
import type { AuthProvider } from "../auth";
import { successResponse } from "../envelope";
import { errorResponse } from "../errors";
import {
  buildRequestLogRecord,
  classifyUpstreamStatus,
  emitRequestLog,
  inspectResponseForLog,
  logLevelForStatus,
  type RequestLogFields,
  type RequestLogRecord,
  resetLogSink,
  setLogSink,
} from "../logging";
import {
  noopObservabilityProvider,
  resetObservabilityProvider,
  setObservabilityProvider,
} from "../observability";
import { withRequestContext } from "../pipeline";
import { FREE_ENTITLEMENTS } from "../product";
import { buildRequestContext } from "../request-context";

// Leak needle: appears in a log record only when redaction fails.
const MARKER = "FakeExampleKey1234567890";

// Fake secrets assembled by concatenation so no secret-shaped literal sits
// in this file (repo-wide secret scan stays green).
const FAKE_AK = ["ak", "test", MARKER].join("_");
// biome-ignore lint/style/useTemplate: concatenation is the fixture hygiene.
const FAKE_BEARER = "Bearer " + MARKER;
// biome-ignore lint/style/useTemplate: concatenation is the fixture hygiene.
const FAKE_COOKIE = "session=" + MARKER;

function capture(): RequestLogRecord[] {
  const logs: RequestLogRecord[] = [];
  setLogSink((record) => {
    logs.push(record);
  });
  return logs;
}

function req(
  url: string,
  requestId?: string,
  extra?: Record<string, string>,
): NextRequest {
  const headers = new Headers(extra);
  if (requestId !== undefined) {
    headers.set("x-request-id", requestId);
  }
  return new NextRequest(url, { headers });
}

function baseFields(
  overrides: Partial<RequestLogFields> = {},
): RequestLogFields {
  return {
    requestId: "req-1",
    route: "search",
    endpointClass: "search",
    status: 200,
    latencyMs: 42,
    authType: "anonymous",
    rateLimitResult: "allowed",
    cacheResult: "miss",
    upstreamStatus: "ok",
    ...overrides,
  };
}

afterEach(() => {
  resetLogSink();
  resetObservabilityProvider();
});

describe("structured request log record (Phase 19)", () => {
  test("builds an allowlisted record with every bounded field", () => {
    const record = buildRequestLogRecord(
      baseFields({
        authType: "user",
        rateLimitResult: "rejected",
        cacheResult: "hit",
        upstreamStatus: "timeout",
        errorCode: "upstream_timeout",
        operation: "videos.get",
        tier: "pro",
        traceId: "trace-1",
        status: 504,
        latencyMs: 120,
      }),
    );
    expect(record).toEqual({
      level: "error",
      event: "request",
      requestId: "req-1",
      route: "search",
      endpointClass: "search",
      status: 504,
      latencyMs: 120,
      authType: "user",
      rateLimitResult: "rejected",
      cacheResult: "hit",
      upstreamStatus: "timeout",
      errorCode: "upstream_timeout",
      operation: "videos.get",
      tier: "pro",
      traceId: "trace-1",
    });
  });

  test("invalid enums, statuses, and latencies fall back to safe bounds", () => {
    const record = buildRequestLogRecord({
      requestId: "req-1",
      route: "search",
      endpointClass: "search",
      status: 9999,
      latencyMs: Number.POSITIVE_INFINITY,
      authType: "root" as never,
      rateLimitResult: "maybe" as never,
      cacheResult: "fresh" as never,
      upstreamStatus: "down" as never,
    });
    expect(record.status).toBe(0);
    expect(record.latencyMs).toBe(0);
    expect(record.authType).toBe("unknown");
    expect(record.rateLimitResult).toBe("unknown");
    expect(record.cacheResult).toBe("unknown");
    expect(record.upstreamStatus).toBe("unknown");
    expect(record.level).toBe("info");
    expect(
      buildRequestLogRecord(baseFields({ latencyMs: 9_999_999 })).latencyMs,
    ).toBe(600_000);
    expect(buildRequestLogRecord(baseFields({ latencyMs: -5 })).latencyMs).toBe(
      0,
    );
    expect(buildRequestLogRecord(baseFields({ status: 42 })).status).toBe(0);
  });

  test("malformed error codes never echo free text", () => {
    for (const bad of [
      "Not A Code",
      "Bearer FakeToken123",
      "a".repeat(200),
      "",
      "__proto__",
      ["sk", "live", "abcdef123456"].join("_"),
    ]) {
      expect(
        buildRequestLogRecord(baseFields({ errorCode: bad })).errorCode,
      ).toBe("unknown");
    }
    expect(
      buildRequestLogRecord(
        baseFields({ errorCode: "missing_security_config" }),
      ).errorCode,
    ).toBe("missing_security_config");
    expect(buildRequestLogRecord(baseFields()).errorCode).toBeUndefined();
  });

  test("strings are scrubbed and length-bounded", () => {
    const record = buildRequestLogRecord(
      baseFields({
        requestId: FAKE_AK,
        route: "r".repeat(500),
        endpointClass: "e".repeat(500),
        operation: "o".repeat(500),
        tier: "t".repeat(100),
        traceId: "x".repeat(500),
      }),
    );
    expect(record.requestId).toBe("[REDACTED]");
    expect(JSON.stringify(record)).not.toContain(MARKER);
    expect(record.route).toHaveLength(128);
    expect(record.endpointClass).toHaveLength(128);
    expect(record.operation).toHaveLength(128);
    expect(record.tier).toHaveLength(32);
    expect(record.traceId).toHaveLength(128);
    expect(buildRequestLogRecord(baseFields({ route: "   " })).route).toBe(
      "unknown",
    );
    expect(buildRequestLogRecord(baseFields({ requestId: "" })).requestId).toBe(
      "unknown",
    );
  });

  test("level derives from HTTP status", () => {
    expect(logLevelForStatus(199)).toBe("info");
    expect(logLevelForStatus(200)).toBe("info");
    expect(logLevelForStatus(302)).toBe("info");
    expect(logLevelForStatus(400)).toBe("warn");
    expect(logLevelForStatus(429)).toBe("warn");
    expect(logLevelForStatus(500)).toBe("error");
    expect(logLevelForStatus(503)).toBe("error");
  });

  test("upstream status classifies stale, timeouts, 5xx, 2xx, and others", () => {
    expect(classifyUpstreamStatus(200, undefined, "miss")).toBe("ok");
    expect(classifyUpstreamStatus(200, undefined, "hit")).toBe("ok");
    expect(classifyUpstreamStatus(200, undefined, "stale")).toBe("error");
    expect(classifyUpstreamStatus(502, "upstream_degraded", "miss")).toBe(
      "error",
    );
    expect(classifyUpstreamStatus(504, undefined, "unknown")).toBe("timeout");
    expect(classifyUpstreamStatus(500, "upstream_timeout", "unknown")).toBe(
      "timeout",
    );
    expect(classifyUpstreamStatus(400, "invalid_video_id", "unknown")).toBe(
      "unknown",
    );
    expect(classifyUpstreamStatus(429, "rate_limited", "unknown")).toBe(
      "unknown",
    );
  });

  test("emitRequestLog writes once and swallows a throwing sink", () => {
    const logs = capture();
    const record = emitRequestLog(baseFields());
    expect(logs).toEqual([record]);
    setLogSink(() => {
      throw new Error("sink down");
    });
    expect(() => emitRequestLog(baseFields())).not.toThrow();
    const fallback = emitRequestLog(null as never);
    expect(fallback.requestId).toBe("unknown");
    expect(fallback.level).toBe("error");
  });

  test("emitRequestLog swallows an async sink rejection", async () => {
    setLogSink(async () => {
      throw new Error("async sink down");
    });
    const record = emitRequestLog(baseFields());
    await new Promise((resolve) => setTimeout(resolve, 5));
    expect(record.requestId).toBe("req-1");
  });

  test("default sink stays silent under test env", () => {
    const original = console.log;
    let calls = 0;
    console.log = () => {
      calls += 1;
    };
    try {
      resetLogSink();
      emitRequestLog(baseFields());
    } finally {
      console.log = original;
    }
    expect(calls).toBe(0);
  });
});

describe("response inspection for log fields (Phase 19)", () => {
  test("extracts error code, cache hit/miss, and stale warnings", async () => {
    const hit = successResponse({ ok: true }, { requestId: "r", cached: true });
    expect(await inspectResponseForLog(hit)).toEqual({ cacheResult: "hit" });
    const miss = successResponse(
      { ok: true },
      { requestId: "r", cached: false },
    );
    expect(await inspectResponseForLog(miss)).toEqual({ cacheResult: "miss" });
    const stale = successResponse(
      { ok: true },
      {
        requestId: "r",
        cached: true,
        warnings: [{ code: "stale_served", message: "Stale copy served." }],
      },
    );
    expect(await inspectResponseForLog(stale)).toEqual({
      cacheResult: "stale",
    });
    const err = errorResponse("r", {
      code: "upstream_degraded",
      message: "Upstream failed.",
      hint: "Retry shortly.",
      status: 502,
    });
    expect(await inspectResponseForLog(err)).toEqual({
      errorCode: "upstream_degraded",
      cacheResult: "unknown",
    });
  });

  test("non-JSON, empty, and oversized bodies degrade to unknown", async () => {
    const text = new NextResponse("not json", {
      status: 200,
      headers: { "content-type": "text/plain" },
    });
    expect(await inspectResponseForLog(text)).toEqual({
      cacheResult: "unknown",
    });
    const empty = new NextResponse(null, { status: 204 });
    expect(await inspectResponseForLog(empty)).toEqual({
      cacheResult: "unknown",
    });
    const huge = successResponse(
      { blob: "x".repeat(70 * 1024) },
      { requestId: "r", cached: true },
    );
    expect(await inspectResponseForLog(huge)).toEqual({
      cacheResult: "unknown",
    });
  });

  test("a stalled body stream times out to unknown instead of hanging", async () => {
    const stuck = new NextResponse(
      new ReadableStream({
        start() {
          // Never enqueue or close: reader.read() stays pending.
        },
      }),
      { status: 200, headers: { "content-type": "application/json" } },
    );
    const started = Date.now();
    expect(await inspectResponseForLog(stuck)).toEqual({
      cacheResult: "unknown",
    });
    expect(Date.now() - started).toBeLessThan(1_000);
  });
});

describe("pipeline structured logs (Phase 19)", () => {
  test("anonymous success logs bounded fields correlated to request id", async () => {
    const logs = capture();
    const run = withRequestContext(
      async (_r, ctx) =>
        successResponse({ ok: true }, { requestId: ctx.requestId }),
      {},
      "health",
    );
    const res = await run(req("http://x/api/v1/health", "log-anon-1"));
    expect(res.status).toBe(200);
    expect(res.headers.get("X-Request-Id")).toBe("log-anon-1");
    expect(logs).toHaveLength(1);
    const record = logs[0];
    expect(record).toMatchObject({
      level: "info",
      event: "request",
      requestId: "log-anon-1",
      route: "health",
      endpointClass: "health",
      status: 200,
      authType: "anonymous",
      rateLimitResult: "allowed",
      cacheResult: "miss",
      upstreamStatus: "ok",
      operation: "health.check",
      tier: "free",
      traceId: "log-anon-1",
    });
    expect(typeof record?.latencyMs).toBe("number");
    expect(record?.latencyMs ?? -1).toBeGreaterThanOrEqual(0);
    const body = (await res.json()) as { meta: { requestId: string } };
    expect(body.meta.requestId).toBe(record?.requestId);
  });

  test("authenticated user and API-key requests log their auth type", async () => {
    const logs = capture();
    const userProvider: AuthProvider = {
      resolve: () => ({
        type: "user",
        authenticated: true,
        userId: "user_1",
      }),
    };
    const userRun = withRequestContext(
      async (_r, ctx) =>
        successResponse({ ok: true }, { requestId: ctx.requestId }),
      { auth: userProvider },
      "me",
    );
    await userRun(req("http://x/api/v1/me", "log-user-1"));
    expect(logs[0]?.authType).toBe("user");
    expect(logs[0]?.requestId).toBe("log-user-1");

    const keyProvider: AuthProvider = {
      resolve: () => ({
        type: "api_key",
        authenticated: true,
        userId: "user_1",
        keyId: "key_1",
        scopes: ["search:read"],
      }),
    };
    const keyRun = withRequestContext(
      async (_r, ctx) =>
        successResponse({ ok: true }, { requestId: ctx.requestId }),
      { auth: keyProvider },
      "me",
    );
    await keyRun(req("http://x/api/v1/me", "log-key-1"));
    expect(logs[1]?.authType).toBe("api_key");
    expect(logs[1]?.requestId).toBe("log-key-1");
  });

  test("rate-limited request logs 429 with rejected result and code", async () => {
    const logs = capture();
    const run = withRequestContext(
      async (_r, ctx) =>
        successResponse({ ok: true }, { requestId: ctx.requestId }),
      {
        rateLimit: {
          check: () => ({
            allowed: false,
            limit: 1,
            remaining: 0,
            reset: 123,
            retryAfter: 5,
          }),
        },
      },
      "search",
    );
    const res = await run(req("http://x/api/v1/search?q=x", "log-rl-1"));
    expect(res.status).toBe(429);
    expect(logs).toHaveLength(1);
    expect(logs[0]).toMatchObject({
      level: "warn",
      requestId: "log-rl-1",
      status: 429,
      errorCode: "rate_limited",
      rateLimitResult: "rejected",
      cacheResult: "unknown",
      upstreamStatus: "unknown",
    });
  });

  test("invalid-input response logs its safe validation error code", async () => {
    const logs = capture();
    const run = withRequestContext(
      async (_r, ctx) =>
        errorResponse(ctx.requestId, {
          code: "invalid_video_id",
          message: "Invalid video id.",
          hint: "Pass an 11-character video id.",
          status: 400,
        }),
      {},
      "videos.get",
    );
    const res = await run(req("http://x/api/v1/videos/bad", "log-400-1"));
    expect(res.status).toBe(400);
    expect(logs[0]).toMatchObject({
      level: "warn",
      requestId: "log-400-1",
      status: 400,
      errorCode: "invalid_video_id",
      cacheResult: "unknown",
      upstreamStatus: "unknown",
    });
  });

  test("upstream error and timeout responses log matching fields", async () => {
    const logs = capture();
    const degraded = withRequestContext(
      async (_r, ctx) =>
        errorResponse(ctx.requestId, {
          code: "upstream_degraded",
          message: "Upstream failed.",
          hint: "Retry shortly.",
          status: 502,
        }),
      {},
      "videos.get",
    );
    await degraded(req("http://x/api/v1/videos/abc", "log-502-1"));
    expect(logs[0]).toMatchObject({
      level: "error",
      requestId: "log-502-1",
      status: 502,
      errorCode: "upstream_degraded",
      upstreamStatus: "error",
    });

    const timedOut = withRequestContext(
      async (_r, ctx) =>
        errorResponse(ctx.requestId, {
          code: "upstream_timeout",
          message: "Upstream timed out.",
          hint: "Retry shortly.",
          status: 504,
        }),
      {},
      "videos.get",
    );
    await timedOut(req("http://x/api/v1/videos/abc", "log-504-1"));
    expect(logs[1]).toMatchObject({
      level: "error",
      requestId: "log-504-1",
      status: 504,
      errorCode: "upstream_timeout",
      upstreamStatus: "timeout",
    });
  });

  test("cache hits and stale-served copies log cache + upstream status", async () => {
    const logs = capture();
    const hit = withRequestContext(
      async (_r, ctx) =>
        successResponse(
          { ok: true },
          { requestId: ctx.requestId, cached: true },
        ),
      {},
      "videos.get",
    );
    await hit(req("http://x/api/v1/videos/abc", "log-hit-1"));
    expect(logs[0]).toMatchObject({
      level: "info",
      requestId: "log-hit-1",
      cacheResult: "hit",
      upstreamStatus: "ok",
    });

    const stale = withRequestContext(
      async (_r, ctx) =>
        successResponse(
          { ok: true },
          {
            requestId: ctx.requestId,
            cached: true,
            warnings: [{ code: "stale_served", message: "Stale copy served." }],
          },
        ),
      {},
      "videos.get",
    );
    await stale(req("http://x/api/v1/videos/abc", "log-stale-1"));
    expect(logs[1]).toMatchObject({
      level: "info",
      requestId: "log-stale-1",
      cacheResult: "stale",
      upstreamStatus: "error",
    });
  });

  test("oversized responses stay readable and log unknown cache state", async () => {
    const logs = capture();
    const blob = "x".repeat(70 * 1024);
    const run = withRequestContext(
      async (_r, ctx) =>
        successResponse({ blob }, { requestId: ctx.requestId, cached: true }),
      {},
      "videos.get",
    );
    const res = await run(req("http://x/api/v1/videos/abc", "log-huge-1"));
    expect(res.status).toBe(200);
    const body = (await res.json()) as { data?: { blob?: string } };
    expect(body.data?.blob).toBe(blob);
    expect(logs[0]).toMatchObject({
      requestId: "log-huge-1",
      status: 200,
      cacheResult: "unknown",
      upstreamStatus: "ok",
    });
  });

  test("handler throw logs internal error record without leaking secrets", async () => {
    const logs = capture();
    const run = withRequestContext(
      async () => {
        throw new Error(`upstream said ${FAKE_BEARER} and ${FAKE_AK}`);
      },
      {},
      "videos.get",
    );
    const res = await run(req("http://x/api/v1/videos/abc", "log-throw-1"));
    expect(res.status).toBe(500);
    expect(logs).toHaveLength(1);
    expect(logs[0]).toMatchObject({
      level: "error",
      requestId: "log-throw-1",
      status: 500,
      errorCode: "internal",
      upstreamStatus: "error",
    });
    expect(JSON.stringify(logs[0])).not.toContain(MARKER);
  });

  test("secret-bearing headers and cookies never reach the log record", async () => {
    const logs = capture();
    const run = withRequestContext(
      async (_r, ctx) =>
        successResponse({ ok: true }, { requestId: ctx.requestId }),
      {},
      "videos.get",
    );
    const res = await run(
      req("http://x/api/v1/videos/abc", "log-hdr-1", {
        authorization: FAKE_BEARER,
        cookie: FAKE_COOKIE,
        "x-api-key": FAKE_AK,
      }),
    );
    expect(res.status).toBe(200);
    const serialized = JSON.stringify(logs);
    expect(serialized).not.toContain(MARKER);
    expect(serialized).not.toContain("authorization");
    expect(serialized).not.toContain("cookie");
    expect(serialized).not.toContain("x-api-key");
  });

  test("secret-shaped caller request ids are replaced with a correlated UUID", async () => {
    const logs = capture();
    const run = withRequestContext(
      async (_r, ctx) =>
        successResponse({ ok: true }, { requestId: ctx.requestId }),
      {},
      "videos.get",
    );
    const res = await run(req("http://x/api/v1/videos/abc", FAKE_AK));
    expect(res.status).toBe(200);
    const header = res.headers.get("X-Request-Id");
    expect(header).not.toBe(FAKE_AK);
    expect(header).toMatch(
      /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/,
    );
    const body = (await res.json()) as { meta?: { requestId?: string } };
    expect(body.meta?.requestId).toBe(header ?? "");
    expect(logs[0]?.requestId).toBe(header ?? "");
    expect(JSON.stringify(logs)).not.toContain(MARKER);
  });

  test("JWT-shaped caller request ids are replaced with a correlated UUID", async () => {
    const logs = capture();
    const jwt = [
      "eyJhbGciOiJIUzI1NiJ9",
      "eyJzdWIiOiJ1c2VyXzE5In0",
      MARKER,
    ].join(".");
    const run = withRequestContext(
      async (_r, ctx) =>
        successResponse({ ok: true }, { requestId: ctx.requestId }),
      {},
      "videos.get",
    );
    const res = await run(req("http://x/api/v1/videos/abc", jwt));
    expect(res.status).toBe(200);
    const header = res.headers.get("X-Request-Id");
    expect(header).not.toBe(jwt);
    expect(logs[0]?.requestId).toBe(header ?? "");
    expect(JSON.stringify(logs)).not.toContain(MARKER);
  });

  test("auth provider outage logs dependency_unavailable with unknown auth", async () => {
    const logs = capture();
    const run = withRequestContext(
      async (_r, ctx) =>
        successResponse({ ok: true }, { requestId: ctx.requestId }),
      {
        auth: {
          resolve() {
            throw new Error("clerk down");
          },
        },
      },
      "health",
    );
    const res = await run(req("http://x/api/v1/health", "log-auth-1"));
    expect(res.status).toBe(503);
    expect(logs).toHaveLength(1);
    expect(logs[0]).toMatchObject({
      level: "error",
      requestId: "log-auth-1",
      status: 503,
      authType: "unknown",
      rateLimitResult: "unknown",
      errorCode: "dependency_unavailable",
      upstreamStatus: "error",
    });
  });

  test("policy provider outage logs service_unavailable with resolved auth", async () => {
    const logs = capture();
    const run = withRequestContext(
      async (_r, ctx) =>
        successResponse({ ok: true }, { requestId: ctx.requestId }),
      {
        auth: {
          resolve: () => ({
            type: "user",
            authenticated: true,
            userId: "user_19",
          }),
        },
        product: {
          resolveTier() {
            throw new Error("policy down");
          },
          entitlementsFor: (tier) => ({ ...FREE_ENTITLEMENTS, tier }),
        },
      },
      "videos.get",
    );
    const res = await run(req("http://x/api/v1/videos/abc", "log-policy-1"));
    expect(res.status).toBe(503);
    expect(logs).toHaveLength(1);
    expect(logs[0]).toMatchObject({
      level: "error",
      requestId: "log-policy-1",
      status: 503,
      authType: "user",
      rateLimitResult: "unknown",
      errorCode: "service_unavailable",
      upstreamStatus: "error",
    });
  });

  test("baseline authorization denial logs unauthenticated without limiter call", async () => {
    const logs = capture();
    let limiterCalled = false;
    const run = withRequestContext(
      async (_r, ctx) =>
        successResponse({ ok: true }, { requestId: ctx.requestId }),
      {
        rateLimit: {
          check: () => {
            limiterCalled = true;
            return { allowed: true, limit: 100, remaining: 99, reset: 1 };
          },
        },
      },
      "search",
      { authorizationAction: "users:mutate-role" },
    );
    const res = await run(req("http://x/api/v1/search?q=lofi", "log-authz-1"));
    expect(res.status).toBe(401);
    expect(limiterCalled).toBe(false);
    expect(logs).toHaveLength(1);
    expect(logs[0]).toMatchObject({
      level: "warn",
      requestId: "log-authz-1",
      status: 401,
      authType: "anonymous",
      rateLimitResult: "unknown",
      errorCode: "unauthenticated",
    });
  });

  test("quota exhaustion after limiter admission logs quota_exceeded", async () => {
    const logs = capture();
    let limiterCalled = false;
    const run = withRequestContext(
      async (_r, ctx) =>
        successResponse({ ok: true }, { requestId: ctx.requestId }),
      {
        quotaStore: {
          get: () => 1_000_000_000,
          add: () => 1_000_000_000,
        },
        rateLimit: {
          check: () => {
            limiterCalled = true;
            return { allowed: true, limit: 100, remaining: 99, reset: 1 };
          },
        },
      },
      "search",
    );
    const res = await run(req("http://x/api/v1/search?q=lofi", "log-quota-1"));
    expect(res.status).toBe(429);
    expect(limiterCalled).toBe(true);
    expect(logs).toHaveLength(1);
    expect(logs[0]).toMatchObject({
      level: "warn",
      requestId: "log-quota-1",
      status: 429,
      authType: "anonymous",
      rateLimitResult: "allowed",
      errorCode: "quota_exceeded",
    });
  });

  test("broken quota store logs service_unavailable 503", async () => {
    const logs = capture();
    const run = withRequestContext(
      async (_r, ctx) =>
        successResponse({ ok: true }, { requestId: ctx.requestId }),
      {
        quotaStore: {
          get: () => Promise.reject(new Error("ledger down")),
          add: () => Promise.reject(new Error("ledger down")),
        },
      },
      "search",
    );
    const res = await run(req("http://x/api/v1/search?q=lofi", "log-qerr-1"));
    expect(res.status).toBe(503);
    expect(logs).toHaveLength(1);
    expect(logs[0]).toMatchObject({
      level: "error",
      requestId: "log-qerr-1",
      status: 503,
      authType: "anonymous",
      rateLimitResult: "allowed",
      errorCode: "service_unavailable",
      upstreamStatus: "error",
    });
  });

  test("pre-admission config failures emit a correlated record", async () => {
    const logs = capture();
    const run = withRequestContext(
      async (_r, ctx) =>
        successResponse({ ok: true }, { requestId: ctx.requestId }),
      { env: { TUBELENS_AUTH_ENFORCEMENT: "bogus" } },
      "health",
    );
    const res = await run(req("http://x/api/v1/health", "log-config-1"));
    expect(res.status).toBe(503);
    expect(logs).toHaveLength(1);
    expect(logs[0]).toMatchObject({
      level: "error",
      requestId: "log-config-1",
      status: 503,
      authType: "unknown",
      rateLimitResult: "unknown",
      errorCode: "missing_security_config",
      upstreamStatus: "error",
    });
  });

  test("unhandled config faults log a correlated failure then rethrow", async () => {
    const logs = capture();
    const explodingEnv = new Proxy<Record<string, string | undefined>>(
      {},
      {
        get() {
          throw new Error("env exploded");
        },
      },
    );
    const run = withRequestContext(
      async (_r, ctx) =>
        successResponse({ ok: true }, { requestId: ctx.requestId }),
      { env: explodingEnv },
      "health",
    );
    await expect(
      run(req("http://x/api/v1/health", "log-crash-1")),
    ).rejects.toThrow("env exploded");
    expect(logs).toHaveLength(1);
    expect(logs[0]).toMatchObject({
      level: "error",
      requestId: "log-crash-1",
      status: 500,
      errorCode: "internal",
      upstreamStatus: "error",
    });
  });

  test("liveness bypass logs a bypassed rate-limit result", async () => {
    const logs = capture();
    const run = withRequestContext(
      async (_r, ctx) =>
        successResponse({ ok: true }, { requestId: ctx.requestId }),
      {},
      "health",
      { bypassRateLimit: true },
    );
    const res = await run(req("http://x/api/v1/health", "log-bypass-1"));
    expect(res.status).toBe(200);
    expect(logs[0]?.rateLimitResult).toBe("bypassed");
  });

  test("every logged record carries the response request id", async () => {
    const logs = capture();
    const outcomes: Array<{
      id: string;
      run: (r: NextRequest) => Promise<NextResponse>;
    }> = [
      {
        id: "corr-ok",
        run: withRequestContext(
          async (_r, ctx) =>
            successResponse({ ok: true }, { requestId: ctx.requestId }),
          {},
          "health",
        ),
      },
      {
        id: "corr-rl",
        run: withRequestContext(
          async (_r, ctx) =>
            successResponse({ ok: true }, { requestId: ctx.requestId }),
          {
            rateLimit: {
              check: () => ({
                allowed: false,
                limit: 1,
                remaining: 0,
                reset: 123,
              }),
            },
          },
          "search",
        ),
      },
      {
        id: "corr-throw",
        run: withRequestContext(
          async () => {
            throw new Error("boom");
          },
          {},
          "videos.get",
        ),
      },
    ];
    for (const outcome of outcomes) {
      const res = await outcome.run(req("http://x/api/v1/health", outcome.id));
      expect(res.headers.get("X-Request-Id")).toBe(outcome.id);
      const body = (await res.json()) as {
        meta?: { requestId?: string };
        error?: { code?: string; status?: number };
      };
      if (body.meta?.requestId !== undefined) {
        expect(body.meta.requestId).toBe(outcome.id);
      }
    }
    expect(logs.map((l) => l.requestId)).toEqual([
      "corr-ok",
      "corr-rl",
      "corr-throw",
    ]);
  });

  test("minted request ids correlate to the response header", async () => {
    const logs = capture();
    const run = withRequestContext(
      async (_r, ctx) =>
        successResponse({ ok: true }, { requestId: ctx.requestId }),
      {},
      "health",
    );
    const res = await run(req("http://x/api/v1/health"));
    const header = res.headers.get("X-Request-Id");
    expect(typeof header).toBe("string");
    expect(logs[0]?.requestId).toBe(header ?? "");
  });

  test("observability log hook is called once per request", async () => {
    let logged = 0;
    setObservabilityProvider({
      ...noopObservabilityProvider,
      log: () => {
        logged += 1;
      },
    });
    const run = withRequestContext(
      async (_r, ctx) =>
        successResponse({ ok: true }, { requestId: ctx.requestId }),
      {},
      "health",
    );
    const res = await run(req("http://x/api/v1/health", "log-hook-1"));
    expect(res.status).toBe(200);
    expect(logged).toBe(1);
  });

  test("request context still builds its canonical identity fields", () => {
    const ctx = buildRequestContext(req("http://x/api/v1/health", "ctx-19"), {
      auth: {
        type: "api_key",
        authenticated: true,
        keyId: "key_19",
        userId: "user_19",
        projectId: "proj_19",
        scopes: ["search:read"],
      },
      tier: "pro",
      entitlements: FREE_ENTITLEMENTS,
      route: "search",
    });
    expect(ctx.requestId).toBe("ctx-19");
    expect(ctx.traceId).toBe("ctx-19");
    expect(ctx.rateLimitIdentity).toBe("user:user_19");
    expect(ctx.projectId).toBe("proj_19");
    expect(ctx.keyId).toBe("key_19");
    expect(ctx.tier).toBe("pro");
  });
});
