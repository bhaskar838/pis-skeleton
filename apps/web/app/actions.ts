"use server";

import { revalidatePath } from "next/cache";
import { cookies } from "next/headers";
import { redirect } from "next/navigation";
import { z } from "zod";

import { signOut } from "@/auth";
import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import { problemMessage } from "@/lib/problem";
import { CONSENT_NEXT, ONBOARDING_NEXT, profileFromForm } from "@/lib/profile";
import { getAccessToken, ORG_COOKIE } from "@/lib/session";

export interface ActionState {
  ok?: boolean;
  error?: string;
  message?: string;
}

const COOKIE_OPTS = { httpOnly: true, sameSite: "lax" as const, secure: process.env.AUTH_URL?.startsWith("https"), path: "/" };

export async function switchOrg(orgId: string): Promise<void> {
  const { me } = await requireContext();
  if (!me.memberships.some((m) => m.org_id === orgId)) return; // only orgs the user belongs to
  (await cookies()).set(ORG_COOKIE, orgId, { ...COOKIE_OPTS, maxAge: 60 * 60 * 24 * 365 });
  redirect("/");
}

export async function signOutAction(): Promise<void> {
  const session = await getAccessToken();
  const issuer = process.env.AUTH_KEYCLOAK_ISSUER ?? "";
  const back = encodeURIComponent(`${process.env.AUTH_URL ?? "http://localhost:3000"}/auth/sign-in?signed_out=1`);
  const hint = session?.idToken ? `&id_token_hint=${encodeURIComponent(session.idToken)}` : "";
  (await cookies()).delete(ORG_COOKIE);
  // End the Keycloak SSO session too, not only the app cookie.
  await signOut({ redirectTo: `${issuer}/protocol/openid-connect/logout?post_logout_redirect_uri=${back}${hint}&client_id=${process.env.AUTH_KEYCLOAK_ID ?? ""}` });
}

// ------------------------------------------------------------------------------------- G-01 and O-01
export async function updateOrgProfile(_: ActionState | null, form: FormData): Promise<ActionState> {
  const { membership } = await requireContext();
  const parsed = profileFromForm(form);
  if (!parsed.success) return { error: parsed.error.issues.map((i) => i.message).join("; ") };
  const { name, ...profile } = parsed.data;
  const result = await call(`/v1/orgs/${membership.org_id}/profile`, {
    method: "PATCH",
    org: membership.org_id,
    body: { name, business_profile: profile },
  });
  if (!result.ok) return { error: problemMessage(result.problem) };
  revalidatePath("/settings/org");
  revalidatePath("/");
  const next = form.get("next");
  if (typeof next === "string" && ONBOARDING_NEXT.has(next)) redirect(next);
  return { ok: true, message: "Organisation profile saved." };
}

// ------------------------------------------------------------------------------------------- O-04
const consentSchema = z.object({
  dpa_version: z.string().trim().min(1).max(40),
  accept_dpa: z.literal("on", { errorMap: () => ({ message: "Tick the box to accept the agreement." }) }),
  llm_mode: z.enum(["masked", "off", "self_hosted_only"]),
  retention: z.enum(["keep", "90", "365"]),
});

/** Accept the DPA shown and record the AI and retention choices (owners only; control-api enforces it). */
export async function saveConsent(_: ActionState | null, form: FormData): Promise<ActionState> {
  const { membership } = await requireContext();
  const parsed = consentSchema.safeParse(Object.fromEntries(form));
  if (!parsed.success) return { error: parsed.error.issues.map((i) => i.message).join("; ") };
  const { dpa_version, llm_mode, retention } = parsed.data;
  const result = await call("/v1/consent", {
    method: "PUT",
    org: membership.org_id,
    body: { dpa_version, accept_dpa: true, llm_mode, retention_landing_days: retention === "keep" ? null : Number(retention) },
  });
  if (!result.ok) return { error: problemMessage(result.problem) };
  revalidatePath("/onboarding/consent");
  revalidatePath("/sources/upload");
  revalidatePath("/");
  const next = form.get("next");
  if (typeof next === "string" && CONSENT_NEXT.has(next)) redirect(next);
  return { ok: true, message: "Saved. Thank you." };
}

// ------------------------------------------------------------------------------------------- G-02
const inviteSchema = z.object({
  email: z.string().trim().toLowerCase().email("Enter a valid e-mail address"),
  role: z.enum(["owner", "admin", "data_manager", "analyst", "viewer", "billing"]),
});

export async function inviteMember(_: ActionState | null, form: FormData): Promise<ActionState> {
  const { membership } = await requireContext();
  const parsed = inviteSchema.safeParse(Object.fromEntries(form));
  if (!parsed.success) return { error: parsed.error.issues.map((i) => i.message).join("; ") };
  const result = await call(`/v1/orgs/${membership.org_id}/invites`, { method: "POST", org: membership.org_id, body: parsed.data });
  if (!result.ok) return { error: problemMessage(result.problem) };
  revalidatePath("/settings/team");
  return { ok: true, message: `Invitation sent to ${parsed.data.email}.` };
}

export async function revokeInvite(form: FormData): Promise<void> {
  const { membership } = await requireContext();
  const id = z.string().uuid().parse(form.get("invite_id"));
  await call(`/v1/orgs/${membership.org_id}/invites/${id}`, { method: "DELETE", org: membership.org_id });
  revalidatePath("/settings/team");
}

export async function changeRole(_: ActionState | null, form: FormData): Promise<ActionState> {
  const { membership } = await requireContext();
  const id = z.string().uuid().safeParse(form.get("membership_id"));
  const role = inviteSchema.shape.role.safeParse(form.get("role"));
  if (!id.success || !role.success) return { error: "Invalid request." };
  const result = await call(`/v1/memberships/${id.data}`, { method: "PATCH", org: membership.org_id, body: { role: role.data } });
  if (!result.ok) return { error: problemMessage(result.problem) };
  revalidatePath("/settings/team");
  return { ok: true, message: "Role updated." };
}

export async function removeMember(form: FormData): Promise<void> {
  const { membership } = await requireContext();
  const id = z.string().uuid().parse(form.get("membership_id"));
  await call(`/v1/memberships/${id}`, { method: "DELETE", org: membership.org_id });
  revalidatePath("/settings/team");
}

// ------------------------------------------------------------------------------------- X-01 / G-06
export async function markNotificationRead(form: FormData): Promise<void> {
  const { membership } = await requireContext();
  const id = z.string().uuid().parse(form.get("notification_id"));
  await call(`/v1/notifications/${id}/read`, { method: "POST", org: membership.org_id });
  revalidatePath("/notifications");
  revalidatePath("/", "layout");
}

export async function markAllRead(): Promise<void> {
  const { membership } = await requireContext();
  await call("/v1/notifications/read-all", { method: "POST", org: membership.org_id });
  revalidatePath("/notifications");
  revalidatePath("/", "layout");
}

export async function savePreferences(_: ActionState | null, form: FormData): Promise<ActionState> {
  const { membership } = await requireContext();
  const types = form.getAll("event_type").map(String);
  const items = types.map((event_type) => ({
    event_type,
    email: form.get(`${event_type}:email`) === "on",
    in_app: form.get(`${event_type}:in_app`) === "on",
  }));
  const result = await call("/v1/notification-preferences", { method: "PUT", org: membership.org_id, body: { items } });
  if (!result.ok) return { error: problemMessage(result.problem) };
  revalidatePath("/settings/notifications");
  return { ok: true, message: "Preferences saved." };
}
