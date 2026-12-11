"use server";

/**
 * D-03 Mapping Workbench server actions (ADR-0071 to ADR-0074). The browser never holds a token: each action calls
 * the API as the signed-in person, and the API has the final word (permissions, compiling, conflicts).
 *
 * - validateExpr: types one expression and offers completions (data-api `POST /v1/dsl/validate`);
 * - saveEdit: the person's mapping becomes the dataset's next version, a draft (control-api `PUT /v1/mappings/{id}`);
 * - dryRun: a live dry run of what the person is writing, then its preview (control-api, then data-api);
 * - decide: accept or reject a version (control-api `POST /v1/mappings/{spec_id}/decision`);
 * - replay: rebuild core with the current pipeline, or restore an older one first (control-api `POST /v1/tps/replay`);
 * - askTeam: ask the DCS team about the dataset's mapping, a concierge case (control-api `POST /v1/mappings/{id}/help`,
 *   ADR-0078).
 */
import type {
  ConciergeHelp,
  DryRunPreview,
  DslValidateIn,
  DslValidateOut,
  MappingDecisionOut,
  MappingEditOut,
  MappingTrialOut,
  Problem,
  ReplayOut,
} from "@dcs/api-client";
import { revalidatePath } from "next/cache";
import { z } from "zod";

import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import { isHelpReason } from "@/lib/concierge";
import type { EditableSpec } from "@/lib/mapping";
import { problemMessage } from "@/lib/problem";

type Failure = { ok: false; error: string; problems?: string[]; latestVersion?: number };
export type ValidateResult = { ok: true; check: DslValidateOut } | Failure;
export type SaveResult = { ok: true; saved: MappingEditOut } | Failure;
export type DryRunResult = { ok: true; trial: MappingTrialOut; preview: DryRunPreview | null } | Failure;
export type DecideResult = { ok: true; decided: MappingDecisionOut } | Failure;
export type ReplayResult = { ok: true; started: ReplayOut } | Failure;
export type AskResult = { ok: true; asked: ConciergeHelp } | Failure;

const id = z.string().uuid();
const semver = z.string().regex(/^[0-9]{1,6}\.[0-9]{1,6}\.[0-9]{1,6}$/);
const MAX_SPEC_BYTES = 256 * 1024; // control-api's limit

/** The API's problem, with what the Workbench shows: the compiler's problems and, on a conflict, the latest version. */
function failure(problem: Problem & { problems?: unknown; latest_version?: unknown }): Failure {
  const problems = Array.isArray(problem.problems) ? problem.problems.filter((p): p is string => typeof p === "string") : undefined;
  const latest = typeof problem.latest_version === "number" ? problem.latest_version : undefined;
  return { ok: false, error: problemMessage(problem), problems, latestVersion: latest };
}

function tooLarge(spec: EditableSpec): boolean {
  return new TextEncoder().encode(JSON.stringify(spec)).length > MAX_SPEC_BYTES;
}

export async function validateExpr(input: DslValidateIn): Promise<ValidateResult> {
  const { membership } = await requireContext();
  if (!id.safeParse(input.dataset_id).success || typeof input.expr !== "string") return { ok: false, error: "Invalid request." };
  const result = await call<DslValidateOut>("/v1/dsl/validate", { method: "POST", org: membership.org_id, service: "data", body: input });
  if (!result.ok) return failure(result.problem);
  return { ok: true, check: result.data };
}

export async function saveEdit(datasetId: string, baseVersion: number, spec: EditableSpec): Promise<SaveResult> {
  const { membership } = await requireContext();
  if (!id.safeParse(datasetId).success || !Number.isInteger(baseVersion) || baseVersion < 0) return { ok: false, error: "Invalid request." };
  if (tooLarge(spec)) return { ok: false, error: "The mapping is larger than 256 KiB." };
  const result = await call<MappingEditOut>(`/v1/mappings/${datasetId}`, {
    method: "PUT",
    org: membership.org_id,
    body: { base_version: baseVersion, spec },
  });
  if (!result.ok) return failure(result.problem);
  revalidatePath(`/studio/mapping/${datasetId}`);
  revalidatePath("/studio/mapping");
  return { ok: true, saved: result.data };
}

export async function dryRun(datasetId: string, spec: EditableSpec): Promise<DryRunResult> {
  const { membership } = await requireContext();
  if (!id.safeParse(datasetId).success) return { ok: false, error: "Invalid request." };
  if (tooLarge(spec)) return { ok: false, error: "The mapping is larger than 256 KiB." };
  const ran = await call<MappingTrialOut>(`/v1/mappings/${datasetId}/dry-run`, { method: "POST", org: membership.org_id, body: { spec } });
  if (!ran.ok) return failure(ran.problem);
  // The rows stay in the tenant's database (ADR-0073): data-api serves them to the person who asked.
  const preview = await call<DryRunPreview>(`/v1/mappings/${datasetId}/previews/${ran.data.preview_id}`, {
    org: membership.org_id,
    service: "data",
  });
  return { ok: true, trial: ran.data, preview: preview.ok ? preview.data : null };
}

export async function decide(datasetId: string, specId: string, decision: "accept" | "reject"): Promise<DecideResult> {
  const { membership } = await requireContext();
  if (!id.safeParse(datasetId).success || !id.safeParse(specId).success || !["accept", "reject"].includes(decision)) {
    return { ok: false, error: "Invalid request." };
  }
  const result = await call<MappingDecisionOut>(`/v1/mappings/${specId}/decision`, {
    method: "POST",
    org: membership.org_id,
    body: { decision },
  });
  if (!result.ok) return failure(result.problem);
  revalidatePath(`/studio/mapping/${datasetId}`);
  revalidatePath("/studio/mapping");
  return { ok: true, decided: result.data };
}

export async function replay(tpsVersion: string | null): Promise<ReplayResult> {
  const { membership } = await requireContext();
  if (tpsVersion !== null && !semver.safeParse(tpsVersion).success) return { ok: false, error: "Invalid request." };
  const result = await call<ReplayOut>("/v1/tps/replay", {
    method: "POST",
    org: membership.org_id,
    body: tpsVersion ? { tps_version: tpsVersion } : {},
  });
  if (!result.ok) return failure(result.problem);
  return { ok: true, started: result.data };
}

export async function askTeam(datasetId: string, reason: string): Promise<AskResult> {
  const { membership } = await requireContext();
  if (!id.safeParse(datasetId).success || !isHelpReason(reason)) return { ok: false, error: "Invalid request." };
  const result = await call<ConciergeHelp>(`/v1/mappings/${datasetId}/help`, {
    method: "POST",
    org: membership.org_id,
    body: { reason },
  });
  if (!result.ok) return failure(result.problem);
  revalidatePath(`/studio/mapping/${datasetId}`);
  return { ok: true, asked: result.data };
}
