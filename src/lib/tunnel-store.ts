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
export function parseTunnelRecordValue(
  raw: unknown,
  slot?: TunnelSlot,
): TunnelRecord | null {
  if (typeof raw === "string") {
    try {
      return parseStoredTunnel(JSON.parse(raw), slot);
    } catch {
      return null;
    }
  }
  return parseStoredTunnel(raw, slot);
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
  return parseStoredTunnel(await new Response(result.stream).json(), slot);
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
    return raw === null ? null : parseTunnelRecordValue(raw, slot);
  }
  return readFromBlob(slot);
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
  return rec;
}
