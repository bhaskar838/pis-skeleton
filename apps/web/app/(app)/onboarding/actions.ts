"use server";

/**
 * O-02 and O-03's server actions (P4-T9b, ADR-0145): search the catalog, send the tools the organisation uses
 * (`POST /v1/acquisition-plan`: the API decides each channel), take a suggestion the owner confirmed, and tick the
 * checklist. The API checks everything again; names are sent to control-api only.
 */
import type { AcquisitionPlan, AcquisitionPlanItem, CatalogEntrySummary } from "@dcs/api-client";
import { revalidatePath } from "next/cache";
import { z } from "zod";

import { call } from "@/lib/api";
import { CATEGORIES, catalogQuery } from "@/lib/catalog";
import { requireContext } from "@/lib/context";
import { MAX_TOOLS, NAME_MAX, type ToolDraft, toPlanTools, withSuggestion } from "@/lib/plan";
import { problemMessage } from "@/lib/problem";

export type SearchResult = { ok: true; entries: CatalogEntrySummary[] } | { ok: false; error: string };
export type PlanResult = { ok: true; items: AcquisitionPlanItem[] } | { ok: false; error: string };

const SEARCH_SHOWN = 12;

export async function searchTools(q: string, category: string | null): Promise<SearchResult> {
  const { membership } = await requireContext();
  const text = typeof q === "string" ? q.trim().slice(0, 100) : "";
  const cat = typeof category === "string" && category in CATEGORIES ? category : null;
  if (!text && !cat) return { ok: true, entries: [] };
  const result = await call<CatalogEntrySummary[]>(catalogQuery({ q: text || null, category: cat }), {
    org: membership.org_id,
  });
  if (!result.ok) return { ok: false, error: problemMessage(result.problem) };
  return { ok: true, entries: result.data.slice(0, SEARCH_SHOWN) };
}

const tools = z
  .array(
    z
      .object({
        name: z
          .string()
          .trim()
          .min(1, "Every tool needs a name.")
          .max(NAME_MAX, `Use at most ${NAME_MAX} characters.`),
        catalog_id: z
          .string()
          .regex(/^[a-z][a-z0-9_]{1,47}$/)
          .nullable(),
        desktop: z.boolean(),
        ask: z.boolean(),
      })
      .strict(),
  )
  .min(1, "List at least one tool.")
  .max(MAX_TOOLS, `List at most ${MAX_TOOLS} tools.`);

async function sendPlan(org: string, body: unknown): Promise<PlanResult> {
  const result = await call<AcquisitionPlan>("/v1/acquisition-plan", { method: "POST", org, body });
  if (!result.ok) return { ok: false, error: problemMessage(result.problem) };
  revalidatePath("/onboarding/plan");
  return { ok: true, items: result.data.items };
}

/** O-02: the plan replaced by the owner's list (a connected tool stays, ADR-0129). */
export async function savePlan(drafts: ToolDraft[]): Promise<PlanResult> {
  const { membership } = await requireContext();
  const parsed = tools.safeParse(drafts);
  if (!parsed.success) return { ok: false, error: parsed.error.issues.map((i) => i.message).join("; ") };
  return sendPlan(membership.org_id, { tools: toPlanTools(parsed.data) });
}

const id = z.string().uuid();

/** O-03's "Yes, it is": the owner confirms one item's suggestion; the plan is sent again with it picked. */
export async function takeSuggestion(itemId: string): Promise<PlanResult> {
  const { membership } = await requireContext();
  const iid = id.safeParse(itemId);
  if (!iid.success) return { ok: false, error: "Invalid request." };
  const current = await call<AcquisitionPlan>("/v1/acquisition-plan", { org: membership.org_id });
  if (!current.ok) return { ok: false, error: problemMessage(current.problem) };
  const next = withSuggestion(current.data.items, iid.data);
  if (!next) return { ok: false, error: "That suggestion is no longer on the plan." };
  return sendPlan(membership.org_id, { tools: next });
}

/** O-03's checklist: skip a tool, put it back, or mark it done (files uploaded, say). */
export async function markPlanItem(
  itemId: string,
  status: "planned" | "connected" | "skipped",
): Promise<PlanResult> {
  const { membership } = await requireContext();
  const iid = id.safeParse(itemId);
  const st = z.enum(["planned", "connected", "skipped"]).safeParse(status);
  if (!iid.success || !st.success) return { ok: false, error: "Invalid request." };
  const result = await call<AcquisitionPlan>(`/v1/acquisition-plan/${iid.data}`, {
    method: "PATCH",
    org: membership.org_id,
    body: { status: st.data },
  });
  if (!result.ok) return { ok: false, error: problemMessage(result.problem) };
  revalidatePath("/onboarding/plan");
  return { ok: true, items: result.data.items };
}
