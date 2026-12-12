// Stable `/pybook/*` entry point for the ephemeral pybookapi FastAPI service.
//
// The pybook-tunnel / remote-t3 GitHub Actions run pybookapi on a runner,
// expose it through a free Cloudflare quick tunnel, and publish the tunnel
// root to the `pybook` tunnel slot. This helper maps an incoming `/pybook/...`
// request path onto that stored tunnel URL so callers can use one steady
// endpoint (including `/pybook/openapi.json` and `/pybook/docs`) instead of a
// new random `*.trycloudflare.com` host every run.

import { buildTunnelTarget } from "./tunnel-target";

/** Public prefix fronted by the redirect route. */
export const PYBOOK_PREFIX = "/pybook";

/** Build the absolute tunnel URL for an incoming `/pybook/...` request. */
export function buildPybookTarget(
  storedUrl: string | null | undefined,
  pathname: string,
  search = "",
): string | null {
  return buildTunnelTarget(storedUrl, PYBOOK_PREFIX, pathname, search);
}
