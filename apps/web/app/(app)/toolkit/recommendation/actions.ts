"use server";

/**
 * The toolkit's server actions, used by T-01 and T-03 (P3-T9a, P3-T9b2): activate a recommended tool (control-api
 * `POST /v1/toolkit/activate`, ADR-0093) and ask for a new assessment (`POST /v1/assessments`, ADR-0092). The API
 * checks the permission, the recommendation, the plan's primary places and whether add-ons are free; its refusal is
 * shown as it words it.
 */
import type { AssessmentRequested, ToolActivation } from "@dcs/api-client";
import { revalidatePath } from "next/cache";

import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import { problemMessage } from "@/lib/problem";
import { TOOL_ID } from "@/lib/toolkit";

export type ActionResult = { ok: true; message: string } | { ok: false; error: string };

export async function activateTool(toolId: string): Promise<ActionResult> {
  const { membership } = await requireContext();
  if (!TOOL_ID.test(toolId)) return { ok: false, error: "There is no such tool." };
  const result = await call<ToolActivation>("/v1/toolkit/activate", {
    method: "POST",
    org: membership.org_id,
    body: { tool_id: toolId },
  });
  revalidatePath("/toolkit", "layout"); // T-01, T-02 and T-03 all show the toolkit
  if (!result.ok) return { ok: false, error: problemMessage(result.problem) };
  const a = result.data;
  return { ok: true, message: `${a.name} is in your toolkit, version ${a.version ?? a.pinned_version}.` };
}

export async function assessAgain(): Promise<ActionResult> {
  const { membership } = await requireContext();
  const result = await call<AssessmentRequested>("/v1/assessments", { method: "POST", org: membership.org_id });
  if (!result.ok) return { ok: false, error: problemMessage(result.problem) };
  return { ok: true, message: "Assessment requested. This page shows the new recommendation once it is ready." };
}
