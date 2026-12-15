"use server";

/**
 * T-04's server actions (P3-T9c2): run a tool now (control-api `POST /v1/tools/{tool_id}/runs`, ADR-0089) with the
 * parameters the form read, under the form's idempotency key so a double click starts one run; and pause or resume
 * a tool (`PATCH /v1/toolkit/activations/{tool_id}`, ADR-0098). The API checks the permission, the entitlement and
 * the parameters; its refusal is shown as it words it.
 */
import type { ToolActivation, ToolRunStarted } from "@dcs/api-client";
import { revalidatePath } from "next/cache";

import type { ActionResult } from "@/app/(app)/toolkit/recommendation/actions";
import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import { PARAMS_MAX } from "@/lib/mytools";
import { problemMessage } from "@/lib/problem";
import { runHref, TOOL_ID } from "@/lib/toolkit";

export type RunResult = { ok: true; href: string } | { ok: false; error: string };

const KEY = /^[A-Za-z0-9-]{16,64}$/;

export async function runTool(toolId: string, params: Record<string, unknown>, key: string): Promise<RunResult> {
  const { membership } = await requireContext();
  if (!TOOL_ID.test(toolId)) return { ok: false, error: "There is no such tool." };
  if (typeof params !== "object" || params === null || Array.isArray(params) || JSON.stringify(params).length > PARAMS_MAX) {
    return { ok: false, error: "The parameters must be a JSON object of at most 16,000 characters." };
  }
  const result = await call<ToolRunStarted>(`/v1/tools/${toolId}/runs`, {
    method: "POST",
    org: membership.org_id,
    body: { params },
    idempotencyKey: KEY.test(key) ? key : undefined,
  });
  if (!result.ok) return { ok: false, error: problemMessage(result.problem) };
  revalidatePath("/toolkit/mine");
  return { ok: true, href: runHref(toolId, result.data.run_id) };
}

export async function setToolStatus(toolId: string, status: "active" | "paused"): Promise<ActionResult> {
  const { membership } = await requireContext();
  if (!TOOL_ID.test(toolId) || (status !== "active" && status !== "paused")) {
    return { ok: false, error: "There is no such tool." };
  }
  const result = await call<ToolActivation>(`/v1/toolkit/activations/${toolId}`, {
    method: "PATCH",
    org: membership.org_id,
    body: { status },
  });
  revalidatePath("/toolkit", "layout");
  if (!result.ok) return { ok: false, error: problemMessage(result.problem) };
  return {
    ok: true,
    message: status === "paused" ? `${result.data.name} is paused: its runs wait until you resume it.` : `${result.data.name} is running again.`,
  };
}
