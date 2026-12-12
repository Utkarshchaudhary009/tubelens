import { type NextRequest, NextResponse } from "next/server";
import { buildAfterlifeTarget } from "@/lib/afterlife";
import { getRequestId } from "@/lib/envelope";
import { errorResponse } from "@/lib/errors";
import { readTunnelPointer } from "@/lib/tunnel-pointer";
import { isTunnelStoreConfigured } from "@/lib/tunnel-store";

// Stable entry point for the ephemeral Antra API (the cloned afterlife/
// FastAPI service). The afterlife-tunnel GitHub Action publishes its current
// Cloudflare quick-tunnel URL to the `afterlife` slot; every request under
// /afterlife/* (all methods) is redirected to that saved host with the
// subpath and query preserved, so callers get one steady endpoint even though
// the tunnel host changes each run.
export const runtime = "nodejs";
export const dynamic = "force-dynamic";
export const revalidate = 0;

const REDIRECT_STATUS = 307;

async function redirectToAfterlife(req: NextRequest): Promise<NextResponse> {
  const requestId = getRequestId(req);
  const unavailable = () =>
    errorResponse(requestId, {
      code: "afterlife_unavailable",
      message: "No afterlife API tunnel is currently published.",
      hint: "Run the afterlife-tunnel GitHub Action to publish one, then retry.",
      status: 503,
      origin: req.headers.get("origin"),
    });

  if (!isTunnelStoreConfigured()) {
    return unavailable();
  }

  let url: string | null = null;
  try {
    const rec = await readTunnelPointer("afterlife");
    url = rec?.url ?? null;
  } catch (err) {
    // Fail-typed, but keep the real store cause in Vercel logs.
    console.error("[afterlife] store read failed", {
      requestId,
      error: err instanceof Error ? `${err.name}: ${err.message}` : String(err),
    });
  }

  const target = buildAfterlifeTarget(
    url,
    req.nextUrl.pathname,
    req.nextUrl.search,
  );
  if (!target) {
    return unavailable();
  }

  const res = NextResponse.redirect(target, REDIRECT_STATUS);
  res.headers.set("Cache-Control", "private, no-store");
  res.headers.set("X-Request-Id", requestId);
  return res;
}

export function GET(req: NextRequest): Promise<NextResponse> {
  return redirectToAfterlife(req);
}

export function HEAD(req: NextRequest): Promise<NextResponse> {
  return redirectToAfterlife(req);
}

export function POST(req: NextRequest): Promise<NextResponse> {
  return redirectToAfterlife(req);
}

export function PUT(req: NextRequest): Promise<NextResponse> {
  return redirectToAfterlife(req);
}

export function PATCH(req: NextRequest): Promise<NextResponse> {
  return redirectToAfterlife(req);
}

export function DELETE(req: NextRequest): Promise<NextResponse> {
  return redirectToAfterlife(req);
}

export function OPTIONS(req: NextRequest): Promise<NextResponse> {
  return redirectToAfterlife(req);
}
