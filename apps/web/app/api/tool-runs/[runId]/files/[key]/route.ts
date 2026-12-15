// One stored file of a tool run, downloaded from T-05 (P3-T7c2, ADR-0102). The browser follows a link to this
// same-origin route; the data-api call is made here with the session's access token, which never reaches browser
// JavaScript, and the file is streamed through unread. data-api enforces the permission (insights:read), the tenant
// boundary and the file's own object key; this route always answers it as an attachment.
import { upstream } from "@/lib/api";
import { ARTIFACT_KEY, RUN_ID } from "@/lib/toolkit";

const NOT_NOW = "Files can't be downloaded right now. Try again shortly.";

function text(message: string, status: number): Response {
  return new Response(message, {
    status,
    headers: { "content-type": "text/plain; charset=utf-8", "cache-control": "no-store", "x-content-type-options": "nosniff" },
  });
}

export async function GET(request: Request, { params }: { params: Promise<{ runId: string; key: string }> }) {
  // A link on another site may not start a download with this person's session.
  if (request.headers.get("sec-fetch-site") === "cross-site") return text("Open the file from its run's page.", 403);
  const { runId, key } = await params;
  if (!RUN_ID.test(runId) || !ARTIFACT_KEY.test(key)) return text("Invalid request.", 400);
  const resp = await upstream(`/v1/results/runs/${runId}/artifacts/${key}`, { service: "data" });
  if (resp === null) return text(NOT_NOW, 503);
  if (!resp.ok || resp.body === null) {
    await resp.body?.cancel();
    if (resp.status === 404) return text("This file is not available.", 404);
    if (resp.status === 401 || resp.status === 403) return text("You don't have access to this file.", resp.status);
    return text(NOT_NOW, resp.status >= 500 ? 502 : resp.status);
  }
  const headers = new Headers({
    "content-type": "application/octet-stream",
    "cache-control": "private, no-store",
    "x-content-type-options": "nosniff",
  });
  const disposition = resp.headers.get("content-disposition");
  headers.set("content-disposition", disposition?.startsWith("attachment") ? disposition : "attachment");
  const length = resp.headers.get("content-length");
  if (length && /^\d{1,15}$/.test(length)) headers.set("content-length", length);
  return new Response(resp.body, { status: 200, headers });
}
