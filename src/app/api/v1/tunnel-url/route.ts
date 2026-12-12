import type { NextRequest } from "next/server";
import { CACHE_CONTROL, getRequestId, successResponse } from "@/lib/envelope";
import { errorResponse } from "@/lib/errors";
import { invalidateTunnelPointer } from "@/lib/tunnel-pointer";
import {
  isTunnelStoreConfigured,
  readTunnelRecord,
  writeTunnelRecord,
} from "@/lib/tunnel-store";
import {
  handleTunnelGet,
  handleTunnelWrite,
  resolveSlot,
  type TunnelDeps,
  type TunnelSlot,
  type TunnelStore,
} from "@/lib/tunnel-url";

export const runtime = "nodejs";

// Tunnel pointers are tiny mutable JSON objects (one per `name` slot:
// `tunnel-url-t3.json`, `tunnel-url-transcript.json`, ...). They are stored in
// Upstash Redis (Vercel KV) when REST credentials exist, else in the private
// Vercel Blob store. Reads go through the shared lib helper (same read the
// /dev/t3 page uses directly — no HTTP self-fetch); the backend SDK stays lazy
// so this module is importable without credentials (tests inject mock stores).
const tunnelStore: TunnelStore = {
  read: (slot: TunnelSlot) => readTunnelRecord(slot),
  write: (slot: TunnelSlot, rec) => writeTunnelRecord(slot, rec),
};

function deps(): TunnelDeps {
  return {
    store: tunnelStore,
    expectedToken: process.env.TUNNEL_UPDATE_TOKEN,
    // A publish is the only way a pointer changes, so this is the exact
    // moment to drop the shared read cache. No TTL, no stale window.
    onSaved: () => invalidateTunnelPointer(),
  };
}

// Public read: { data: { url, runId, updatedAt } } or { data: null } when no
// run has published that slot yet. `?name=` is required (no default slot):
// bare GET is a 400 missing_name — validated BEFORE the store-unconfigured
// early-out so an invalid slot never returns 200 null. The API response itself
// remains no-store because it contains the current pairing credential; the
// underlying backend fetch may be cached separately for cost control.
export async function GET(req: NextRequest) {
  const requestId = getRequestId(req);
  const slot = resolveSlot(req.nextUrl.searchParams.get("name"));
  if (!slot.ok) {
    return errorResponse(requestId, slot.error);
  }
  if (!isTunnelStoreConfigured()) {
    return successResponse(null, {
      requestId,
      cacheControl: CACHE_CONTROL.noStore,
      warnings: [
        {
          code: "blob_unconfigured",
          message:
            "Tunnel store is not connected, so no tunnel URL is available.",
        },
      ],
    });
  }
  return handleTunnelGet(req, deps());
}

// Publisher write: bearer-gated overwrite of one slot's pointer. `name` is
// required (JSON body field or ?name= query param). PUT is an alias. Both
// share handleTunnelWrite, which refreshes the in-memory tunnel cache on
// save (refresh-on-save: transcript requests serve the fresh URL with zero
// backend reads until TTL).
export async function POST(req: NextRequest) {
  return handleTunnelWrite(req, deps());
}

export async function PUT(req: NextRequest) {
  return handleTunnelWrite(req, deps());
}
