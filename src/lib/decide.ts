import type { NextRequest } from "next/server";
import { z } from "zod";
import { CACHE_CONTROL, getRequestId, successResponse } from "./envelope";
import { errorResponse } from "./errors";
import {
  type ResolveFn,
  type SafeFetchFn,
  type SafeFetchResponse,
  safeFetch,
} from "./safe-fetch";
import {
  isTunnelUrl,
  resolveTunnelUrl,
  TUNNEL_RESOLVE_BUDGET_MS,
} from "./tunnel-cache";
import { readBoundedJson } from "./validate";

// Decision-model helper (experiment): a throwaway Qwen3-0.6B server published
// to the `decision` tunnel slot by the decision-tunnel-test GitHub Action.
// This handler resolves that URL (env override -> in-memory/Blob pointer),
// asks the model for a JSON decision constrained to the caller's options, and
// maps every outcome to the shared envelope. Like the transcript tts-test
// helper, the upstream is ephemeral: a stale URL must fail as a typed hint,
// never a bare 500.

/** Options used when the caller omits `options` (general yes/no decision). */
export const DEFAULT_DECISION_OPTIONS = ["yes", "no", "uncertain"] as const;

export const decideBodySchema = z.object({
  input: z
    .string()
    .trim()
    .min(1, "input must not be empty.")
    .max(2000, "input must be at most 2000 characters."),
  options: z
    .array(z.string().trim().min(1).max(40))
    .min(1, "options must contain at least one label.")
    .max(20, "options must contain at most 20 labels.")
    .optional(),
  context: z
    .string()
    .trim()
    .max(500, "context must be at most 500 chars.")
    .optional(),
});

const modelOutputSchema = z.object({
  decision: z.string().trim().min(1),
  // Accept a numeric string (small models often emit "0.8"); null/absent
  // both mean "no confidence supplied".
  confidence: z.preprocess(
    (v) =>
      v === null
        ? undefined
        : typeof v === "string" && v.trim() !== ""
          ? Number(v)
          : v,
    z.number().finite().min(0).max(1).optional(),
  ),
  reason: z.string().trim().max(500).optional(),
});

export interface DecideDeps {
  /** Injected transport for tests (default global fetch). */
  fetchFn?: SafeFetchFn;
  /** `null` skips DNS validation for injected test transports only. */
  resolveFn?: ResolveFn | null;
  /** Environment override seam for tests. */
  env?: Record<string, string | undefined>;
  /** Base-URL resolver seam (tests inject; production uses Blob/env). */
  resolveBase?: (
    env: Record<string, string | undefined>,
  ) => Promise<string | undefined>;
}

/** True for an https base, or an http loopback base for local dev only. */
function isUsableBase(raw: string): boolean {
  try {
    const url = new URL(raw);
    if (url.protocol === "https:" && url.hostname !== "") {
      return true;
    }
    return (
      url.protocol === "http:" &&
      (url.hostname === "localhost" ||
        url.hostname === "127.0.0.1" ||
        url.hostname === "::1" ||
        url.hostname === "[::1]")
    );
  } catch {
    return false;
  }
}

/** Resolution order: env override -> cached/Blob `decision` slot pointer. */
export async function resolveDecisionBase(
  env: Record<string, string | undefined>,
): Promise<string | undefined> {
  const envUrl = (env.DECISION_MODEL_URL ?? "").trim().replace(/\/+$/, "");
  if (isUsableBase(envUrl)) {
    return envUrl;
  }
  if (!isUsableBase(envUrl)) {
    const { isTunnelStoreConfigured, readTunnelRecord } = await import(
      "./tunnel-store"
    );
    if (!isTunnelStoreConfigured() && !env.BLOB_READ_WRITE_TOKEN) {
      return undefined;
    }
    const resolved = await resolveTunnelUrl("decision", {
      read: () => readTunnelRecord("decision"),
      timeoutMs: TUNNEL_RESOLVE_BUDGET_MS,
    });
    if (resolved !== undefined && isTunnelUrl(resolved)) {
      return resolved.replace(/\/+$/, "");
    }
    return undefined;
  }
  return envUrl;
}

function buildMessages(
  input: string,
  options: readonly string[],
  context: string | undefined,
): Array<{ role: "system" | "user"; content: string }> {
  const system = [
    "You are a deterministic decision engine.",
    'Reply with ONLY a JSON object and no markdown: {"decision":"<allowed option>","confidence":<number 0..1>,"reason":"<one short sentence>"}.',
    `Allowed decisions: ${options.join(", ")}.`,
    "The decision MUST be exactly one of the allowed strings.",
    "Keep reason under 30 words.",
    "/no_think",
  ].join(" ");
  const user =
    context !== undefined
      ? `Context: ${context}\nInput: ${input}`
      : `Input: ${input}`;
  return [
    { role: "system", content: system },
    { role: "user", content: user },
  ];
}

/** Pulls `choices[0].message.content` out of an OpenAI-compatible payload. */
function extractChatContent(payload: unknown): string | null {
  if (typeof payload !== "object" || payload === null) {
    return null;
  }
  const choices = (payload as { choices?: unknown }).choices;
  if (!Array.isArray(choices) || choices.length === 0) {
    return null;
  }
  const first = choices[0] as { message?: { content?: unknown } };
  const content = first?.message?.content;
  return typeof content === "string" ? content : null;
}

/** Leniently extracts the first JSON object from model text (strips fences). */
function extractJsonObject(content: string): unknown {
  let text = content.trim();
  const fenced = /^```(?:json)?\s*([\s\S]*?)\s*```$/i.exec(text);
  if (fenced?.[1]) {
    text = fenced[1].trim();
  }
  const start = text.indexOf("{");
  const end = text.lastIndexOf("}");
  if (start === -1 || end <= start) {
    return null;
  }
  try {
    return JSON.parse(text.slice(start, end + 1));
  } catch {
    return null;
  }
}

/** Case-insensitive match to the caller's canonical option label. */
function matchOption(raw: string, options: readonly string[]): string | null {
  const normalized = raw.trim().toLowerCase();
  for (const option of options) {
    if (option.toLowerCase() === normalized) {
      return option;
    }
  }
  return null;
}

/** One parsed decision reply, or null when the model output is unusable. */
export interface ParsedDecision {
  decision: string;
  confidence: number | null;
  reason: string;
}

/** Parses an OpenAI-compatible reply into a chosen option (null = invalid). */
export function parseDecisionReply(
  payload: unknown,
  options: readonly string[],
): ParsedDecision | null {
  const content = extractChatContent(payload);
  const json = content === null ? null : extractJsonObject(content);
  const output = json === null ? null : modelOutputSchema.safeParse(json);
  if (!output?.success) {
    return null;
  }
  const decision = matchOption(output.data.decision, options);
  if (decision === null) {
    return null;
  }
  return {
    decision,
    confidence: output.data.confidence ?? null,
    reason: output.data.reason ?? "",
  };
}

function invalidOutput(requestId: string) {
  return errorResponse(requestId, {
    code: "decision_invalid_output",
    message: "The decision model returned an unparseable decision.",
    hint: "Retry once; if it persists, rerun the decision-tunnel-test Action (the model or tunnel may be unhealthy).",
    status: 502,
  });
}

function upstreamError(requestId: string, err: unknown) {
  const name = err instanceof Error ? err.name : "";
  const timeout = name === "TimeoutError" || name === "AbortError";
  return errorResponse(requestId, {
    code: timeout ? "upstream_timeout" : "upstream_degraded",
    message: timeout
      ? "The decision model timed out."
      : "Could not reach the decision model.",
    hint: "Retry shortly; rerun the decision-tunnel-test Action if the tunnel URL is stale.",
    status: timeout ? 504 : 502,
  });
}

export async function handleDecide(req: NextRequest, deps: DecideDeps = {}) {
  const requestId = getRequestId(req);
  const env = deps.env ?? process.env;

  const body = await readBoundedJson(req);
  if (!body.ok) {
    return errorResponse(requestId, body.error);
  }
  const parsed = decideBodySchema.safeParse(body.value);
  if (!parsed.success) {
    const first = parsed.error.issues[0];
    const isOptions = first?.path[0] === "options";
    return errorResponse(requestId, {
      code: isOptions ? "invalid_decision_options" : "invalid_decision_input",
      message: first?.message ?? "Request body is invalid.",
      hint: 'Send {"input":"<text>","options":["yes","no"],"context":"<optional>"} with 1-2000 char input and 1-20 options.',
      status: 400,
    });
  }
  const options = parsed.data.options ?? [...DEFAULT_DECISION_OPTIONS];

  let base: string | undefined;
  try {
    base = await (deps.resolveBase ?? resolveDecisionBase)(env);
  } catch {
    base = undefined;
  }
  if (base === undefined) {
    return errorResponse(requestId, {
      code: "decision_unavailable",
      message: "No decision model is currently published.",
      hint: "Run the decision-tunnel-test GitHub Action to publish a tunnel URL to the `decision` slot, then retry.",
      status: 503,
    });
  }

  let res: SafeFetchResponse;
  try {
    const host = new URL(base).hostname.toLowerCase();
    const loopback =
      host === "localhost" ||
      host === "127.0.0.1" ||
      host === "::1" ||
      host === "[::1]";
    res = await safeFetch(`${base}/v1/chat/completions`, {
      // Pin the resolved host plus the free quick-tunnel domain (defense in
      // depth: the Blob pointer is already trycloudflare-only).
      allowHosts: [host, /^[a-z0-9-]+\.trycloudflare\.com$/],
      allowLoopback: loopback,
      timeoutMs: 8000,
      method: "POST",
      headers: {
        "content-type": "application/json",
        "x-request-id": requestId,
      },
      body: JSON.stringify({
        model: (env.DECISION_MODEL_ID ?? "qwen3:0.6b").trim(),
        temperature: 0,
        max_tokens: 200,
        stream: false,
        // qwen3:0.6b reasons by default and can exhaust max_tokens before
        // emitting content; Ollama honors this OpenAI field to disable it.
        reasoning_effort: "none",
        // Constrain decoding to a JSON object where the backend supports it
        // (Ollama maps this to its `format: "json"` mode).
        response_format: { type: "json_object" },
        messages: buildMessages(
          parsed.data.input,
          options,
          parsed.data.context,
        ),
      }),
      fetchFn: deps.fetchFn,
      resolveFn: deps.resolveFn,
    });
  } catch (err) {
    return upstreamError(requestId, err);
  }

  if (!res.ok) {
    const rateLimited = res.status === 429;
    return errorResponse(requestId, {
      code: rateLimited ? "rate_limited" : "upstream_degraded",
      message: rateLimited
        ? "The decision model is rate limited."
        : "The decision model did not return a usable response.",
      hint: "Retry shortly; rerun the decision-tunnel-test Action if the tunnel is gone.",
      status: rateLimited ? 429 : 502,
      retryAfter: rateLimited ? 30 : undefined,
    });
  }

  let payload: unknown;
  try {
    payload = await res.json();
  } catch {
    payload = null;
  }
  const parsedReply = parseDecisionReply(payload, options);
  if (parsedReply === null) {
    return invalidOutput(requestId);
  }

  return successResponse(parsedReply, {
    requestId,
    cacheControl: CACHE_CONTROL.noStore,
  });
}
