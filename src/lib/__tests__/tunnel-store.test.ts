import { afterEach, beforeEach, describe, expect, test } from "bun:test";
import {
  clearTunnelRecordCache,
  isTunnelStoreConfigured,
  parseTunnelRecordValue,
  readTunnelRecordCached,
  setCachedTunnelRecord,
  TUNNEL_POINTER_CACHE_TTL_MS,
  tunnelRedisKey,
  writeTunnelRecord,
} from "../tunnel-store";

const RECORD = {
  url: "https://abc-123.trycloudflare.com",
  runId: "123",
  updatedAt: "2026-01-01T00:00:00.000Z",
};

let saved: Record<string, string | undefined> = {};

beforeEach(() => {
  clearTunnelRecordCache();
  saved = {
    KV_REST_API_URL: process.env.KV_REST_API_URL,
    KV_REST_API_TOKEN: process.env.KV_REST_API_TOKEN,
    UPSTASH_REDIS_REST_URL: process.env.UPSTASH_REDIS_REST_URL,
    UPSTASH_REDIS_REST_TOKEN: process.env.UPSTASH_REDIS_REST_TOKEN,
    BLOB_READ_WRITE_TOKEN: process.env.BLOB_READ_WRITE_TOKEN,
  };
  for (const key of Object.keys(saved)) {
    delete process.env[key];
  }
});

afterEach(() => {
  for (const [key, value] of Object.entries(saved)) {
    if (value === undefined) {
      delete process.env[key];
    } else {
      process.env[key] = value;
    }
  }
});

describe("tunnel-store", () => {
  test("namespaces pointer keys per slot", () => {
    expect(tunnelRedisKey("t3")).toBe("tunnel-url:t3");
    expect(tunnelRedisKey("afterlife")).toBe("tunnel-url:afterlife");
  });

  test("is configured by Vercel KV REST credentials", () => {
    process.env.KV_REST_API_URL = "https://example.upstash.io";
    process.env.KV_REST_API_TOKEN = "token";
    expect(isTunnelStoreConfigured()).toBe(true);
  });

  test("is configured by Upstash REST credentials", () => {
    process.env.UPSTASH_REDIS_REST_URL = "https://example.upstash.io";
    process.env.UPSTASH_REDIS_REST_TOKEN = "token";
    expect(isTunnelStoreConfigured()).toBe(true);
  });

  test("falls back to Blob when only the Blob token is set", () => {
    process.env.BLOB_READ_WRITE_TOKEN = "blob-token";
    expect(isTunnelStoreConfigured()).toBe(true);
  });

  test("requires both URL and token", () => {
    process.env.KV_REST_API_URL = "https://example.upstash.io";
    expect(isTunnelStoreConfigured()).toBe(false);
  });

  test("is unconfigured with no backend env", () => {
    expect(isTunnelStoreConfigured()).toBe(false);
  });

  test("parses a JSON string or an already-deserialized object", () => {
    expect(parseTunnelRecordValue(JSON.stringify(RECORD))).toEqual(RECORD);
    expect(parseTunnelRecordValue(RECORD)).toEqual(RECORD);
  });

  test("rejects malformed or invalid records", () => {
    expect(parseTunnelRecordValue("{not json")).toBeNull();
    expect(parseTunnelRecordValue({ url: "nope" })).toBeNull();
    expect(parseTunnelRecordValue(null)).toBeNull();
  });
});

describe("tunnel-store pointer cache", () => {
  const realFetch = globalThis.fetch;

  afterEach(() => {
    globalThis.fetch = realFetch;
    clearTunnelRecordCache();
  });

  function useRedis(): void {
    process.env.KV_REST_API_URL = "https://example.upstash.io";
    process.env.KV_REST_API_TOKEN = "token";
  }

  function stubRedis(result: unknown): () => number {
    let calls = 0;
    globalThis.fetch = (async () => {
      calls++;
      // @upstash/redis sends every command through the REST pipeline shape.
      return new Response(JSON.stringify([{ result }]), {
        status: 200,
        headers: { "content-type": "application/json" },
      });
    }) as unknown as typeof fetch;
    return () => calls;
  }

  test("serves a read from memory until the TTL expires", async () => {
    useRedis();
    const calls = stubRedis(JSON.stringify(RECORD));

    expect(await readTunnelRecordCached("pybook", { now: () => 1000 })).toEqual(
      RECORD,
    );
    expect(await readTunnelRecordCached("pybook", { now: () => 2000 })).toEqual(
      RECORD,
    );
    expect(calls()).toBe(1);

    const afterTtl = 1000 + TUNNEL_POINTER_CACHE_TTL_MS + 1;
    expect(
      await readTunnelRecordCached("pybook", { now: () => afterTtl }),
    ).toEqual(RECORD);
    expect(calls()).toBe(2);
  });

  test("caches a null pointer so an unpublished slot is not re-read", async () => {
    useRedis();
    const calls = stubRedis(null);

    expect(await readTunnelRecordCached("afterlife")).toBeNull();
    expect(await readTunnelRecordCached("afterlife")).toBeNull();
    expect(calls()).toBe(1);
  });

  test("collapses concurrent cold reads into one backend call", async () => {
    useRedis();
    const calls = stubRedis(JSON.stringify(RECORD));

    const [first, second] = await Promise.all([
      readTunnelRecordCached("t3"),
      readTunnelRecordCached("t3"),
    ]);
    expect(first).toEqual(RECORD);
    expect(second).toEqual(RECORD);
    expect(calls()).toBe(1);
  });

  test("a write refreshes the cache without a follow-up read", async () => {
    useRedis();
    stubRedis("OK");
    await writeTunnelRecord("pybook", RECORD);

    let calls = 0;
    globalThis.fetch = (async () => {
      calls++;
      throw new Error("cache miss should not read the backend");
    }) as unknown as typeof fetch;

    expect(await readTunnelRecordCached("pybook")).toEqual(RECORD);
    expect(calls).toBe(0);
  });

  test("setCachedTunnelRecord primes one slot immediately", async () => {
    useRedis();
    stubRedis(JSON.stringify(RECORD));
    setCachedTunnelRecord("decision", RECORD, 5000);

    expect(
      await readTunnelRecordCached("decision", { now: () => 6000 }),
    ).toEqual(RECORD);
    // A different slot still reads through to the backend.
    expect(await readTunnelRecordCached("pybook", { now: () => 6000 })).toEqual(
      RECORD,
    );
  });
});
