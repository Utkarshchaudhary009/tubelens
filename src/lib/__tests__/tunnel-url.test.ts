import { describe, expect, test } from "bun:test";
import { NextRequest } from "next/server";
import {
  handleTunnelGet,
  handleTunnelWrite,
  isAuthorized,
  isT3PairingUrl,
  parseStoredTunnel,
  pickDevT3Record,
  resolveSlot,
  selectDevT3Slot,
  type TunnelDeps,
  type TunnelRecord,
  type TunnelSlot,
  tunnelBlobPath,
  tunnelSlotSchema,
  tunnelUrlBodySchema,
} from "../tunnel-url";

const URL = "https://bright-fox-123.trycloudflare.com";

function req(
  url: string,
  init?: { method?: string; body?: string; headers?: Record<string, string> },
): NextRequest {
  const headers = new Headers(init?.headers);
  headers.set("x-request-id", "tunnel-test");
  return new NextRequest(url, {
    method: init?.method ?? "GET",
    body: init?.body,
    headers,
  });
}

function writeReq(
  body: unknown,
  auth?: string,
  rawBody?: string,
  query = "",
): NextRequest {
  const headers: Record<string, string> = {
    "content-type": "application/json",
  };
  if (auth !== undefined) {
    headers.authorization = auth;
  }
  return req(`http://localhost/api/v1/tunnel-url${query}`, {
    method: "POST",
    body: rawBody ?? JSON.stringify(body),
    headers,
  });
}

function deps(overrides?: Partial<TunnelDeps>): TunnelDeps {
  return {
    store: {
      read: async (_slot: TunnelSlot) => null,
      write: async (_slot: TunnelSlot, rec) => rec,
    },
    expectedToken: "secret-token",
    ...overrides,
  };
}

describe("tunnel slots", () => {
  test("only t3, t3-phone, t3-space, transcript, decision, afterlife, pybook, and my-browser are valid", () => {
    expect(tunnelSlotSchema.safeParse("t3").success).toBe(true);
    expect(tunnelSlotSchema.safeParse("t3-phone").success).toBe(true);
    expect(tunnelSlotSchema.safeParse("t3-space").success).toBe(true);
    expect(tunnelSlotSchema.safeParse("transcript").success).toBe(true);
    expect(tunnelSlotSchema.safeParse("decision").success).toBe(true);
    expect(tunnelSlotSchema.safeParse("afterlife").success).toBe(true);
    expect(tunnelSlotSchema.safeParse("pybook").success).toBe(true);
    expect(tunnelSlotSchema.safeParse("my-browser").success).toBe(true);
    expect(tunnelSlotSchema.safeParse("").success).toBe(false);
    expect(tunnelSlotSchema.safeParse("tts").success).toBe(false);
    expect(tunnelSlotSchema.safeParse("t3-worker").success).toBe(false);
    expect(tunnelSlotSchema.safeParse(undefined).success).toBe(false);
  });

  test("each slot maps to its own blob path", () => {
    expect(tunnelBlobPath("t3")).toBe("tunnel-url-t3.json");
    expect(tunnelBlobPath("t3-phone")).toBe("tunnel-url-t3-phone.json");
    expect(tunnelBlobPath("t3-space")).toBe("tunnel-url-t3-space.json");
    expect(tunnelBlobPath("transcript")).toBe("tunnel-url-transcript.json");
    expect(tunnelBlobPath("decision")).toBe("tunnel-url-decision.json");
    expect(tunnelBlobPath("afterlife")).toBe("tunnel-url-afterlife.json");
    expect(tunnelBlobPath("pybook")).toBe("tunnel-url-pybook.json");
    expect(tunnelBlobPath("my-browser")).toBe("tunnel-url-my-browser.json");
  });
});

describe("selectDevT3Slot", () => {
  const androidUA =
    "Mozilla/5.0 (Linux; Android 15; Pixel 9) AppleWebKit/537.36 Chrome/131.0 Mobile Safari/537.36";
  const desktopUA =
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36";

  test("explicit ?device= overrides User-Agent", () => {
    expect(selectDevT3Slot("phone", desktopUA)).toEqual({ slot: "t3-phone" });
    expect(selectDevT3Slot("laptop", androidUA)).toEqual({ slot: "t3" });
    expect(selectDevT3Slot("space", desktopUA)).toEqual({ slot: "t3-space" });
    expect(selectDevT3Slot(["phone", "laptop"], desktopUA)).toEqual({
      slot: "t3-phone",
    });
  });

  test("auto-detects mobile User-Agent with fallback to t3", () => {
    expect(selectDevT3Slot(undefined, androidUA)).toEqual({
      slot: "t3-phone",
      fallback: "t3",
    });
    expect(selectDevT3Slot(undefined, desktopUA)).toEqual({ slot: "t3" });
    expect(selectDevT3Slot("unknown", desktopUA)).toEqual({ slot: "t3" });
  });
});

describe("pickDevT3Record", () => {
  const nowMs = Date.parse("2026-12-28T10:00:00.000Z");
  const fiveHours = 5 * 60 * 60 * 1000;
  const freshPhone: TunnelRecord = {
    url: `${URL}/pair#token=PHONE1`,
    runId: "2",
    updatedAt: "2026-12-28T09:00:00.000Z",
  };
  const oldPhone: TunnelRecord = {
    url: `${URL}/pair#token=OLDPHONE`,
    runId: "1",
    updatedAt: "2026-12-28T01:00:00.000Z",
  };
  const newerStaleLaptop: TunnelRecord = {
    url: `${URL}/pair#token=NEWLAPTOP`,
    runId: "2",
    updatedAt: "2026-12-28T03:00:00.000Z",
  };
  const freshLaptop: TunnelRecord = {
    url: `${URL}/pair#token=LAPTOP2`,
    runId: "2",
    updatedAt: "2026-12-28T09:30:00.000Z",
  };

  test("prefers fresh primary over fresh fallback", () => {
    expect(
      pickDevT3Record(
        "t3-phone",
        freshPhone,
        "t3",
        freshLaptop,
        nowMs,
        fiveHours,
      ),
    ).toEqual({ slot: "t3-phone", record: freshPhone });
  });

  test("falls back to fresh laptop when phone is stale or invalid", () => {
    expect(
      pickDevT3Record(
        "t3-phone",
        oldPhone,
        "t3",
        freshLaptop,
        nowMs,
        fiveHours,
      ),
    ).toEqual({ slot: "t3", record: freshLaptop });
    expect(
      pickDevT3Record(
        "t3-phone",
        { ...freshPhone, url: "https://example.com" },
        "t3",
        freshLaptop,
        nowMs,
        fiveHours,
      ),
    ).toEqual({ slot: "t3", record: freshLaptop });
  });

  test("prefers newer valid fallback when both records are stale", () => {
    expect(
      pickDevT3Record(
        "t3-phone",
        oldPhone,
        "t3",
        newerStaleLaptop,
        nowMs,
        fiveHours,
      ),
    ).toEqual({ slot: "t3", record: newerStaleLaptop });
  });

  test("keeps primary when both are stale and primary is newer", () => {
    expect(
      pickDevT3Record(
        "t3-phone",
        newerStaleLaptop,
        "t3",
        oldPhone,
        nowMs,
        fiveHours,
      ),
    ).toEqual({ slot: "t3-phone", record: newerStaleLaptop });
  });
});

describe("tunnelUrlBodySchema", () => {
  test("accepts a trycloudflare https URL with optional path", () => {
    expect(
      tunnelUrlBodySchema.safeParse({ name: "t3", url: URL, runId: "123" })
        .success,
    ).toBe(true);
    expect(
      tunnelUrlBodySchema.safeParse({
        name: "transcript",
        url: `${URL}/speak/hello`,
      }).success,
    ).toBe(true);
  });

  test("requires a valid name slot", () => {
    expect(tunnelUrlBodySchema.safeParse({ url: URL }).success).toBe(false);
    expect(
      tunnelUrlBodySchema.safeParse({ name: "nope", url: URL }).success,
    ).toBe(false);
  });

  test("rejects non-tunnel URLs", () => {
    for (const url of [
      "",
      "http://abc.trycloudflare.com",
      "https://example.com",
      "https://trycloudflare.com.evil.com",
      "https://abc.trycloudflare.com.evil.com",
      "http://t3-runner.tail12345.ts.net",
      "https://t3.ts.net",
      "https://-bad.tail12345.ts.net",
      "https://t3-runner.tail12345.ts.net.evil.com",
      "https://t3-runner.tail12345.ts.net@evil.com/pair#token=ABC234",
      "https://a.b.c.ts.net",
      "not a url",
    ]) {
      expect(tunnelUrlBodySchema.safeParse({ name: "t3", url }).success).toBe(
        false,
      );
    }
  });

  test("accepts Tailscale ts.net URLs only for T3 slots", () => {
    const tsUrl = "https://t3-runner.tail12345.ts.net";
    for (const slot of ["t3", "t3-phone", "t3-space"] as const) {
      expect(
        tunnelUrlBodySchema.safeParse({ name: slot, url: tsUrl }).success,
      ).toBe(true);
    }
    for (const slot of [
      "transcript",
      "decision",
      "afterlife",
      "pybook",
      "my-browser",
    ] as const) {
      expect(
        tunnelUrlBodySchema.safeParse({ name: slot, url: tsUrl }).success,
      ).toBe(false);
    }
  });
});

describe("isAuthorized", () => {
  test("accepts the exact bearer token", () => {
    expect(isAuthorized("Bearer secret-token", "secret-token")).toBe(true);
  });

  test("rejects missing, malformed, or wrong credentials", () => {
    expect(isAuthorized(null, "secret-token")).toBe(false);
    expect(isAuthorized("Bearer wrong", "secret-token")).toBe(false);
    expect(isAuthorized("Basic secret-token", "secret-token")).toBe(false);
    expect(isAuthorized("Bearer secret-token", undefined)).toBe(false);
    expect(isAuthorized("Bearer ", "secret-token")).toBe(false);
  });
});

describe("handleTunnelWrite", () => {
  test("401 without a bearer token (envelope: code + hint + request id)", async () => {
    const res = await handleTunnelWrite(writeReq({ url: URL }), deps());
    expect(res.status).toBe(401);
    expect(res.headers.get("X-Request-Id")).toBe("tunnel-test");
    const body = (await res.json()) as {
      error: { code: string; hint: string; status: number };
      meta: { requestId: string };
    };
    expect(body.error.code).toBe("unauthorized");
    expect(body.error.status).toBe(401);
    expect(body.error.hint.length).toBeGreaterThan(0);
    expect(body.meta.requestId).toBe("tunnel-test");
  });

  test("401 with the wrong token", async () => {
    const res = await handleTunnelWrite(
      writeReq({ url: URL }, "Bearer nope"),
      deps(),
    );
    expect(res.status).toBe(401);
  });

  test("400 on a bad tunnel URL", async () => {
    const res = await handleTunnelWrite(
      writeReq(
        { name: "t3", url: "https://example.com" },
        "Bearer secret-token",
      ),
      deps(),
    );
    expect(res.status).toBe(400);
    const body = (await res.json()) as {
      error: { code: string; hint: string };
    };
    expect(body.error.code).toBe("invalid_tunnel_url");
    expect(body.error.hint.length).toBeGreaterThan(0);
  });

  test("400 on invalid JSON", async () => {
    const res = await handleTunnelWrite(
      writeReq(null, "Bearer secret-token", "{not json"),
      deps(),
    );
    expect(res.status).toBe(400);
    const body = (await res.json()) as { error: { code: string } };
    expect(body.error.code).toBe("invalid_body");
  });

  test("400 missing_name when neither body nor query names the slot", async () => {
    const res = await handleTunnelWrite(
      writeReq({ url: URL }, "Bearer secret-token"),
      deps(),
    );
    expect(res.status).toBe(400);
    const body = (await res.json()) as {
      error: { code: string; hint: string; status: number };
    };
    expect(body.error.code).toBe("missing_name");
    expect(body.error.status).toBe(400);
    expect(body.error.hint).toContain("t3");
  });

  test("400 invalid_name on an unknown slot", async () => {
    const res = await handleTunnelWrite(
      writeReq({ name: "nope", url: URL }, "Bearer secret-token"),
      deps(),
    );
    expect(res.status).toBe(400);
    const body = (await res.json()) as { error: { code: string } };
    expect(body.error.code).toBe("invalid_name");
  });

  test("200 when the slot comes from ?name= instead of the body", async () => {
    let savedSlot: string | undefined;
    const d = deps({
      store: {
        read: async () => null,
        write: async (slot, rec) => {
          savedSlot = slot;
          return rec;
        },
      },
    });
    const res = await handleTunnelWrite(
      writeReq({ url: URL }, "Bearer secret-token", undefined, "?name=t3"),
      d,
    );
    expect(res.status).toBe(200);
    expect(savedSlot).toBe("t3");
  });

  test("200 stores the record with the success envelope", async () => {
    let saved: TunnelRecord | undefined;
    let savedSlot: string | undefined;
    const d = deps({
      store: {
        read: async () => null,
        write: async (slot, rec) => {
          savedSlot = slot;
          saved = rec;
          return rec;
        },
      },
    });
    const res = await handleTunnelWrite(
      writeReq({ name: "t3", url: URL, runId: "999" }, "Bearer secret-token"),
      d,
    );
    expect(res.status).toBe(200);
    expect(res.headers.get("X-Request-Id")).toBe("tunnel-test");
    expect(res.headers.get("Cache-Control")).toContain("no-store");
    const body = (await res.json()) as {
      data: TunnelRecord;
      page: { next: null };
      meta: { requestId: string };
      warnings: unknown[];
    };
    expect(body.data.url).toBe(URL);
    expect(body.data.runId).toBe("999");
    expect(typeof body.data.updatedAt).toBe("string");
    expect(body.page.next).toBeNull();
    expect(body.meta.requestId).toBe("tunnel-test");
    expect(body.warnings).toEqual([]);
    expect(saved?.url).toBe(URL);
    expect(savedSlot).toBe("t3");
  });

  test("accepts ts.net on t3 slot and rejects it on non-T3 slots", async () => {
    const tsUrl = "https://t3-runner.tail12345.ts.net/pair#token=ABC234";
    const okRes = await handleTunnelWrite(
      writeReq({ name: "t3", url: tsUrl }, "Bearer secret-token"),
      deps(),
    );
    expect(okRes.status).toBe(200);
    const badRes = await handleTunnelWrite(
      writeReq({ name: "transcript", url: tsUrl }, "Bearer secret-token"),
      deps(),
    );
    expect(badRes.status).toBe(400);
    const body = (await badRes.json()) as { error: { code: string } };
    expect(body.error.code).toBe("invalid_tunnel_url");
    const badQueryRes = await handleTunnelWrite(
      writeReq(
        { url: tsUrl },
        "Bearer secret-token",
        undefined,
        "?name=transcript",
      ),
      deps(),
    );
    expect(badQueryRes.status).toBe(400);
    const qBody = (await badQueryRes.json()) as { error: { code: string } };
    expect(qBody.error.code).toBe("invalid_tunnel_url");
  });

  test("calls onSaved after a successful write", async () => {
    const savedSlots: string[] = [];
    const d = deps({
      onSaved: (slot) => savedSlots.push(slot),
      store: {
        read: async () => null,
        write: async (_slot, rec) => rec,
      },
    });
    const res = await handleTunnelWrite(
      writeReq({ name: "pybook", url: URL }, "Bearer secret-token"),
      d,
    );
    expect(res.status).toBe(200);
    expect(savedSlots).toEqual(["pybook"]);
  });

  test("a throwing onSaved hook never fails the publish", async () => {
    const d = deps({
      onSaved: () => {
        throw new Error("cache store missing");
      },
      store: {
        read: async () => null,
        write: async (_slot, rec) => rec,
      },
    });
    const res = await handleTunnelWrite(
      writeReq({ name: "t3", url: URL }, "Bearer secret-token"),
      d,
    );
    expect(res.status).toBe(200);
  });

  test("502 when the store write fails", async () => {
    const d = deps({
      store: {
        read: async () => null,
        write: async () => {
          throw new Error("blob down");
        },
      },
    });
    const res = await handleTunnelWrite(
      writeReq({ name: "t3", url: URL }, "Bearer secret-token"),
      d,
    );
    expect(res.status).toBe(502);
  });
});

describe("handleTunnelGet", () => {
  test("400 missing_name on a bare GET with no ?name=", async () => {
    const res = await handleTunnelGet(
      req("http://localhost/api/v1/tunnel-url"),
      deps(),
    );
    expect(res.status).toBe(400);
    const body = (await res.json()) as {
      error: { code: string; hint: string; status: number };
      meta: { requestId: string };
    };
    expect(body.error.code).toBe("missing_name");
    expect(body.error.status).toBe(400);
    expect(body.error.hint).toContain("?name=t3");
    expect(body.meta.requestId).toBe("tunnel-test");
  });

  test("400 invalid_name on an unknown ?name=", async () => {
    const res = await handleTunnelGet(
      req("http://localhost/api/v1/tunnel-url?name=nope"),
      deps(),
    );
    expect(res.status).toBe(400);
    const body = (await res.json()) as { error: { code: string } };
    expect(body.error.code).toBe("invalid_name");
  });

  test("returns { data: null } when nothing is stored for the slot", async () => {
    const res = await handleTunnelGet(
      req("http://localhost/api/v1/tunnel-url?name=t3"),
      deps(),
    );
    expect(res.status).toBe(200);
    expect(res.headers.get("X-Request-Id")).toBe("tunnel-test");
    expect(res.headers.get("Cache-Control")).toContain("no-store");
    const body = (await res.json()) as {
      data: null;
      page: { next: null };
      meta: { requestId: string };
    };
    expect(body.data).toBeNull();
    expect(body.page.next).toBeNull();
    expect(body.meta.requestId).toBe("tunnel-test");
  });

  test("returns the stored record for the requested slot", async () => {
    const stored: TunnelRecord = {
      url: URL,
      runId: "111",
      updatedAt: "2026-09-14T00:00:00.000Z",
    };
    let readSlot: string | undefined;
    const res = await handleTunnelGet(
      req("http://localhost/api/v1/tunnel-url?name=transcript"),
      deps({
        store: {
          read: async (slot) => {
            readSlot = slot;
            return stored;
          },
          write: async (_slot, r) => r,
        },
      }),
    );
    expect(res.status).toBe(200);
    const body = (await res.json()) as { data: TunnelRecord };
    expect(body.data).toEqual(stored);
    expect(readSlot).toBe("transcript");
  });

  test("502 when the store read fails", async () => {
    const res = await handleTunnelGet(
      req("http://localhost/api/v1/tunnel-url?name=t3"),
      deps({
        store: {
          read: async () => {
            throw new Error("blob down");
          },
          write: async (_slot, r) => r,
        },
      }),
    );
    expect(res.status).toBe(502);
  });
});

describe("parseStoredTunnel", () => {
  test("passes valid records, rejects garbage", () => {
    const rec = { url: URL, runId: "1", updatedAt: "2026-09-14T00:00:00Z" };
    expect(parseStoredTunnel(rec)).toEqual(rec);
    expect(parseStoredTunnel(null)).toBeNull();
    expect(parseStoredTunnel({ url: "https://example.com" })).toBeNull();
    expect(parseStoredTunnel({})).toBeNull();
  });

  test("accepts stored Tailscale ts.net records only for T3 slots", () => {
    const rec = {
      url: "https://t3-runner.tail12345.ts.net/pair#token=ABC234",
      runId: "99",
      updatedAt: "2026-09-14T00:00:00Z",
    };
    expect(parseStoredTunnel(rec, "t3")).toEqual(rec);
    expect(parseStoredTunnel(rec, "t3-phone")).toEqual(rec);
    expect(parseStoredTunnel(rec, "t3-space")).toEqual(rec);
    expect(parseStoredTunnel(rec, "transcript")).toBeNull();
    expect(parseStoredTunnel(rec)).toBeNull();
  });
});

describe("isT3PairingUrl", () => {
  test("accepts full quick-tunnel and Tailscale /pair#token= URLs", () => {
    expect(
      isT3PairingUrl(
        "https://bright-fox-123.trycloudflare.com/pair#token=ABC234",
      ),
    ).toBe(true);
    expect(
      isT3PairingUrl("https://t3-runner.tail12345.ts.net/pair#token=ABC234"),
    ).toBe(true);
    for (const bad of [
      "https://bright-fox-123.trycloudflare.com", // bare tunnel root: manual token entry, not auto-pair
      "https://bright-fox-123.trycloudflare.com/pair", // missing fragment
      "https://bright-fox-123.trycloudflare.com/pair#token=", // empty token
      "https://t3-runner.tail12345.ts.net", // bare Tailscale root: manual token entry
      "https://t3.ts.net/pair#token=ABC234", // single-label ts.net
      "https://-bad.tail12345.ts.net/pair#token=ABC234", // leading hyphen
      "https://t3-runner.tail12345.ts.net.evil.com/pair#token=ABC234", // suffix spoof
      "https://t3-runner.tail12345.ts.net@evil.com/pair#token=ABC234", // userinfo spoof
      "http://t3-runner.tail12345.ts.net/pair#token=ABC234", // not https
      "https://example.com/pair#token=ABC234", // wrong host
      "http://bright-fox-123.trycloudflare.com/pair#token=ABC234", // not https
      "",
      null,
      undefined,
      42,
    ]) {
      expect(isT3PairingUrl(bad)).toBe(false);
    }
  });
});

describe("resolveSlot", () => {
  test("maps all named slots, rejects missing/unknown (no default)", () => {
    expect(resolveSlot("t3")).toEqual({ ok: true, slot: "t3" });
    expect(resolveSlot("t3-phone")).toEqual({ ok: true, slot: "t3-phone" });
    expect(resolveSlot("t3-space")).toEqual({ ok: true, slot: "t3-space" });
    expect(resolveSlot("transcript")).toEqual({ ok: true, slot: "transcript" });
    expect(resolveSlot("decision")).toEqual({ ok: true, slot: "decision" });
    expect(resolveSlot("afterlife")).toEqual({ ok: true, slot: "afterlife" });
    expect(resolveSlot("pybook")).toEqual({ ok: true, slot: "pybook" });
    expect(resolveSlot("my-browser")).toEqual({
      ok: true,
      slot: "my-browser",
    });
    for (const raw of [null, undefined, "", "   "]) {
      const res = resolveSlot(raw);
      expect(res.ok).toBe(false);
      if (!res.ok) {
        expect(res.error.code).toBe("missing_name");
        expect(res.error.status).toBe(400);
      }
    }
    const bad = resolveSlot("nope");
    expect(bad.ok).toBe(false);
    if (!bad.ok) {
      expect(bad.error.code).toBe("invalid_name");
      expect(bad.error.status).toBe(400);
    }
    const legacy = resolveSlot("t3-worker");
    expect(legacy.ok).toBe(false);
    if (!legacy.ok) {
      expect(legacy.error.code).toBe("invalid_name");
      expect(legacy.error.status).toBe(400);
    }
  });
});
