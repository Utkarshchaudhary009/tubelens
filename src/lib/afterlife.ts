// Stable `/afterlife/*` entry point for the ephemeral Antra FastAPI service.
//
// The afterlife-tunnel GitHub Action runs the Python API on a runner, exposes
// it through a free Cloudflare quick tunnel, and publishes the tunnel root to
// the `afterlife` tunnel slot. This helper maps an incoming `/afterlife/...`
// request path onto that stored tunnel URL so callers can use one steady
// endpoint instead of a new random `*.trycloudflare.com` host every run.

import { buildTunnelTarget } from "./tunnel-target";

/** Public prefix fronted by the redirect route. */
export const AFTERLIFE_PREFIX = "/afterlife";

/** Build the absolute tunnel URL for an incoming `/afterlife/...` request. */
export function buildAfterlifeTarget(
  storedUrl: string | null | undefined,
  pathname: string,
  search = "",
): string | null {
  return buildTunnelTarget(storedUrl, AFTERLIFE_PREFIX, pathname, search);
}
