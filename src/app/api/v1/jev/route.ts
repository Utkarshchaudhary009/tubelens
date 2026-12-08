import type { NextRequest } from "next/server";
import { handleJev } from "@/lib/jev";

export const runtime = "nodejs";

export async function POST(req: NextRequest) {
  return handleJev(req);
}
