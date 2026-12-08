import { describe, expect, test } from "bun:test";
import { AFTERLIFE_PREFIX, buildAfterlifeTarget } from "../afterlife";

const TUNNEL = "https://bright-fox-123.trycloudflare.com";

describe("buildAfterlifeTarget", () => {
  test("root request maps to the stored tunnel root", () => {
    expect(buildAfterlifeTarget(TUNNEL, `${AFTERLIFE_PREFIX}`)).toBe(
      `${TUNNEL}/`,
    );
    expect(buildAfterlifeTarget(TUNNEL, `${AFTERLIFE_PREFIX}/`)).toBe(
      `${TUNNEL}/`,
    );
  });

  test("preserves the subpath (prefix stripped)", () => {
    expect(
      buildAfterlifeTarget(TUNNEL, `${AFTERLIFE_PREFIX}/api/v1/search`),
    ).toBe(`${TUNNEL}/api/v1/search`);
  });

  test("preserves the query string", () => {
    expect(
      buildAfterlifeTarget(
        TUNNEL,
        `${AFTERLIFE_PREFIX}/api/v1/search`,
        "?q=lofi&limit=5",
      ),
    ).toBe(`${TUNNEL}/api/v1/search?q=lofi&limit=5`);
  });

  test("keeps a stored tunnel base path", () => {
    expect(
      buildAfterlifeTarget(`${TUNNEL}/base`, `${AFTERLIFE_PREFIX}/health`),
    ).toBe(`${TUNNEL}/base/health`);
  });

  test("only accepts https quick-tunnel URLs", () => {
    for (const stored of [
      "",
      null,
      undefined,
      "http://bright-fox-123.trycloudflare.com",
      "https://example.com",
      "https://trycloudflare.com.evil.com",
      "not a url",
    ]) {
      expect(buildAfterlifeTarget(stored as string | null, "/afterlife")).toBe(
        null,
      );
    }
  });
});
