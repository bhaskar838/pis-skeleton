"use server";

/**
 * T-04's server actions (P3-T9c2): run a tool now (control-api `POST /v1/tools/{tool_id}/runs`, ADR-0089) with the
 * parameters the form read, under the form's idempotency key so a double click starts one run; pause or resume a
 * tool (`PATCH /v1/toolkit/activations/{tool_id}`, ADR-0098); and set its schedule through the same route
 * (P3-T7d3, ADR-0103). The API checks the permission, the entitlement, the parameters and the cron; its refusal is
 * shown as it words it.
 */
import type { ToolActivation, ToolRunStarted, ToolScheduleChange } from "@dcs/api-client";
import { revalidatePath } from "next/cache";

import type { ActionResult } from "@/app/(app)/toolkit/recommendation/actions";
import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import { PARAMS_MAX, scheduleText } from "@/lib/mytools";
import { problemMessage } from "@/lib/problem";
import { requestedRunHref, TOOL_ID } from "@/lib/toolkit";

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
  // T-05 waits for the runner to record the run, which it does moments after the API accepts it.
  return { ok: true, href: requestedRunHref(toolId, result.data.run_id) };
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

/** Only the three choices, and a cron only with the organisation's own; the API checks the cron itself. */
function scheduleBody(schedule: ToolScheduleChange): ToolScheduleChange | null {
  if (typeof schedule !== "object" || schedule === null) return null;
  if (schedule.kind === "default" || schedule.kind === "off") return { kind: schedule.kind };
  if (schedule.kind === "custom" && typeof schedule.cron === "string" && schedule.cron.length <= 64) {
    return { kind: "custom", cron: schedule.cron };
  }
  return null;
}

export async function setToolSchedule(toolId: string, schedule: ToolScheduleChange): Promise<ActionResult> {
  const { membership } = await requireContext();
  const body = scheduleBody(schedule);
  if (!TOOL_ID.test(toolId) || body === null) return { ok: false, error: "There is no such tool or schedule." };
  const result = await call<ToolActivation>(`/v1/toolkit/activations/${toolId}`, {
    method: "PATCH",
    org: membership.org_id,
    body: { schedule: body },
  });
  revalidatePath("/toolkit", "layout");
  if (!result.ok) return { ok: false, error: problemMessage(result.problem) };
  return { ok: true, message: `${result.data.name}: ${scheduleText(result.data.schedule, result.data.status === "paused")}` };
}
