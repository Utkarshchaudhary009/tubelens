import { headers } from "next/headers";
import { redirect } from "next/navigation";
import { readTunnelPointer } from "@/lib/tunnel-pointer";
import { isTunnelStoreConfigured } from "@/lib/tunnel-store";
import {
  isT3PairingUrl,
  selectDevT3Slot,
  type TunnelSlot,
} from "@/lib/tunnel-url";

// /dev/t3 — bounce the browser straight into the live T3 remote-dev session.
//
// CRITICAL OTP catch: `t3 serve` / `t3 auth pairing create` prints a FULL
// pairing URL, `https://<host>.trycloudflare.com/pair#token=<code>`. The
// `#token=` hash fragment never reaches any server — the browser consumes it
// locally and auto-pairs. Each pairing token is single-use, so remote-t3 mints
// separate URLs for laptop (`t3`) and phone (`t3-phone`), and the optional
// UI-testing worker publishes to `t3-worker`.
// - `/dev/t3` auto-detects mobile User-Agents (`t3-phone`, falling back to `t3`).
// - `/dev/t3?device=laptop|phone|worker` forces a specific slot.
export const dynamic = "force-dynamic";
export const revalidate = 0;

// Staleness guard: the /pair#token= fragment is one-time and expires ~5 min
// after minting (or longer when minted with --ttl), and the workflow's single
// publish at session start sets the slot's server-set `updatedAt`. Past this
// age auto-pairing may have expired, so the page shows the stale warning
// (with a manual click-through link, fail-open) instead of redirecting into a
// dead token.
const STALE_AFTER_MS = 6 * 60 * 1000;

interface TunnelSlotPayload {
  data: { url: string; runId: string; updatedAt: string } | null;
}

async function getPairingRecord(
  slot: TunnelSlot,
): Promise<TunnelSlotPayload["data"]> {
  if (!isTunnelStoreConfigured()) {
    return null;
  }
  try {
    return await readTunnelPointer(slot);
  } catch (err) {
    console.error("[tunnel-url] dev/t3 store read failed", {
      slot,
      error: err instanceof Error ? `${err.name}: ${err.message}` : String(err),
    });
    return null;
  }
}

function DeviceLinks() {
  return (
    <p className="max-w-md text-sm text-zinc-500">
      Switch device:{" "}
      <a className="underline" href="/dev/t3?device=laptop">
        Laptop
      </a>
      {" · "}
      <a className="underline" href="/dev/t3?device=phone">
        Phone
      </a>
      {" · "}
      <a className="underline" href="/dev/t3?device=worker">
        Worker
      </a>
    </p>
  );
}

function isFreshPairing(
  rec: TunnelSlotPayload["data"],
): rec is { url: string; runId: string; updatedAt: string } {
  if (!rec?.url || !isT3PairingUrl(rec.url)) {
    return false;
  }
  const ageMs = Date.now() - Date.parse(rec.updatedAt);
  return !Number.isNaN(ageMs) && ageMs <= STALE_AFTER_MS;
}

export default async function DevT3Page({
  searchParams,
}: {
  searchParams: Promise<{ device?: string | string[] }>;
}) {
  const params = await searchParams;
  const reqHeaders = await headers();
  const choice = selectDevT3Slot(params.device, reqHeaders.get("user-agent"));
  let activeSlot: TunnelSlot = choice.slot;
  let rec = await getPairingRecord(activeSlot);
  if (choice.fallback && !isFreshPairing(rec)) {
    const fallbackRec = await getPairingRecord(choice.fallback);
    if (isFreshPairing(fallbackRec) || (!rec && fallbackRec)) {
      activeSlot = choice.fallback;
      rec = fallbackRec;
    }
  }
  const workflowName =
    activeSlot === "t3-worker" ? "remote-t3-worker" : "remote-t3";
  if (rec?.url && isT3PairingUrl(rec.url)) {
    const ageMs = Date.now() - Date.parse(rec.updatedAt);
    if (!Number.isNaN(ageMs) && ageMs <= STALE_AFTER_MS) {
      redirect(rec.url);
    }
    const ageMin = Number.isNaN(ageMs)
      ? "unknown"
      : `${Math.floor(ageMs / 60000)}`;
    return (
      <main className="flex min-h-screen flex-col items-center justify-center gap-4 bg-zinc-50 p-8 text-center dark:bg-black">
        <meta httpEquiv="refresh" content="15" />
        <h1 className="text-2xl font-semibold">T3 pairing may be stale</h1>
        <p className="max-w-md text-zinc-600 dark:text-zinc-400">
          The stored <code>{activeSlot}</code> pairing token is {ageMin} min old
          (pairing tokens are one-time and expire after use). If this stays
          stale, re-run <code>{workflowName}</code> for a fresh pairing URL —
          already-paired devices stay connected. This page retries every 15
          seconds.
        </p>
        <p className="max-w-md text-zinc-600 dark:text-zinc-400">
          <a className="underline" href={rec.url}>
            Try the pairing URL anyway
          </a>{" "}
          (lands on manual token entry if the token already expired), or start a
          fresh session via GitHub → Actions → <code>{workflowName}</code> → Run
          workflow.
        </p>
        <DeviceLinks />
        <p className="max-w-md text-sm text-zinc-500">
          Slot status:{" "}
          <a
            className="underline"
            href={`/api/v1/tunnel-url?name=${activeSlot}`}
          >{`/api/v1/tunnel-url?name=${activeSlot}`}</a>
        </p>
      </main>
    );
  }
  return (
    <main className="flex min-h-screen flex-col items-center justify-center gap-4 bg-zinc-50 p-8 text-center dark:bg-black">
      <meta httpEquiv="refresh" content="15" />
      <h1 className="text-2xl font-semibold">No live T3 session</h1>
      <p className="max-w-md text-zinc-600 dark:text-zinc-400">
        Nothing has published to the <code>{activeSlot}</code> tunnel slot yet.
        Start one via GitHub → Actions → <code>{workflowName}</code> → Run
        workflow, then this page will auto-redirect into the pairing URL (this
        page retries every 15 seconds).
      </p>
      <DeviceLinks />
      <p className="max-w-md text-sm text-zinc-500">
        Slot status:{" "}
        <a
          className="underline"
          href={`/api/v1/tunnel-url?name=${activeSlot}`}
        >{`/api/v1/tunnel-url?name=${activeSlot}`}</a>
      </p>
    </main>
  );
}
