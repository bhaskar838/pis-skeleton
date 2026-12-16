"use server";

/**
 * Deciding about an action proposal (P3-T8c1, ADR-0106): approve, reject or comment through control-api
 * (`POST /v1/proposals/{id}/decisions`), under the form's idempotency key so a double click decides once. The API
 * applies the governance rules (and the tool runner stores the decision); its refusal is shown as it words it.
 * Nothing is executed.
 *
 * Pinning an insight for the organisation (P3-T8c2, ADR-0107): `PUT` or `DELETE /v1/insights/{id}/pin`, which the
 * API allows to people holding `insights:pin`; pinning twice changes nothing.
 */
import type { InsightPinOut, ProposalDecisionOut } from "@dcs/api-client";
import { revalidatePath } from "next/cache";

import type { ActionResult } from "@/app/(app)/toolkit/recommendation/actions";
import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import { problemMessage } from "@/lib/problem";
import { COMMENT_MAX } from "@/lib/proposals";

const ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const KEY = /^[A-Za-z0-9-]{16,64}$/;
const DECISIONS = new Set(["approve", "reject", "comment"]);

function done(decision: string, out: ProposalDecisionOut): string {
  if (decision === "comment") return "Comment added.";
  if (decision === "reject") return "Rejected.";
  return out.status === "approved"
    ? "Approved. Nothing is carried out on its own."
    : `Approved: ${out.approvals} of ${out.approvals_needed} approvals.`;
}

export async function decideProposal(
  proposalId: string,
  decision: "approve" | "reject" | "comment",
  comment: string,
  key: string,
): Promise<ActionResult> {
  const { membership } = await requireContext();
  if (!ID.test(proposalId) || !DECISIONS.has(decision)) return { ok: false, error: "There is no such proposal." };
  const words = typeof comment === "string" ? comment.trim() : "";
  if (words.length > COMMENT_MAX) return { ok: false, error: `A comment is at most ${COMMENT_MAX} characters.` };
  if (decision === "comment" && words.length === 0) return { ok: false, error: "Write a comment first." };
  const result = await call<ProposalDecisionOut>(`/v1/proposals/${proposalId}/decisions`, {
    method: "POST",
    org: membership.org_id,
    body: { decision, comment: words || null },
    idempotencyKey: KEY.test(key) ? key : undefined,
  });
  revalidatePath("/toolkit/tools", "layout");
  revalidatePath("/insights", "layout");
  if (!result.ok) return { ok: false, error: problemMessage(result.problem) };
  return { ok: true, message: done(decision, result.data) };
}

export async function pinInsight(insightId: string, pinned: boolean): Promise<ActionResult> {
  const { membership } = await requireContext();
  if (!ID.test(insightId)) return { ok: false, error: "There is no such insight." };
  const result = await call<InsightPinOut>(`/v1/insights/${insightId}/pin`, {
    method: pinned ? "PUT" : "DELETE",
    org: membership.org_id,
  });
  revalidatePath("/insights", "layout");
  if (!result.ok) return { ok: false, error: problemMessage(result.problem) };
  return { ok: true, message: pinned ? "Pinned for everyone in your organisation." : "Unpinned." };
}
