import { type NextRequest, NextResponse } from "next/server";
import { getRequestId } from "@/lib/envelope";
import { errorResponse } from "@/lib/errors";
import { buildPybookTarget } from "@/lib/pybook";
import { readTunnelPointer } from "@/lib/tunnel-pointer";
import { isTunnelStoreConfigured } from "@/lib/tunnel-store";

// Stable entry point for the ephemeral pybookapi FastAPI service. The
// pybook-tunnel / remote-t3 GitHub Actions publish its current Cloudflare
// quick-tunnel URL to the `pybook` slot; every request under /pybook/* (all
// methods) is redirected to that saved host with the subpath and query
// preserved, so callers get one steady endpoint even though the tunnel host
// changes each run. `/pybook/openapi.json` and `/pybook/docs` therefore stay
// valid for tooling that discovers the full API surface.
export const runtime = "nodejs";
export const dynamic = "force-dynamic";
export const revalidate = 0;

const REDIRECT_STATUS = 307;

async function redirectToPybook(req: NextRequest): Promise<NextResponse> {
  const requestId = getRequestId(req);
  const unavailable = () =>
    errorResponse(requestId, {
      code: "pybook_unavailable",
      message: "No pybookapi tunnel is currently published.",
      hint: "Run the pybook-tunnel GitHub Action (or wait for the next remote-t3 run) to publish one, then retry.",
      status: 503,
      origin: req.headers.get("origin"),
    });

  if (!isTunnelStoreConfigured()) {
    return unavailable();
  }

  let url: string | null = null;
  try {
    const rec = await readTunnelPointer("pybook");
    url = rec?.url ?? null;
  } catch (err) {
    // Fail-typed, but keep the real store cause in Vercel logs.
    console.error("[pybook] store read failed", {
      requestId,
      error: err instanceof Error ? `${err.name}: ${err.message}` : String(err),
    });
  }

  const target = buildPybookTarget(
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
  return redirectToPybook(req);
}

export function HEAD(req: NextRequest): Promise<NextResponse> {
  return redirectToPybook(req);
}

export function POST(req: NextRequest): Promise<NextResponse> {
  return redirectToPybook(req);
}

export function PUT(req: NextRequest): Promise<NextResponse> {
  return redirectToPybook(req);
}

export function PATCH(req: NextRequest): Promise<NextResponse> {
  return redirectToPybook(req);
}

export function DELETE(req: NextRequest): Promise<NextResponse> {
  return redirectToPybook(req);
}

export function OPTIONS(req: NextRequest): Promise<NextResponse> {
  return redirectToPybook(req);
}
