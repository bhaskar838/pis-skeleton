"use server";

import { problemMessage, type Schemas } from "@dcs/api-client";
import { revalidatePath } from "next/cache";
import { redirect } from "next/navigation";
import { z } from "zod";

import { signOut } from "@/auth";
import { call, getAccessToken } from "@/lib/api";
import { DIGEST, REPOSITORY, TOOL_ID, toolHref, VERSION, versionHref } from "@/lib/tools";
import { filterFrom, FLEET, fleetHref, MAX_RELEASE_FILE, percentFrom, REASONS, RELEASE_VERSION, releaseFrom, ROLLOUT } from "@/lib/bridge";
import { aliasesFrom, CATALOG_ID, entryHref, MAX_ALIASES, rateProblem } from "@/lib/registry";

export interface ActionState {
  ok?: boolean;
  error?: string;
  message?: string;
}

export async function staffSignOut(): Promise<void> {
  const session = await getAccessToken();
  const issuer = process.env.AUTH_KEYCLOAK_ISSUER ?? "";
  const back = encodeURIComponent(`${process.env.AUTH_URL ?? "http://localhost:3001"}/auth/sign-in`);
  const hint = session?.idToken ? `&id_token_hint=${encodeURIComponent(session.idToken)}` : "";
  await signOut({ redirectTo: `${issuer}/protocol/openid-connect/logout?post_logout_redirect_uri=${back}${hint}&client_id=${process.env.AUTH_KEYCLOAK_ID ?? ""}` });
}

const deprovisionSchema = z.object({
  org_id: z.string().uuid(),
  confirm_slug: z.string().min(1, "Type the tenant slug to confirm"),
  reason: z.string().trim().min(3, "Give a reason (min 3 characters)").max(500),
  pending_days: z.coerce.number().int().min(7).max(30),
});

export async function deprovisionTenant(_: ActionState | null, form: FormData): Promise<ActionState> {
  const parsed = deprovisionSchema.safeParse(Object.fromEntries(form));
  if (!parsed.success) return { error: parsed.error.issues.map((i) => i.message).join("; ") };
  const { org_id, ...body } = parsed.data;
  const result = await call(`/v1/admin/tenants/${org_id}/deprovision`, { method: "POST", body });
  if (!result.ok) return { error: problemMessage(result.problem) };
  revalidatePath(`/tenants/${org_id}`);
  return { ok: true, message: "Deprovisioning started. Every step is recorded in the tenant's audit log." };
}

export async function retryProvisioning(form: FormData): Promise<void> {
  const id = z.string().uuid().parse(form.get("org_id"));
  await call(`/v1/admin/tenants/${id}/retry-provisioning`, { method: "POST" });
  revalidatePath(`/tenants/${id}`);
}

export async function runVerification(): Promise<void> {
  await call("/v1/admin/audit/verify", { method: "POST" });
  revalidatePath("/security");
}

const flagSchema = z.object({
  key: z.string().regex(/^[a-z][a-z0-9_.-]{1,63}$/, "Lowercase key, e.g. system.maintenance"),
  scope: z.enum(["global", "plan", "org"]),
  scope_id: z.string().max(64).optional().default(""),
  value: z.string().min(1, "Value is required"),
});

export async function upsertFlag(_: ActionState | null, form: FormData): Promise<ActionState> {
  const parsed = flagSchema.safeParse(Object.fromEntries(form));
  if (!parsed.success) return { error: parsed.error.issues.map((i) => i.message).join("; ") };
  let value: unknown;
  try {
    value = JSON.parse(parsed.data.value);
  } catch {
    return { error: "Value must be JSON, e.g. true, 10 or \"text\"." };
  }
  const result = await call("/v1/admin/flags", { method: "PUT", body: { ...parsed.data, value } });
  if (!result.ok) return { error: problemMessage(result.problem) };
  revalidatePath("/settings");
  return { ok: true, message: `Saved ${parsed.data.key}.` };
}

export async function deleteFlag(form: FormData): Promise<void> {
  const key = String(form.get("key"));
  const scope = String(form.get("scope"));
  const scopeId = String(form.get("scope_id") ?? "");
  await call(`/v1/admin/flags/${encodeURIComponent(key)}?scope=${scope}&scope_id=${encodeURIComponent(scopeId)}`, { method: "DELETE" });
  revalidatePath("/settings");
}

export async function setMaintenance(form: FormData): Promise<void> {
  const on = form.get("on") === "true";
  await call("/v1/admin/flags", { method: "PUT", body: { key: "system.maintenance", scope: "global", scope_id: "", value: on } });
  revalidatePath("/settings");
  redirect("/settings");
}

const caseSchema = z.object({
  case_id: z.string().uuid(),
  status: z.enum(["", "open", "in_progress", "waiting_tenant", "resolved", "closed"]).default(""),
  assign: z.enum(["", "me", "nobody"]).default(""),
});

/** M-08: change a concierge case's status or take it (ADR-0078); the API audits it in the tenant's chain. */
export async function updateConciergeCase(_: ActionState | null, form: FormData): Promise<ActionState> {
  const parsed = caseSchema.safeParse(Object.fromEntries(form));
  if (!parsed.success) return { error: "Invalid request." };
  const { case_id, status, assign } = parsed.data;
  const body = { ...(status ? { status } : {}), ...(assign ? { assign } : {}) };
  if (!Object.keys(body).length) return { error: "Choose a status or an assignment." };
  const result = await call(`/v1/admin/concierge/${case_id}`, { method: "PATCH", body });
  if (!result.ok) return { error: problemMessage(result.problem) };
  revalidatePath(`/concierge/${case_id}`);
  revalidatePath("/concierge");
  return { ok: true, message: "Saved. The change is in the tenant's audit log." };
}

const importSchema = z.object({
  repository: z.string().trim().min(1, "Name the repository, e.g. tools/ref.echo").max(255).regex(REPOSITORY, "Lower-case path components only, e.g. tools/ref.echo"),
  digest: z.string().trim().regex(DIGEST, "Give the image's digest: sha256: and 64 hex digits. A tag is not accepted."),
});

/** M-09: import a tool version by image digest (ADR-0085). Its contract test starts on its own (ADR-0111). */
export async function importToolVersion(_: ActionState | null, form: FormData): Promise<ActionState> {
  const parsed = importSchema.safeParse(Object.fromEntries(form));
  if (!parsed.success) return { error: parsed.error.issues.map((i) => i.message).join("; ") };
  const result = await call<Schemas["ImportOut"]>("/v1/admin/registry/tools", { method: "POST", body: parsed.data });
  if (!result.ok) return { error: problemMessage(result.problem) };
  const v = result.data;
  revalidatePath("/tools");
  if (!v.created) return { ok: true, message: `That image is ${v.tool_id} ${v.version}, imported already.` };
  redirect(versionHref(v.tool_id, v.version));
}

const versionSchema = z.object({
  tool_id: z.string().regex(TOOL_ID),
  version: z.string().regex(VERSION),
  action: z.enum(["publish", "test", "retire"]),
  confirm: z.string().optional(),
});

const VERSION_ROUTE = { publish: "publish", test: "contract-test", retire: "retire" } as const;
const VERSION_DONE = {
  publish: "Published. Every organisation it suits is offered it now.",
  test: "Contract test started. Its report replaces this one when it finishes.",
  retire: "Retired for good. It never runs again.",
} as const;

/** M-09: publish a version, test it again or retire it (ADR-0112, ADR-0110 §4); the API audits each. */
export async function changeToolVersion(_: ActionState | null, form: FormData): Promise<ActionState> {
  const parsed = versionSchema.safeParse(Object.fromEntries(form));
  if (!parsed.success) return { error: "Invalid request." };
  const { tool_id, version, action, confirm } = parsed.data;
  if (action === "retire" && confirm !== "yes") return { error: "Tick the box to confirm: retiring is for good." };
  const result = await call(`/v1/admin/registry/tools/${tool_id}/versions/${version}/${VERSION_ROUTE[action]}`, { method: "POST" });
  if (!result.ok) return { error: problemMessage(result.problem) };
  revalidatePath(versionHref(tool_id, version));
  revalidatePath(toolHref(tool_id));
  revalidatePath("/tools");
  return { ok: true, message: VERSION_DONE[action] };
}

const retireToolSchema = z.object({ tool_id: z.string().regex(TOOL_ID), confirm: z.string().trim() });

/** M-09: retire a tool and every version that could run, for good (ADR-0110 §4). */
export async function retireToolForGood(_: ActionState | null, form: FormData): Promise<ActionState> {
  const parsed = retireToolSchema.safeParse(Object.fromEntries(form));
  if (!parsed.success) return { error: "Invalid request." };
  const { tool_id, confirm } = parsed.data;
  if (confirm !== tool_id) return { error: "Type the tool's ID to confirm: retiring is for good." };
  const result = await call(`/v1/admin/registry/tools/${tool_id}/retire`, { method: "POST" });
  if (!result.ok) return { error: problemMessage(result.problem) };
  revalidatePath(toolHref(tool_id));
  revalidatePath("/tools");
  return { ok: true, message: "Retired, with every version that could run. It takes no new versions." };
}

// --- M-04, the connector registry (ADR-0132): the operator's values only; the API checks each again --------------
const connectorSchema = z.object({
  catalog_id: z.string().regex(CATALOG_ID),
  enabled: z.enum(["yes", "no"]),
  aliases: z.string().max(3000).default(""),
  notes: z.string().max(2000).default(""),
  rate: z.string().max(20).default(""),
  spec_rate: z.string().max(20).default(""),
});

export async function changeConnector(_: ActionState | null, form: FormData): Promise<ActionState> {
  const parsed = connectorSchema.safeParse(Object.fromEntries(form));
  if (!parsed.success) return { error: "Check the values and try again." };
  const { catalog_id, enabled, aliases, notes, rate, spec_rate } = parsed.data;
  const names = aliasesFrom(aliases);
  if (names.length > MAX_ALIASES) return { error: `At most ${MAX_ALIASES} aliases.` };
  const problem = rateProblem(rate, spec_rate ? Number(spec_rate) : null);
  if (problem) return { error: problem };
  const body = {
    enabled: enabled === "yes",
    operator_aliases: names,
    operator_notes: notes.trim() || null,
    rate_per_second: rate.trim() ? Number(rate) : null,
  };
  const result = await call<Schemas["CatalogAdminEntryOut"]>(`/v1/admin/connectors/${catalog_id}`, { method: "PATCH", body });
  if (!result.ok) return { error: problemMessage(result.problem) };
  revalidatePath(entryHref(catalog_id));
  revalidatePath("/connectors");
  return { ok: true, message: "Saved. Every source of the connector follows it from its next sync." };
}

const triageSchema = z.object({
  name_key: z.string().min(1).max(120),
  action: z.enum(["merge", "research", "reject"]),
  catalog_id: z.string().default(""),
});

export async function triageCandidate(_: ActionState | null, form: FormData): Promise<ActionState> {
  const parsed = triageSchema.safeParse(Object.fromEntries(form));
  if (!parsed.success) return { error: "Check the values and try again." };
  const { name_key, action } = parsed.data;
  const catalog_id = parsed.data.catalog_id.trim();
  if (action === "merge" && !CATALOG_ID.test(catalog_id)) return { error: "Name the catalog entry it is, by its ID." };
  const body = action === "merge" ? { name_key, action, catalog_id } : { name_key, action };
  const result = await call<{ rows: number }>("/v1/admin/catalog/candidates/triage", { method: "POST", body });
  if (!result.ok) return { error: problemMessage(result.problem) };
  revalidatePath("/connectors/candidates");
  const n = result.data.rows;
  return { ok: true, message: `Done for ${n} ${n === 1 ? "organisation" : "organisations"}.` };
}

// --- M-06, the Bridge fleet (ADR-0169, ADR-0170): releases and their rollout, and ending a pairing --------------
/** Take `release.json` as it is: the API alone judges its signature. */
export async function importRelease(_: ActionState | null, form: FormData): Promise<ActionState> {
  const file = form.get("file");
  if (!(file instanceof File) || !file.size) return { error: "Choose the release.json file." };
  if (file.size > MAX_RELEASE_FILE) return { error: "That file is too large to be a release.json." };
  const body = releaseFrom(await file.text());
  if (!body) return { error: "That is not a release.json: it needs a manifest, its signature and the key's ID." };
  const result = await call<Schemas["ReleaseImported"]>("/v1/admin/bridge/releases", { method: "POST", body });
  if (!result.ok) return { error: problemMessage(result.problem) };
  revalidatePath(FLEET);
  const { version, created } = result.data;
  return { ok: true, message: created ? `Taken: ${version}. It is offered to no one yet.` : `${version} is here already.` };
}

const rolloutSchema = z.object({
  version: z.string().regex(RELEASE_VERSION),
  action: z.enum(["percent", "pause", "resume", "withdraw"]),
  percent: z.string().max(10).default(""),
  confirm: z.string().optional(),
});

/** How far a release is rolled out; the API audits each change, and the relay follows it within a minute. */
export async function changeRollout(_: ActionState | null, form: FormData): Promise<ActionState> {
  const parsed = rolloutSchema.safeParse(Object.fromEntries(form));
  if (!parsed.success) return { error: "Invalid request." };
  const { version, action, confirm } = parsed.data;
  if (action === "withdraw" && confirm !== "yes") return { error: "Tick the box to confirm: withdrawing is for good." };
  const percent = percentFrom(parsed.data.percent);
  if (action === "percent" && percent === null) return { error: "Give a whole number from 0 to 100." };
  const body = action === "percent" ? { rollout_percent: percent } : { status: ROLLOUT[action].status };
  const result = await call<Schemas["ReleaseOut"]>(`/v1/admin/bridge/releases/${version}`, { method: "PATCH", body });
  if (!result.ok) return { error: problemMessage(result.problem) };
  revalidatePath(FLEET);
  return { ok: true, message: "Saved. Computers follow it within a minute or two." };
}

const revokeSchema = z.object({
  agent_id: z.string().uuid(),
  reason: z.string().refine((r) => Object.hasOwn(REASONS, r)),
  back: z.string().max(600).default(""),
});

/** End a computer's pairing, then the same list without it. */
export async function revokeComputer(_: ActionState | null, form: FormData): Promise<ActionState> {
  const parsed = revokeSchema.safeParse(Object.fromEntries(form));
  if (!parsed.success) return { error: "Choose a reason." };
  const { agent_id, reason, back } = parsed.data;
  const result = await call(`/v1/admin/bridge/agents/${agent_id}/revoke`, { method: "POST", body: { reason } });
  if (!result.ok) return { error: problemMessage(result.problem) };
  revalidatePath(FLEET);
  // read again rather than followed: an address from a form may only ever be this page's own
  const list = fleetHref(filterFrom(Object.fromEntries(new URLSearchParams(back))));
  redirect(`${list}${list.includes("?") ? "&" : "?"}done=revoked`);
}
