import type { NextRequest } from "next/server";
import { handleDecide } from "@/lib/decide";

export const runtime = "nodejs";

// POST /api/v1/decide — ask the ephemeral Qwen3-0.6B decision helper (published
// to the `decision` tunnel slot) for a labeled decision. All validation,
// upstream pinning, envelope, and typed errors live in lib/decide.
export async function POST(req: NextRequest) {
  return handleDecide(req);
}
