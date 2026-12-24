// Phase 19: standardized structured request logs + centralized redaction.
//
// Every request handled by the pipeline emits ONE JSON object per line with
// an allowlisted, bounded attribute set: request id, route, endpoint class,
// status, latency, auth type, rate-limit result, cache result, upstream
// status, and a safe error code. Nothing else is serialized — headers,
// cookies, tokens, request bodies, and raw upstream payloads never enter a
// record, and every string field still passes through `scrubString` as a
// second line of defense (a caller-chosen request id can carry a secret
// shape). Bounded lengths keep a hostile or buggy caller from bloating the
// log stream.
//
// The sink is stdout JSON by default (silent under tests so suites stay
// quiet); tests swap `setLogSink` to inspect records directly. Logging is
// best-effort and can never break a response.

import { scrubString } from "./redact";

export type AuthType = "anonymous" | "user" | "api_key" | "unknown";
export type RateLimitResult = "allowed" | "rejected" | "bypassed" | "unknown";
export type CacheResult = "hit" | "miss" | "stale" | "unknown";
export type UpstreamStatus = "ok" | "error" | "timeout" | "unknown";
export type LogLevel = "debug" | "info" | "warn" | "error";

/** Allowlisted request-log inputs (all bounded before serialization). */
export interface RequestLogFields {
  requestId: string;
  route: string;
  endpointClass: string;
  status: number;
  latencyMs: number;
  authType: AuthType;
  rateLimitResult: RateLimitResult;
  cacheResult: CacheResult;
  upstreamStatus: UpstreamStatus;
  errorCode?: string;
  operation?: string;
  tier?: string;
  traceId?: string;
}

/** Serialized request record. Field order is stable for log pipelines. */
export interface RequestLogRecord extends RequestLogFields {
  level: LogLevel;
  event: "request";
}

export interface ResponseLogInfo {
  errorCode?: string;
  cacheResult: CacheResult;
}

export type LogSink = (record: RequestLogRecord) => void | Promise<void>;

const MAX_ID_LENGTH = 128;
const MAX_ROUTE_LENGTH = 128;
const MAX_CODE_LENGTH = 64;
const MAX_TIER_LENGTH = 32;
const MAX_LATENCY_MS = 600_000;
/** Bounded response read for cache/error inspection (parsed JSON only). */
const MAX_INSPECT_BYTES = 64 * 1024;
/** Hard cap on the cloned-body read so a stuck stream cannot stall a log. */
const INSPECT_TIMEOUT_MS = 50;
const JSON_CONTENT_TYPE_PATTERN =
  /^application\/(?:[\w.+-]+\+)?json(?:\s*;|\s*$)/i;

const AUTH_TYPES: ReadonlySet<string> = new Set([
  "anonymous",
  "user",
  "api_key",
  "unknown",
]);
const RATE_LIMIT_RESULTS: ReadonlySet<string> = new Set([
  "allowed",
  "rejected",
  "bypassed",
  "unknown",
]);
const CACHE_RESULTS: ReadonlySet<string> = new Set([
  "hit",
  "miss",
  "stale",
  "unknown",
]);
const UPSTREAM_STATUSES: ReadonlySet<string> = new Set([
  "ok",
  "error",
  "timeout",
  "unknown",
]);

/** Safe error-code shape: lowercase snake_case, never free text. */
const ERROR_CODE_PATTERN = /^[a-z][a-z0-9_]{0,63}$/;

let activeSink: LogSink | undefined;

/** Override the log sink (tests); `undefined` restores the stdout default. */
export function setLogSink(sink: LogSink | undefined): void {
  activeSink = sink;
}

/** Restore the default stdout sink. */
export function resetLogSink(): void {
  activeSink = undefined;
}

/** Default sink: one JSON line on stdout, quiet during tests. */
function defaultLogSink(record: RequestLogRecord): void {
  if (process.env.NODE_ENV === "test") {
    return;
  }
  console.log(JSON.stringify(record));
}

/**
 * Build a bounded, scrubbed record from arbitrary field values. Explicit
 * allowlist construction (never a spread of caller input) guarantees no
 * unknown key or header can ride along. Never throws.
 */
export function buildRequestLogRecord(
  fields: RequestLogFields,
): RequestLogRecord {
  if (fields === null || typeof fields !== "object") {
    return fallbackLogRecord();
  }
  const status = normalizeStatus(fields.status);
  const record: RequestLogRecord = {
    level: logLevelForStatus(status),
    event: "request",
    requestId: boundedString(fields.requestId, "unknown", MAX_ID_LENGTH),
    route: boundedString(fields.route, "unknown", MAX_ROUTE_LENGTH),
    endpointClass: boundedString(
      fields.endpointClass,
      "unknown",
      MAX_ROUTE_LENGTH,
    ),
    status,
    latencyMs: normalizeLatency(fields.latencyMs),
    authType: enumOrDefault(fields.authType, AUTH_TYPES, "unknown") as AuthType,
    rateLimitResult: enumOrDefault(
      fields.rateLimitResult,
      RATE_LIMIT_RESULTS,
      "unknown",
    ) as RateLimitResult,
    cacheResult: enumOrDefault(
      fields.cacheResult,
      CACHE_RESULTS,
      "unknown",
    ) as CacheResult,
    upstreamStatus: enumOrDefault(
      fields.upstreamStatus,
      UPSTREAM_STATUSES,
      "unknown",
    ) as UpstreamStatus,
  };
  const errorCode = normalizeErrorCode(fields.errorCode);
  if (errorCode !== undefined) {
    record.errorCode = errorCode;
  }
  if (fields.operation !== undefined) {
    const operation = boundedString(fields.operation, "", MAX_ROUTE_LENGTH);
    if (operation !== "") {
      record.operation = operation;
    }
  }
  if (fields.tier !== undefined) {
    const tier = boundedString(fields.tier, "", MAX_TIER_LENGTH);
    if (tier !== "") {
      record.tier = tier;
    }
  }
  if (fields.traceId !== undefined) {
    const traceId = boundedString(fields.traceId, "", MAX_ID_LENGTH);
    if (traceId !== "") {
      record.traceId = traceId;
    }
  }
  return record;
}

/**
 * Build and emit one request log record. A broken sink is swallowed —
 * telemetry must never break a response. Returns the record for callers
 * that also forward bounded attrs onto the observability provider.
 */
export function emitRequestLog(fields: RequestLogFields): RequestLogRecord {
  let record: RequestLogRecord;
  try {
    record = buildRequestLogRecord(fields);
  } catch {
    record = fallbackLogRecord();
  }
  try {
    void Promise.resolve((activeSink ?? defaultLogSink)(record)).catch(
      () => undefined,
    );
  } catch {
    // Intentionally ignored — logging must never break a response.
  }
  return record;
}

/** Last-resort record: valid bounded shape with no caller-derived fields. */
function fallbackLogRecord(): RequestLogRecord {
  return {
    level: "error",
    event: "request",
    requestId: "unknown",
    route: "unknown",
    endpointClass: "unknown",
    status: 0,
    latencyMs: 0,
    authType: "unknown",
    rateLimitResult: "unknown",
    cacheResult: "unknown",
    upstreamStatus: "unknown",
  };
}

/** Severity derived from HTTP status: 5xx error, 4xx warn, else info. */
export function logLevelForStatus(status: number): LogLevel {
  if (status >= 500) {
    return "error";
  }
  if (status >= 400) {
    return "warn";
  }
  return "info";
}

/**
 * Classify whether the upstream dependency succeeded for this response.
 * A stale-served copy means the upstream failed but cache covered it
 * (`error`); explicit timeouts (`upstream_timeout` / 504) are `timeout`;
 * other 5xx are `error`; 2xx are `ok`; everything else is `unknown`.
 */
export function classifyUpstreamStatus(
  status: number,
  errorCode?: string,
  cacheResult?: CacheResult,
): UpstreamStatus {
  if (cacheResult === "stale") {
    return "error";
  }
  if (errorCode === "upstream_timeout" || status === 504) {
    return "timeout";
  }
  if (status >= 500) {
    return "error";
  }
  if (status >= 200 && status < 300) {
    return "ok";
  }
  return "unknown";
}

/**
 * Inspect a response body (clone, bounded at 64 KiB and 50 ms) for the only
 * body signals Phase 19 logs: `error.code`, `meta.cached`, and the
 * `stale_served` warning. Non-JSON content types, bodies too large to
 * inspect cheaply, read timeouts, and parse failures degrade to `unknown` —
 * never throw, never expose the body itself.
 */
export async function inspectResponseForLog(
  res: NextResponseLike,
): Promise<ResponseLogInfo> {
  const fallback: ResponseLogInfo = { cacheResult: "unknown" };
  try {
    const contentType = res.headers.get("content-type");
    if (contentType === null || !JSON_CONTENT_TYPE_PATTERN.test(contentType)) {
      return fallback;
    }
    const text = await readBoundedText(res, MAX_INSPECT_BYTES);
    if (text === undefined) {
      return fallback;
    }
    let body: unknown;
    try {
      body = JSON.parse(text);
    } catch {
      return fallback;
    }
    if (body === null || typeof body !== "object" || Array.isArray(body)) {
      return fallback;
    }
    const obj = body as Record<string, unknown>;
    let errorCode: string | undefined;
    const err = obj.error;
    if (err !== null && typeof err === "object" && !Array.isArray(err)) {
      const code = (err as Record<string, unknown>).code;
      if (typeof code === "string") {
        errorCode = code;
      }
    }
    let cacheResult: CacheResult = "unknown";
    const meta = obj.meta;
    if (meta !== null && typeof meta === "object" && !Array.isArray(meta)) {
      const cached = (meta as Record<string, unknown>).cached;
      if (typeof cached === "boolean") {
        cacheResult = cached ? "hit" : "miss";
      }
    }
    const warnings = obj.warnings;
    if (Array.isArray(warnings)) {
      for (const warning of warnings) {
        if (
          warning !== null &&
          typeof warning === "object" &&
          (warning as Record<string, unknown>).code === "stale_served"
        ) {
          cacheResult = "stale";
          break;
        }
      }
    }
    return {
      ...(errorCode !== undefined ? { errorCode } : {}),
      cacheResult,
    };
  } catch {
    return fallback;
  }
}

/** Minimal response surface needed for inspection (NextResponse fits). */
interface NextResponseLike {
  clone(): NextResponseLike;
  readonly body: ReadableStream<Uint8Array> | null;
  readonly headers: Headers;
}

async function readBoundedText(
  res: NextResponseLike,
  maxBytes: number,
): Promise<string | undefined> {
  const body = res.clone().body;
  if (body === null) {
    return undefined;
  }
  const reader = body.getReader();
  const chunks: Uint8Array[] = [];
  let total = 0;
  let overflow = false;
  const timedOut = Symbol("inspect-timeout");
  let timer: ReturnType<typeof setTimeout> | undefined;
  const timeout = new Promise<typeof timedOut>((resolve) => {
    timer = setTimeout(() => resolve(timedOut), INSPECT_TIMEOUT_MS);
    const unrefable = timer as unknown as { unref?: () => void };
    if (typeof unrefable.unref === "function") {
      unrefable.unref();
    }
  });
  try {
    while (true) {
      const pending = reader.read();
      // If the timeout wins, this read may still settle later; absorb it so
      // canceling the clone never surfaces as an unhandled rejection.
      void pending.catch(() => {});
      const next = await Promise.race([pending, timeout]);
      if (next === timedOut) {
        return undefined;
      }
      if (next.done) {
        break;
      }
      const value = next.value;
      if (value === undefined) {
        continue;
      }
      total += value.byteLength;
      if (total > maxBytes) {
        overflow = true;
        break;
      }
      chunks.push(value);
    }
  } catch {
    return undefined;
  } finally {
    if (timer !== undefined) {
      clearTimeout(timer);
    }
    // Best-effort release of the clone's stream; never await it on the
    // response path (a stuck cancel must not stall the request).
    void reader.cancel().catch(() => undefined);
  }
  if (overflow) {
    return undefined;
  }
  const merged = new Uint8Array(total);
  let offset = 0;
  for (const chunk of chunks) {
    merged.set(chunk, offset);
    offset += chunk.byteLength;
  }
  return new TextDecoder().decode(merged);
}

function boundedString(
  value: unknown,
  fallback: string,
  maxLength: number,
): string {
  if (typeof value !== "string") {
    return fallback;
  }
  const scrubbed = scrubString(value).trim();
  if (scrubbed === "") {
    return fallback;
  }
  return scrubbed.slice(0, maxLength);
}

function enumOrDefault(
  value: unknown,
  allowed: ReadonlySet<string>,
  fallback: string,
): string {
  return typeof value === "string" && allowed.has(value) ? value : fallback;
}

function normalizeStatus(value: unknown): number {
  return typeof value === "number" &&
    Number.isInteger(value) &&
    value >= 100 &&
    value <= 599
    ? value
    : 0;
}

function normalizeLatency(value: unknown): number {
  return typeof value === "number" && Number.isFinite(value) && value >= 0
    ? Math.min(Math.floor(value), MAX_LATENCY_MS)
    : 0;
}

function normalizeErrorCode(value: unknown): string | undefined {
  if (value === undefined) {
    return undefined;
  }
  if (
    typeof value === "string" &&
    value.length <= MAX_CODE_LENGTH &&
    ERROR_CODE_PATTERN.test(value) &&
    scrubString(value) === value
  ) {
    return value;
  }
  // A malformed code must still mark the failure without echoing free text.
  return "unknown";
}
