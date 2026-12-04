// More rows for the dataset explorer (D-02). The browser calls this same-origin route; the data-api call is made
// here with the session's access token, which never reaches browser JavaScript. data-api enforces the permission
// (studio:read) and the tenant boundary.
import type { DatasetRowPage } from "@dcs/api-client";
import { NextResponse } from "next/server";

import { call } from "@/lib/api";
import { problemMessage } from "@/lib/problem";
import { getAccessToken } from "@/lib/session";

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const NO_STORE = { "cache-control": "no-store" };

function whole(value: string | null, fallback: number, min: number, max: number): number | undefined {
  if (value === null) return fallback;
  if (!/^\d{1,15}$/.test(value)) return undefined;
  const n = Number(value);
  return n >= min && n <= max ? n : undefined;
}

export async function GET(request: Request, { params }: { params: Promise<{ id: string }> }) {
  const origin = request.headers.get("origin");
  const expected = process.env.AUTH_URL ?? new URL(request.url).origin;
  if (origin && origin !== new URL(expected).origin) return new NextResponse(null, { status: 403 });
  const { id } = await params;
  const url = new URL(request.url);
  const cursor = whole(url.searchParams.get("cursor"), 0, 0, Number.MAX_SAFE_INTEGER);
  const limit = whole(url.searchParams.get("limit"), 200, 1, 1000);
  if (!UUID.test(id) || cursor === undefined || limit === undefined) {
    return NextResponse.json({ error: "Invalid request." }, { status: 400, headers: NO_STORE });
  }
  if (!(await getAccessToken())) return NextResponse.json({ error: "Your session has expired." }, { status: 401, headers: NO_STORE });
  const page = await call<DatasetRowPage>(`/v1/datasets/${id}/rows?cursor=${cursor}&limit=${limit}`, { service: "data" });
  if (!page.ok) {
    const error = page.status >= 500 ? "The rows can't be read right now. Try again shortly." : problemMessage(page.problem);
    return NextResponse.json({ error }, { status: page.status, headers: NO_STORE });
  }
  return NextResponse.json(page.data, { headers: NO_STORE });
}
