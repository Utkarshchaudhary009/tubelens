import "server-only";

import { revalidateTag, unstable_cache } from "next/cache";
import { readTunnelRecord } from "@/lib/tunnel-store";
import type { TunnelRecord, TunnelSlot } from "@/lib/tunnel-url";

// Shared cache for the hot tunnel-pointer reads (/pybook/*, /afterlife/*,
// /dev/t3). Unlike an in-process TTL cache, this lives in Next's Data Cache,
// which is shared by every serverless instance of the deployment: a slot is
// read from Redis once and then served from the cache until a publisher writes
// a new URL. That write calls invalidateTunnelPointer(), so there is no fixed
// expiry and no stale window — the change is visible on the next request.
//
// One tag covers every slot (a publish is rare and invalidating all five is
// cheaper than tracking per-slot invalidation markers). `revalidate: false`
// means "cache until revalidateTag", not "cache for N seconds".

export const TUNNEL_POINTER_TAG = "tunnel-pointer";

const cachedTunnelRecord = unstable_cache(
  async (slot: TunnelSlot): Promise<TunnelRecord | null> =>
    readTunnelRecord(slot),
  ["tunnel-pointer"],
  { tags: [TUNNEL_POINTER_TAG], revalidate: false },
);

/** Read a slot's pointer, hitting Redis only on a cold cache. */
export function readTunnelPointer(
  slot: TunnelSlot,
): Promise<TunnelRecord | null> {
  return cachedTunnelRecord(slot);
}

/**
 * Drop every cached pointer. `expire: 0` makes the next request a blocking
 * read instead of serving stale-while-revalidate, so a freshly published URL
 * is visible immediately.
 */
export function invalidateTunnelPointer(): void {
  revalidateTag(TUNNEL_POINTER_TAG, { expire: 0 });
}
