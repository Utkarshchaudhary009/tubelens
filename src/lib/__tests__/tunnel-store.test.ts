import { afterEach, beforeEach, describe, expect, test } from "bun:test";
import {
  isTunnelStoreConfigured,
  parseTunnelRecordValue,
  tunnelRedisKey,
} from "../tunnel-store";

const RECORD = {
  url: "https://abc-123.trycloudflare.com",
  runId: "123",
  updatedAt: "2026-01-01T00:00:00.000Z",
};

let saved: Record<string, string | undefined> = {};

beforeEach(() => {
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
    expect(tunnelRedisKey("t3-phone")).toBe("tunnel-url:t3-phone");
    expect(tunnelRedisKey("t3-space")).toBe("tunnel-url:t3-space");
    expect(tunnelRedisKey("afterlife")).toBe("tunnel-url:afterlife");
    expect(tunnelRedisKey("my-browser")).toBe("tunnel-url:my-browser");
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

  test("accepts Tailscale ts.net records only for T3 slots", () => {
    const tsRecord = {
      url: "https://t3-runner.tail12345.ts.net/pair#token=ABC234",
      runId: "456",
      updatedAt: "2026-01-01T00:00:00.000Z",
    };
    expect(parseTunnelRecordValue(JSON.stringify(tsRecord), "t3")).toEqual(
      tsRecord,
    );
    expect(parseTunnelRecordValue(tsRecord, "t3-phone")).toEqual(tsRecord);
    expect(parseTunnelRecordValue(tsRecord, "t3-space")).toEqual(tsRecord);
    expect(parseTunnelRecordValue(tsRecord, "transcript")).toBeNull();
    expect(parseTunnelRecordValue(tsRecord)).toBeNull();
  });
});
