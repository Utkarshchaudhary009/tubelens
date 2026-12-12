// Shared path mapper for the stable `/afterlife/*` and `/pybook/*` redirect
// front doors. Both the Antra API and pybookapi run on an ephemeral Cloudflare
// quick tunnel whose host changes every run; the tunnel URL is stored in a
// named slot and this helper maps an incoming prefixed request path onto it.

import { isTunnelUrl } from "./tunnel-cache";

/**
 * Build the absolute tunnel URL for an incoming `<prefix>/...` request, or
 * null when the stored value is not a valid quick-tunnel URL. The stored
 * tunnel's own path (if any) is preserved, the prefix is stripped, and the
 * caller's query string is forwarded unchanged.
 */
export function buildTunnelTarget(
  storedUrl: string | null | undefined,
  prefix: string,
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
  const suffix = pathname.startsWith(prefix)
    ? pathname.slice(prefix.length)
    : pathname;
  const basePath = base.pathname.replace(/\/+$/, "");
  const rest = suffix.replace(/^\/+/, "");
  const target = new URL(base.toString());
  target.pathname = `${basePath}/${rest}`.replace(/\/{2,}/g, "/");
  target.search = search;
  return target.toString();
}
