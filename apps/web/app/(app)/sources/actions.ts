"use server";

/**
 * S-08 and S-09 server actions (ADR-0039): rename, pause or resume a source, and run a stored file again. The API has
 * the final word on each (permissions, names unique per organisation, which runs may be retried).
 */
import type { Source, SourceRunDetail } from "@dcs/api-client";
import { revalidatePath } from "next/cache";
import { z } from "zod";

import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import { problemMessage } from "@/lib/problem";

export type SourceResult = { ok: true; source: Source } | { ok: false; error: string };
export type RetryResult = { ok: true; runId: string } | { ok: false; error: string };

const id = z.string().uuid();
const patchSchema = z
  .object({
    name: z.string().trim().min(1, "Give the source a name.").max(120, "Use at most 120 characters.").optional(),
    status: z.enum(["active", "paused"]).optional(),
  })
  .refine((p) => p.name !== undefined || p.status !== undefined, "Nothing to change.");

export async function updateSource(sourceId: string, patch: { name?: string; status?: "active" | "paused" }): Promise<SourceResult> {
  const { membership } = await requireContext();
  const sid = id.safeParse(sourceId);
  const body = patchSchema.safeParse(patch);
  if (!sid.success) return { ok: false, error: "Invalid request." };
  if (!body.success) return { ok: false, error: body.error.issues.map((i) => i.message).join("; ") };
  const result = await call<Source>(`/v1/sources/${sid.data}`, { method: "PATCH", org: membership.org_id, body: body.data });
  if (!result.ok) return { ok: false, error: problemMessage(result.problem) };
  revalidatePath("/sources");
  revalidatePath(`/sources/${sid.data}`);
  return { ok: true, source: result.data };
}

export async function retryRun(sourceId: string, runId: string): Promise<RetryResult> {
  const { membership } = await requireContext();
  const sid = id.safeParse(sourceId);
  const rid = id.safeParse(runId);
  if (!sid.success || !rid.success) return { ok: false, error: "Invalid request." };
  const result = await call<SourceRunDetail>(`/v1/sources/${sid.data}/runs/${rid.data}/retry`, {
    method: "POST",
    org: membership.org_id,
  });
  if (!result.ok) return { ok: false, error: problemMessage(result.problem) };
  revalidatePath(`/sources/${sid.data}`);
  return { ok: true, runId: result.data.id };
}
