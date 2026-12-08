// Stable `/afterlife/*` entry point for the ephemeral Antra FastAPI service.
//
// The afterlife-tunnel GitHub Action runs the Python API on a runner, exposes
// it through a free Cloudflare quick tunnel, and publishes the tunnel root to
// the `afterlife` tunnel slot. This helper maps an incoming `/afterlife/...`
// request path onto that stored tunnel URL so callers can use one steady
// endpoint instead of a new random `*.trycloudflare.com` host every run.

import { isTunnelUrl } from "./tunnel-cache";

/** Public prefix fronted by the redirect route. */
export const AFTERLIFE_PREFIX = "/afterlife";

/**
 * Build the absolute tunnel URL for an incoming `/afterlife/...` request, or
 * null when the stored value is not a valid quick-tunnel URL. The stored
 * tunnel's own path (if any) is preserved, the `/afterlife` prefix is stripped,
 * and the caller's query string is forwarded unchanged.
 */
export function buildAfterlifeTarget(
  storedUrl: string | null | undefined,
  pathname: string,
  search = "",
): string | null {
  if (!isTunnelUrl(storedUrl)) {
    return null;
  }
  let base: URL;
  try {
    base = new URL(storedUrl.trim());
  } catch {
    return null;
  }
  const suffix = pathname.startsWith(AFTERLIFE_PREFIX)
    ? pathname.slice(AFTERLIFE_PREFIX.length)
    : pathname;
  const basePath = base.pathname.replace(/\/+$/, "");
  const rest = suffix.replace(/^\/+/, "");
  const target = new URL(base.toString());
  target.pathname = `${basePath}/${rest}`.replace(/\/{2,}/g, "/");
  target.search = search;
  return target.toString();
}
