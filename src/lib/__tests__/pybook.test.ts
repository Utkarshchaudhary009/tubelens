import { describe, expect, test } from "bun:test";
import { buildPybookTarget, PYBOOK_PREFIX } from "../pybook";

const TUNNEL = "https://bright-fox-123.trycloudflare.com";

describe("buildPybookTarget", () => {
  test("root request maps to the stored tunnel root", () => {
    expect(buildPybookTarget(TUNNEL, `${PYBOOK_PREFIX}`)).toBe(`${TUNNEL}/`);
    expect(buildPybookTarget(TUNNEL, `${PYBOOK_PREFIX}/`)).toBe(`${TUNNEL}/`);
  });

  test("preserves the subpath (prefix stripped)", () => {
    expect(buildPybookTarget(TUNNEL, `${PYBOOK_PREFIX}/api/v1/search`)).toBe(
      `${TUNNEL}/api/v1/search`,
    );
    expect(buildPybookTarget(TUNNEL, `${PYBOOK_PREFIX}/openapi.json`)).toBe(
      `${TUNNEL}/openapi.json`,
    );
  });

  test("preserves the query string", () => {
    expect(
      buildPybookTarget(
        TUNNEL,
        `${PYBOOK_PREFIX}/api/v1/search`,
        "?q=dune&downloadable=true",
      ),
    ).toBe(`${TUNNEL}/api/v1/search?q=dune&downloadable=true`);
  });

  test("keeps a stored tunnel base path", () => {
    expect(
      buildPybookTarget(`${TUNNEL}/base`, `${PYBOOK_PREFIX}/healthz`),
    ).toBe(`${TUNNEL}/base/healthz`);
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
      expect(buildPybookTarget(stored as string | null, "/pybook")).toBe(null);
    }
  });
});
