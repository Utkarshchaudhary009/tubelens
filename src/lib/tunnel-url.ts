import type { NextRequest } from "next/server";
import { z } from "zod";
import { CACHE_CONTROL, getRequestId, successResponse } from "./envelope";
import { errorResponse } from "./errors";
import {
  clearTunnelCache,
  setCachedTunnelUrl,
  TUNNEL_URL_RE,
} from "./tunnel-cache";
import { readBoundedJson } from "./validate";

// Throwaway tunnel pointers stored in Vercel Blob as `tunnel-url-<name>.json`
// (one blob per named slot). The GitHub Action publishes the current
// Cloudflare quick-tunnel URL here (POST/PUT with a bearer token); anyone can
// read it back (GET, no-store). `name` is always required — there is no
// default slot, so bare GET/POST without one is a 400, never a fallback.

/** Named tunnel slots. `t3` = T3 remote-dev laptop pairing URL (the FULL
 * `/pair#token=` URL posted by the remote-t3 workflow — the fragment carries
 * the token so /dev/t3 can auto-pair); `t3-phone` = second single-use T3
 * pairing URL for mobile devices (auto-selected on mobile User-Agents or via
 * /dev/t3?device=phone); `t3-space` = optional on-demand extra RAM/UI-test
 * Space runner published by remote-t3-space.yml (/dev/t3?device=space);
 * `transcript` = throwaway tts-test helper (speak/transcript server published
 * by the tts-tunnel-test workflow); `decision` = throwaway decision-model
 * helper (Ollama + Qwen3-0.6B published by the decision-tunnel-test workflow);
 * `afterlife` = the Antra API (FastAPI) published by the afterlife-tunnel
 * workflow and fronted by the stable `/afterlife/*` redirect; `pybook` =
 * pybookapi (FastAPI) published by the pybook-tunnel workflow and fronted by
 * the stable `/pybook/*` redirect; `my-browser` = bare `https://*.trycloudflare.com`
 * tunnel URL (no secret) for the self-hosted Chrome Extension CDP relay
 * (`Utkarshchaudhary009/my-browser`). Slots are independent blobs; concurrent
 * publishers to the SAME slot are last-writer-wins (runId identifies the
 * winner). */
export const tunnelSlotSchema = z.enum([
  "t3",
  "t3-phone",
  "t3-space",
  "transcript",
  "decision",
  "afterlife",
  "pybook",
  "my-browser",
]);
export type TunnelSlot = z.infer<typeof tunnelSlotSchema>;

const MOBILE_UA_RE = /\b(Android|iPhone|iPad|iPod|Mobile)\b/i;

/** Pick which T3 pairing slot `/dev/t3` should open for a request.
 * Explicit `?device=` overrides User-Agent detection:
 * - `phone` → `t3-phone`
 * - `space` → `t3-space`
 * - `laptop` → `t3`
 * When omitted, mobile User-Agents try `t3-phone` first with fallback to `t3`
 * so phones seamlessly work during rollout or if only one token published. */
export function selectDevT3Slot(
  deviceParam: string | string[] | undefined,
  userAgent: string | null | undefined,
): { slot: "t3" | "t3-phone" | "t3-space"; fallback?: "t3" } {
  const raw = Array.isArray(deviceParam) ? deviceParam[0] : deviceParam;
  const device = raw?.trim().toLowerCase();
  if (device === "phone") {
    return { slot: "t3-phone" };
  }
  if (device === "space") {
    return { slot: "t3-space" };
  }
  if (device === "laptop") {
    return { slot: "t3" };
  }
  if (userAgent && MOBILE_UA_RE.test(userAgent)) {
    return { slot: "t3-phone", fallback: "t3" };
  }
  return { slot: "t3" };
}

/** Decide between a primary and optional fallback T3 pairing record:
 * 1. Fresh valid primary wins.
 * 2. Else fresh valid fallback wins (handles failed phone publish).
 * 3. Else if fallback is valid and newer than primary (or primary is missing/
 *    invalid), prefer fallback so an older stopped runner never shadows a
 *    newer one on the warning page. */
export function pickDevT3Record(
  primarySlot: TunnelSlot,
  primary: TunnelRecord | null,
  fallbackSlot: TunnelSlot,
  fallback: TunnelRecord | null,
  nowMs: number,
  staleAfterMs: number,
): { slot: TunnelSlot; record: TunnelRecord | null } {
  const isFresh = (rec: TunnelRecord | null): boolean => {
    if (!rec?.url || !isT3PairingUrl(rec.url)) {
      return false;
    }
    const ageMs = nowMs - Date.parse(rec.updatedAt);
    return !Number.isNaN(ageMs) && ageMs <= staleAfterMs;
  };
  if (isFresh(primary)) {
    return { slot: primarySlot, record: primary };
  }
  if (isFresh(fallback)) {
    return { slot: fallbackSlot, record: fallback };
  }
  if (fallback?.url && isT3PairingUrl(fallback.url)) {
    const primaryValid = Boolean(primary?.url && isT3PairingUrl(primary.url));
    const fallbackTs = Date.parse(fallback.updatedAt);
    const primaryTs = primary ? Date.parse(primary.updatedAt) : Number.NaN;
    if (
      !primaryValid ||
      (!Number.isNaN(fallbackTs) &&
        (Number.isNaN(primaryTs) || fallbackTs > primaryTs))
    ) {
      return { slot: fallbackSlot, record: fallback };
    }
  }
  return { slot: primarySlot, record: primary };
}

/** Blob pathname for a slot's tunnel pointer (overwritten every run). */
export function tunnelBlobPath(slot: TunnelSlot): string {
  return `tunnel-url-${slot}.json`;
}

// TUNNEL_URL_RE lives in ./tunnel-cache so the cache/env layer enforces the
// same pin the publisher validates (single definition, no drift).

const TAILSCALE_URL_RE =
  /^https:\/\/[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.ts\.net(?::\d{1,5})?(?:\/.*)?$/;

export function isT3Slot(slot: TunnelSlot | undefined): boolean {
  return slot === "t3" || slot === "t3-phone" || slot === "t3-space";
}

function isAllowedTunnelUrl(url: string, slot?: TunnelSlot): boolean {
  return (
    TUNNEL_URL_RE.test(url) || (isT3Slot(slot) && TAILSCALE_URL_RE.test(url))
  );
}

/** Full T3 pairing URLs: a quick-tunnel or Tailscale (`*.ts.net`) host plus
 * the `/pair#token=` fragment (the fragment is the auto-pair credential — the
 * bare tunnel root lands on manual token entry instead). /dev/t3 only redirects
 * to URLs matching this; anything else falls back to the holding page. */
const T3_PAIRING_URL_RE =
  /^https:\/\/[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:\.trycloudflare\.com|\.[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?\.ts\.net)(?::\d{1,5})?\/pair#token=\S+$/;

/** True only for full `https://*.trycloudflare.com/pair#token=…` or
 * `https://<machine>.<tailnet>.ts.net/pair#token=…` URLs. */
export function isT3PairingUrl(url: unknown): url is string {
  return typeof url === "string" && T3_PAIRING_URL_RE.test(url);
}

const baseTunnelUrlBodySchema = z.object({
  name: tunnelSlotSchema,
  url: z
    .string()
    .trim()
    .min(1, "url must not be empty.")
    .max(500, "url must be at most 500 characters."),
  runId: z.string().trim().min(1).max(200).optional(),
});

export const tunnelUrlBodySchema = baseTunnelUrlBodySchema.superRefine(
  (data, ctx) => {
    if (!isAllowedTunnelUrl(data.url, data.name)) {
      ctx.addIssue({
        code: z.ZodIssueCode.custom,
        path: ["url"],
        message: isT3Slot(data.name)
          ? "url must be an https://*.trycloudflare.com or https://<machine>.<tailnet>.ts.net URL."
          : "url must be an https://*.trycloudflare.com URL.",
      });
    }
  },
);

export interface TunnelRecord {
  url: string;
  runId: string;
  updatedAt: string;
}

const storedTunnelSchema = z.object({
  url: z.string().min(1),
  runId: z.string().default(""),
  updatedAt: z.string().min(1),
});

/** Lenient read-back: valid records pass through, anything else is "none". */
export function parseStoredTunnel(
  json: unknown,
  slot?: TunnelSlot,
): TunnelRecord | null {
  const parsed = storedTunnelSchema.safeParse(json);
  if (!parsed.success || !isAllowedTunnelUrl(parsed.data.url, slot)) {
    return null;
  }
  return {
    url: parsed.data.url,
    runId: parsed.data.runId,
    updatedAt: parsed.data.updatedAt,
  };
}

export interface TunnelStore {
  read: (slot: TunnelSlot) => Promise<TunnelRecord | null>;
  write: (slot: TunnelSlot, rec: TunnelRecord) => Promise<TunnelRecord>;
}

export interface TunnelDeps {
  store: TunnelStore;
  expectedToken: string | undefined;
  /** Called after a successful save (cache invalidation hook). */
  onSaved?: (slot: TunnelSlot) => void;
}

/** Constant-time-ish bearer comparison; false when no token is configured. */
export function isAuthorized(
  authHeader: string | null,
  expectedToken: string | undefined,
): boolean {
  if (!expectedToken || !authHeader) {
    return false;
  }
  const match = /^Bearer\s+(\S+)\s*$/.exec(authHeader);
  if (!match) {
    return false;
  }
  const token = match[1];
  if (token.length !== expectedToken.length) {
    return false;
  }
  let diff = 0;
  for (let i = 0; i < token.length; i++) {
    diff |= token.charCodeAt(i) ^ expectedToken.charCodeAt(i);
  }
  return diff === 0;
}

export async function handleTunnelGet(req: NextRequest, deps: TunnelDeps) {
  const requestId = getRequestId(req);
  const slot = resolveSlot(req.nextUrl.searchParams.get("name"));
  if (!slot.ok) {
    return errorResponse(requestId, slot.error);
  }
  try {
    const rec = await deps.store.read(slot.slot);
    return successResponse(rec, {
      requestId,
      cacheControl: CACHE_CONTROL.noStore,
    });
  } catch (err) {
    // Log the underlying Blob failure server-side: the 502 below is
    // intentionally opaque to clients, but Vercel logs need the real cause
    // (e.g. BlobStoreNotFoundError = store not connected, BlobAccessError =
    // bad/rotated BLOB_READ_WRITE_TOKEN). Name + message only, no secrets.
    console.error("[tunnel-url] store read failed", {
      requestId,
      slot: slot.slot,
      error: err instanceof Error ? `${err.name}: ${err.message}` : String(err),
    });
    return errorResponse(requestId, {
      code: "upstream_degraded",
      message: "Could not read the stored tunnel URL.",
      hint: "Retry shortly; include X-Request-Id in bug reports.",
      status: 502,
    });
  }
}

/** Validate the required `name` slot: missing/blank → 400 missing_name,
 * unknown value → 400 invalid_name. There is intentionally no default slot.
 * Exported so route handlers can validate BEFORE any store/token early-outs
 * (bare GET/?name=nope must be 400, never a 200 null). */
export function resolveSlot(
  raw: unknown,
  hint = "Pass ?name=t3, ?name=t3-phone, ?name=t3-space, ?name=transcript, ?name=decision, ?name=afterlife, ?name=pybook, or ?name=my-browser — e.g. GET /api/v1/tunnel-url?name=t3.",
):
  | { ok: true; slot: TunnelSlot }
  | {
      ok: false;
      error: { code: string; message: string; hint: string; status: number };
    } {
  if (typeof raw !== "string" || raw.trim() === "") {
    return {
      ok: false,
      error: {
        code: "missing_name",
        message: "Query/body `name` is required.",
        hint,
        status: 400,
      },
    };
  }
  const parsed = tunnelSlotSchema.safeParse(raw);
  if (!parsed.success) {
    return {
      ok: false,
      error: {
        code: "invalid_name",
        message: `Unknown tunnel slot ${JSON.stringify(raw)}.`,
        hint,
        status: 400,
      },
    };
  }
  return { ok: true, slot: parsed.data };
}

export async function handleTunnelWrite(req: NextRequest, deps: TunnelDeps) {
  const requestId = getRequestId(req);
  if (!isAuthorized(req.headers.get("authorization"), deps.expectedToken)) {
    return errorResponse(requestId, {
      code: "unauthorized",
      message: "Missing or invalid bearer token.",
      hint: "Send Authorization: Bearer <TUNNEL_UPDATE_TOKEN> with the request.",
      status: 401,
    });
  }
  // Bounded pre-parse: oversized bodies are 413 before JSON.parse ever runs;
  // anything else malformed keeps the legacy invalid_body shape below.
  const body = await readBoundedJson(req);
  if (!body.ok) {
    if (body.error.code === "body_too_large") {
      return errorResponse(requestId, { ...body.error });
    }
    return errorResponse(requestId, {
      code: "invalid_body",
      message: "Request body must be valid JSON.",
      hint: 'Send JSON like {"name": "t3", "url": "https://<name>.trycloudflare.com", "runId": "123"} with Content-Type: application/json.',
      status: 400,
    });
  }
  const raw: unknown = body.value;
  // `name` is required with no default: prefer the body field, accept the
  // ?name= query param as an alternative. Missing → 400 missing_name,
  // unknown value → 400 invalid_name.
  const bodyName =
    typeof raw === "object" && raw !== null && "name" in raw
      ? (raw as { name: unknown }).name
      : undefined;
  const slot = resolveSlot(
    bodyName === undefined ? req.nextUrl.searchParams.get("name") : bodyName,
    "Send {name: 't3'|'t3-phone'|'t3-space'|'transcript'|'decision'|'afterlife'|'pybook'|'my-browser'} in the JSON body (or as ?name=) — those are the only tunnel slots.",
  );
  if (!slot.ok) {
    return errorResponse(requestId, slot.error);
  }
  const candidate =
    typeof raw === "object" && raw !== null && !Array.isArray(raw)
      ? { ...(raw as Record<string, unknown>), name: slot.slot }
      : raw;
  const parsed = tunnelUrlBodySchema.safeParse(candidate);
  if (!parsed.success) {
    const first = parsed.error.issues[0];
    const isUrl = first?.path[0] === "url";
    return errorResponse(requestId, {
      code: isUrl ? "invalid_tunnel_url" : "invalid_body",
      message: first?.message ?? "Request body is invalid.",
      hint: isT3Slot(slot.slot)
        ? 'Send JSON like {"name": "t3", "url": "https://<name>.trycloudflare.com" (or "https://<machine>.<tailnet>.ts.net"), "runId": "123"}.'
        : 'Send JSON like {"name": "t3", "url": "https://<name>.trycloudflare.com", "runId": "123"} — url must be an https quick-tunnel URL.',
      status: 400,
    });
  }
  try {
    const saved = await deps.store.write(slot.slot, {
      url: parsed.data.url,
      runId: parsed.data.runId ?? "",
      updatedAt: new Date().toISOString(),
    });
    // Refresh-on-save: publish the fresh URL to memory (POST and PUT share
    // this path) so transcript requests serve it with zero Blob reads until
    // TTL — steady state never waits on expiry/propagation.
    clearTunnelCache(slot.slot);
    setCachedTunnelUrl(slot.slot, saved.url);
    // The shared pointer cache must see the new URL on the very next request.
    // Invalidation is fail-open: a publish that already succeeded stays 2xx
    // even if the cache hook throws (the next cold read still self-heals).
    try {
      deps.onSaved?.(slot.slot);
    } catch (err) {
      console.error("[tunnel-url] cache invalidation failed", {
        requestId,
        slot: slot.slot,
        error:
          err instanceof Error ? `${err.name}: ${err.message}` : String(err),
      });
    }
    return successResponse(saved, {
      requestId,
      cacheControl: CACHE_CONTROL.noStore,
    });
  } catch (err) {
    // Same surfacing as the read path: clients get the opaque 502, Vercel
    // logs get the real Blob cause (store missing vs token vs outage).
    console.error("[tunnel-url] store write failed", {
      requestId,
      slot: slot.slot,
      error: err instanceof Error ? `${err.name}: ${err.message}` : String(err),
    });
    return errorResponse(requestId, {
      code: "upstream_degraded",
      message: "Could not store the tunnel URL.",
      hint: "Verify the Vercel Blob store is connected (BLOB_READ_WRITE_TOKEN) and retry.",
      status: 502,
    });
  }
}
