"use server";

/**
 * D-04 review queue server action: accept or reject several mapping versions at once. Each is the same decision
 * the Workbench sends (control-api `POST /v1/mappings/{spec_id}/decision`, ADR-0063 §4), so the API checks every one:
 * permission, status, a live version. A few run at a time; one that fails does not stop the others.
 */
import type { MappingDecisionOut } from "@dcs/api-client";
import { revalidatePath } from "next/cache";
import { z } from "zod";

import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import { problemMessage } from "@/lib/problem";
import { BULK_LIMIT, type BulkOutcome } from "@/lib/reviews";

const PARALLEL = 4;

const request = z.object({
  specIds: z.array(z.string().uuid()).min(1).max(BULK_LIMIT),
  decision: z.enum(["accept", "reject"]),
});

export type BulkResult = { ok: true; outcomes: BulkOutcome[] } | { ok: false; error: string };

export async function decideMany(specIds: string[], decision: "accept" | "reject"): Promise<BulkResult> {
  const { membership } = await requireContext();
  const parsed = request.safeParse({ specIds: [...new Set(specIds)], decision });
  if (!parsed.success) return { ok: false, error: `Choose between 1 and ${BULK_LIMIT} versions.` };
  const { specIds: ids, decision: chosen } = parsed.data;

  const queue = [...ids];
  const outcomes: BulkOutcome[] = [];
  async function worker(): Promise<void> {
    for (let specId = queue.shift(); specId !== undefined; specId = queue.shift()) {
      const result = await call<MappingDecisionOut>(`/v1/mappings/${specId}/decision`, {
        method: "POST",
        org: membership.org_id,
        body: { decision: chosen },
      });
      outcomes.push(result.ok ? { specId, ok: true } : { specId, ok: false, error: problemMessage(result.problem) });
    }
  }
  await Promise.all(Array.from({ length: Math.min(PARALLEL, queue.length) }, worker));

  revalidatePath("/studio/reviews");
  revalidatePath("/studio/mapping");
  const order = new Map(ids.map((id, i) => [id, i]));
  outcomes.sort((a, b) => (order.get(a.specId) ?? 0) - (order.get(b.specId) ?? 0));
  return { ok: true, outcomes };
}
