// Server-side store for tunnel-slot pointers (Part B Phase 10).
//
// The tunnel-url route, /dev/t3, /afterlife/*, /pybook/*, transcript and
// decision providers all read through here instead of self-fetching the API
// over a Host-derived URL.
//
// Backend: Upstash Redis (Vercel KV) when REST credentials are present, else
// the original private Vercel Blob store. Redis is preferred because Blob
// operations count against the Hobby quota (10k simple ops / 2k advanced ops
// per rolling 30 days) and a hot tunnel pointer exhausted it; a Redis GET/SET
// does not. The Blob fallback keeps local/dev environments working unchanged.

import { Redis } from "@upstash/redis";
import {
  parseStoredTunnel,
  type TunnelRecord,
  type TunnelSlot,
  tunnelBlobPath,
} from "@/lib/tunnel-url";

const REDIS_KEY_PREFIX = "tunnel-url:";

/** Blob CDN cache window for the fallback store (overwritten in place). */
const TUNNEL_BLOB_CACHE_MAX_AGE = 7 * 60 * 60;

/**
 * Per-instance memory TTL for a slot's pointer. The front doors read every
 * request (/pybook/*, /afterlife/*, /dev/t3), so this caps backend reads at one
 * per slot per window per warm instance; isTunnelStoreConfigured + a warm
 * instance means Upstash commands drop from one-per-request to at most two per
 * minute. Cross-instance staleness after a publish is bounded by the same
 * window; the publishing instance refreshes its own entry immediately
 * (refresh-on-save in writeTunnelRecord).
 */
export const TUNNEL_POINTER_CACHE_TTL_MS = 30_000;

/** Redis key for one slot's pointer. */
export function tunnelRedisKey(slot: TunnelSlot): string {
  return `${REDIS_KEY_PREFIX}${slot}`;
}

/** True when a backing store (Redis/Vercel KV or Blob) is configured. */
export function isTunnelStoreConfigured(): boolean {
  return redisConfig() !== null || Boolean(process.env.BLOB_READ_WRITE_TOKEN);
}

interface RedisConfig {
  url: string;
  token: string;
}

function redisConfig(): RedisConfig | null {
  const url = (
    process.env.UPSTASH_REDIS_REST_URL ??
    process.env.KV_REST_API_URL ??
    ""
  ).trim();
  const token = (
    process.env.UPSTASH_REDIS_REST_TOKEN ??
    process.env.KV_REST_API_TOKEN ??
    ""
  ).trim();
  return url && token ? { url, token } : null;
}

let redisClient: { redis: Redis; url: string; token: string } | null = null;

function getRedis(cfg: RedisConfig): Redis {
  if (
    !redisClient ||
    redisClient.url !== cfg.url ||
    redisClient.token !== cfg.token
  ) {
    redisClient = {
      redis: new Redis({ url: cfg.url, token: cfg.token }),
      ...cfg,
    };
  }
  return redisClient.redis;
}

/** Accept either an already-deserialized object or a JSON string. */
export function parseTunnelRecordValue(raw: unknown): TunnelRecord | null {
  if (typeof raw === "string") {
    try {
      return parseStoredTunnel(JSON.parse(raw));
    } catch {
      return null;
    }
  }
  return parseStoredTunnel(raw);
}

interface CachedPointer {
  record: TunnelRecord | null;
  fetchedAt: number;
}

interface PointerCacheState {
  entries: Partial<Record<TunnelSlot, CachedPointer>>;
  inflight: Partial<Record<TunnelSlot, Promise<TunnelRecord | null>>>;
}

function pointerCacheState(): PointerCacheState {
  const g = globalThis as unknown as {
    __tubelensTunnelPointers?: PointerCacheState;
  };
  g.__tubelensTunnelPointers ??= { entries: {}, inflight: {} };
  return g.__tubelensTunnelPointers;
}

/**
 * Cache one slot's pointer (refresh-on-save). Writes land here so the
 * publishing instance serves the new URL immediately, without waiting for the
 * TTL. Null is cached too: a slot with no published run should not re-read the
 * backend on every holding-page hit.
 */
export function setCachedTunnelRecord(
  slot: TunnelSlot,
  record: TunnelRecord | null,
  now: number = Date.now(),
): void {
  const state = pointerCacheState();
  state.entries[slot] = { record, fetchedAt: now };
  delete state.inflight[slot];
}

/** Drop one slot's (or every slot's) memory pointer. */
export function clearTunnelRecordCache(slot?: TunnelSlot): void {
  const state = pointerCacheState();
  if (slot === undefined) {
    for (const key of Object.keys(state.entries) as TunnelSlot[]) {
      delete state.entries[key];
    }
    for (const key of Object.keys(state.inflight) as TunnelSlot[]) {
      delete state.inflight[key];
    }
    return;
  }
  delete state.entries[slot];
  delete state.inflight[slot];
}

async function readFromBlob(slot: TunnelSlot): Promise<TunnelRecord | null> {
  const { get } = await import("@vercel/blob");
  // Leave caching enabled. In @vercel/blob 2.6+, useCache defaults to true.
  const result = await get(tunnelBlobPath(slot), {
    access: "private",
    useCache: true,
  });
  if (!result || result.statusCode !== 200) {
    return null;
  }
  return parseStoredTunnel(await new Response(result.stream).json());
}

/**
 * Reads one slot's stored tunnel record, or null when no run has published
 * it yet. Prefers Redis (Vercel KV) and falls back to private Blob storage.
 *
 * Throws on backend failures (callers map to typed 502s).
 */
export async function readTunnelRecord(
  slot: TunnelSlot,
): Promise<TunnelRecord | null> {
  const cfg = redisConfig();
  if (cfg) {
    const raw = await getRedis(cfg).get<unknown>(tunnelRedisKey(slot));
    return raw === null ? null : parseTunnelRecordValue(raw);
  }
  return readFromBlob(slot);
}

export interface ReadTunnelRecordCachedOptions {
  /** Freshness window; defaults to TUNNEL_POINTER_CACHE_TTL_MS. */
  ttlMs?: number;
  /** Clock override for tests. */
  now?: () => number;
}

/**
 * Cached variant of {@link readTunnelRecord} for hot redirect paths. Serves a
 * memory hit for the TTL, joins concurrent cold reads into one backend call,
 * and never serves a value older than a write that landed mid-read.
 *
 * Throws on backend failures (callers map to typed 503s) — a cold miss with no
 * store is the real "unavailable" signal, so it must not be hidden by cache.
 */
export async function readTunnelRecordCached(
  slot: TunnelSlot,
  opts: ReadTunnelRecordCachedOptions = {},
): Promise<TunnelRecord | null> {
  const nowFn = opts.now ?? Date.now;
  const ttlMs = opts.ttlMs ?? TUNNEL_POINTER_CACHE_TTL_MS;
  const state = pointerCacheState();
  const cached = state.entries[slot];
  if (cached && nowFn() - cached.fetchedAt < ttlMs) {
    return cached.record;
  }
  const joined = state.inflight[slot];
  if (joined) {
    return joined;
  }
  const readStarted = nowFn();
  let pending: Promise<TunnelRecord | null> | undefined;
  pending = (async (): Promise<TunnelRecord | null> => {
    try {
      const record = await readTunnelRecord(slot);
      const current = state.entries[slot];
      if (current && current.fetchedAt > readStarted) {
        // A write refreshed the slot while this read was in flight; the
        // writer's pointer is newer than what the backend read returned.
        return current.record;
      }
      state.entries[slot] = { record, fetchedAt: nowFn() };
      return record;
    } finally {
      if (state.inflight[slot] === pending) {
        delete state.inflight[slot];
      }
    }
  })();
  state.inflight[slot] = pending;
  return pending;
}

/**
 * Overwrites one slot's pointer. Prefers Redis (Vercel KV) and falls back to
 * private Blob storage. Returns the saved record.
 *
 * Throws on backend failures (callers map to typed 502s).
 */
export async function writeTunnelRecord(
  slot: TunnelSlot,
  rec: TunnelRecord,
): Promise<TunnelRecord> {
  const cfg = redisConfig();
  if (cfg) {
    await getRedis(cfg).set(tunnelRedisKey(slot), JSON.stringify(rec));
    setCachedTunnelRecord(slot, rec);
    return rec;
  }
  const { put } = await import("@vercel/blob");
  await put(tunnelBlobPath(slot), JSON.stringify(rec), {
    // The connected Vercel Blob store is private; keep the pointer private.
    access: "private",
    contentType: "application/json",
    addRandomSuffix: false,
    allowOverwrite: true,
    cacheControlMaxAge: TUNNEL_BLOB_CACHE_MAX_AGE,
  });
  setCachedTunnelRecord(slot, rec);
  return rec;
}
