"use server";

/**
 * S-08 and S-09 server actions (ADR-0039): rename, pause or resume a source, and run a stored file again. The API has
 * the final word on each (permissions, names unique per organisation, which runs may be retried). S-03's and an API
 * source's (P4-T9a, ADR-0118): connect one, test its sign-in, sync it now, and change its streams, settings or
 * credential. A credential goes to control-api and nowhere else: never into a result, a log or a revalidated page.
 * An OAuth source (P4-T5b2, ADR-0122) is created without one; `startSignIn` asks control-api for the provider's sign-in
 * page, which the browser is sent to. `updateSchedule` sets how often an API source syncs (P4-T6a, ADR-0125).
 * `createWebhookSecret` (P4-T6c, ADR-0127) is the one action that returns a secret: the signing secret DCS just made,
 * for the person who asked to paste into their app's webhook settings, once. It is never kept by the web app.
 * A drive source (P4-T8b, ADR-0148): how its files are picked, a folder listed by DCS, and the picks saved; no
 * token passes through these. A database source (P5-T8a, ADR-0156): connect one, look into it, one table's columns, and
 * the tables it reads (through `updateConnection`); what its server shows, for its owner to compare, and a new key pair of
 * DCS's own (P5-T8c, ADR-0176): public halves only. Paired computers (S-07, P5-T8b, ADR-0164): a pairing code, shown
 * once and kept nowhere; the companies open in Tally on one, asked now; one of them, a folder or a database (P5-T5b,
 * ADR-0178) made a source; revoking. A database there is looked into, and its tables chosen, as any other's.
 */
import type {
  ApiSourceIn,
  BridgePairingCode,
  BridgeSettingsIn,
  BridgeSourceIn,
  DatabaseSourceIn,
  DatabaseSshIn,
  DatabaseTlsIn,
  DriveListing,
  DrivePicker,
  OAuthStart,
  Source,
  SourceCheck,
  SourceDiscover,
  SourceRun,
  SourceRunDetail,
  SourceScheduleIn,
  ServerCertificate,
  ShownHostKey,
  SourceTableDetail,
  SourceTables,
  TableChoice,
  TallyCompanies,
  WebhookSecret,
} from "@dcs/api-client";
import { revalidatePath } from "next/cache";
import { z } from "zod";

import { call } from "@/lib/api";
import { PROVIDER_ID } from "@/lib/connectors";
import { requireContext } from "@/lib/context";
import { TABLES_MAX } from "@/lib/databases";
import { problemMessage } from "@/lib/problem";
import { chosenTables } from "@/lib/sources";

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

// ---------------------------------------------------------------- API sources (S-03, S-08; P4-T9a)

export type CheckResult = { ok: true; check: SourceCheck } | { ok: false; error: string };
export type SyncResult = { ok: true; runId: string } | { ok: false; error: string; runId?: string };
export type SignInResult = { ok: true; url: string } | { ok: false; error: string };
export type WebhookSecretResult = { ok: true; webhook: WebhookSecret } | { ok: false; error: string };

const FIELD_MAX = 4096;
const streamsSchema = z.array(z.string().min(1).max(64)).max(200);
const credentialsSchema = z.record(z.string().min(1, "Fill in every field.").max(FIELD_MAX));
const settingsSchema = z.record(z.unknown());
const connectSchema = z.object({
  channel: z.literal("api"),
  connector: z.string().regex(/^[a-z][a-z0-9_]{1,47}$/),
  auth_type: z.string().min(1).max(64),
  credentials: credentialsSchema.optional(), // none for an OAuth source: it signs in at the provider's page
  name: z.string().trim().min(1, "Give the source a name.").max(120, "Use at most 120 characters."),
  settings: settingsSchema.default({}),
  streams: streamsSchema.min(1, "Choose at least one kind of data to read."),
});
/** The API's rules decide; a private key is refused here too, before it leaves this server (`readTrust`). */
const tlsSchema = z
  .object({
    mode: z.enum(["public", "ca", "pinned"]),
    certificate: z
      .string()
      .max(65_536, "The certificate is larger than 64 KiB.")
      .refine((pem) => !pem.includes("PRIVATE KEY"), "This holds a private key: send the certificate alone.")
      .nullable()
      .optional(),
    check_name: z.boolean(),
  })
  .strict();
const sshSchema = z
  .object({
    mode: z.enum(["direct", "tunnel"]),
    host: z.string().min(1).max(253).nullable().optional(),
    port: z.number().int().min(1).max(65_535),
    user: z.string().min(1).max(64).nullable().optional(),
    host_key: z.string().max(4096).nullable().optional(),
  })
  .strict();
const databaseSchema = connectSchema
  .omit({ streams: true, channel: true })
  .extend({ channel: z.literal("database"), tls: tlsSchema.optional(), ssh: sshSchema.optional() });
const columnName = z.string().min(1).max(300);
const tablesSchema = z
  .array(z.object({ stream: z.string().min(1).max(64), cursor: columnName.nullable(), key: z.array(columnName).max(32) }).strict())
  .max(TABLES_MAX, `One source reads at most ${TABLES_MAX} tables.`);
const connectionSchema = z
  .object({
    streams: streamsSchema.min(1, "Choose at least one kind of data to read.").optional(),
    tables: tablesSchema.optional(),
    settings: settingsSchema.optional(),
    credentials: credentialsSchema.optional(),
    tls: tlsSchema.optional(),
    ssh: sshSchema.optional(),
  })
  .refine((p) => Object.values(p).some((v) => v !== undefined), "Nothing to change.");

export async function connectApiSource(body: ApiSourceIn): Promise<SourceResult> {
  const { membership } = await requireContext();
  const parsed = connectSchema.safeParse(body);
  if (!parsed.success) return { ok: false, error: parsed.error.issues.map((i) => i.message).join("; ") };
  const result = await call<Source>("/v1/sources", { method: "POST", org: membership.org_id, body: parsed.data });
  if (!result.ok) return { ok: false, error: problemMessage(result.problem) };
  revalidatePath("/sources");
  return { ok: true, source: result.data };
}

/** The plan item a connect page was opened for (O-03, ADR-0145), done with the new source. Best effort: the source is
 * connected either way, and the owner can tick the item on O-03. */
async function tick(planItemId: string, sourceId: string): Promise<void> {
  const pid = id.safeParse(planItemId);
  if (!pid.success) return;
  const { membership } = await requireContext();
  const ticked = await call<unknown>(`/v1/acquisition-plan/${pid.data}`, {
    method: "PATCH",
    org: membership.org_id,
    body: { status: "connected", source_id: sourceId },
  });
  if (ticked.ok) revalidatePath("/onboarding/plan");
}

/** S-03 opened from O-03: connect the app, then tick its plan item. */
export async function connectPlannedSource(planItemId: string, body: ApiSourceIn): Promise<SourceResult> {
  const connected = await connectApiSource(body);
  if (connected.ok) await tick(planItemId, connected.source.id);
  return connected;
}

export async function updateConnection(
  sourceId: string,
  patch: {
    streams?: string[];
    tables?: TableChoice[];
    settings?: Record<string, unknown>;
    credentials?: Record<string, string>;
    tls?: DatabaseTlsIn;
    ssh?: DatabaseSshIn;
  },
): Promise<SourceResult> {
  const { membership } = await requireContext();
  const sid = id.safeParse(sourceId);
  const body = connectionSchema.safeParse(patch);
  if (!sid.success) return { ok: false, error: "Invalid request." };
  if (!body.success) return { ok: false, error: body.error.issues.map((i) => i.message).join("; ") };
  const result = await call<Source>(`/v1/sources/${sid.data}`, { method: "PATCH", org: membership.org_id, body: body.data });
  if (!result.ok) return { ok: false, error: problemMessage(result.problem) };
  revalidatePath(`/sources/${sid.data}`);
  return { ok: true, source: result.data };
}

const scheduleSchema = z.discriminatedUnion("kind", [
  z.object({ kind: z.literal("default") }).strict(),
  z.object({ kind: z.literal("custom"), every_minutes: z.number().int().min(1).max(10_080) }).strict(),
  z.object({ kind: z.literal("off") }).strict(),
]);

/** An API source's schedule (P4-T6a, ADR-0125): the panel's default, its own interval, or off. The API checks the
 * interval against the panel's shortest and says so in words. */
export async function updateSchedule(sourceId: string, schedule: SourceScheduleIn): Promise<SourceResult> {
  const { membership } = await requireContext();
  const sid = id.safeParse(sourceId);
  const body = scheduleSchema.safeParse(schedule);
  if (!sid.success || !body.success) return { ok: false, error: "Invalid request." };
  const result = await call<Source>(`/v1/sources/${sid.data}`, {
    method: "PATCH",
    org: membership.org_id,
    body: { schedule: body.data },
  });
  if (!result.ok) return { ok: false, error: problemMessage(result.problem) };
  revalidatePath("/sources");
  revalidatePath(`/sources/${sid.data}`);
  return { ok: true, source: result.data };
}

export async function checkSource(sourceId: string): Promise<CheckResult> {
  const { membership } = await requireContext();
  const sid = id.safeParse(sourceId);
  if (!sid.success) return { ok: false, error: "Invalid request." };
  const result = await call<SourceCheck>(`/v1/sources/${sid.data}/check`, { method: "POST", org: membership.org_id });
  if (!result.ok) return { ok: false, error: problemMessage(result.problem) };
  revalidatePath(`/sources/${sid.data}`);
  return { ok: true, check: result.data };
}

export async function syncSource(sourceId: string): Promise<SyncResult> {
  const { membership } = await requireContext();
  const sid = id.safeParse(sourceId);
  if (!sid.success) return { ok: false, error: "Invalid request." };
  const result = await call<SourceRun>(`/v1/sources/${sid.data}/sync`, { method: "POST", org: membership.org_id, body: {} });
  revalidatePath(`/sources/${sid.data}`);
  if (result.ok) return { ok: true, runId: result.data.id };
  const running = (result.problem as { run_id?: unknown }).run_id;
  const runId = typeof running === "string" && id.safeParse(running).success ? running : undefined;
  return { ok: false, error: problemMessage(result.problem), runId };
}

/** The provider's sign-in page for the source (ADR-0122): where the browser goes next. Only an http(s) address. */
export async function startSignIn(sourceId: string, provider: string): Promise<SignInResult> {
  const { membership } = await requireContext();
  const sid = id.safeParse(sourceId);
  if (!sid.success || !PROVIDER_ID.test(provider)) return { ok: false, error: "Invalid request." };
  const qs = new URLSearchParams({ source_id: sid.data });
  const result = await call<OAuthStart>(`/v1/oauth/${provider}/start?${qs}`, { org: membership.org_id });
  if (!result.ok) return { ok: false, error: problemMessage(result.problem) };
  let url: URL;
  try {
    url = new URL(result.data.authorize_url);
  } catch {
    return { ok: false, error: "The app's sign-in page could not be opened." };
  }
  if (url.protocol !== "https:" && url.protocol !== "http:") return { ok: false, error: "The app's sign-in page could not be opened." };
  return { ok: true, url: url.toString() };
}

/** A new signing secret for the source's webhooks (ADR-0127): DCS makes it and keeps it sealed for the acquire worker;
 * this answer, to the person who asked, is the only time it is shown. A secret made before stops being accepted. */
export async function createWebhookSecret(sourceId: string): Promise<WebhookSecretResult> {
  const { membership } = await requireContext();
  const sid = id.safeParse(sourceId);
  if (!sid.success) return { ok: false, error: "Invalid request." };
  const result = await call<WebhookSecret>(`/v1/sources/${sid.data}/webhook-secret`, { method: "POST", org: membership.org_id });
  if (!result.ok) return { ok: false, error: problemMessage(result.problem) };
  revalidatePath(`/sources/${sid.data}`); // the page shows when it was made, never the secret
  return { ok: true, webhook: result.data };
}

export type PickerResult = { ok: true; picker: DrivePicker } | { ok: false; error: string };
export type BrowseResult = { ok: true; listing: DriveListing } | { ok: false; error: string };

/** How this drive source's files are picked (ADR-0148): Google's values are public ones, never a token. */
export async function drivePicker(sourceId: string): Promise<PickerResult> {
  const { membership } = await requireContext();
  const sid = id.safeParse(sourceId);
  if (!sid.success) return { ok: false, error: "Invalid request." };
  const result = await call<DrivePicker>(`/v1/sources/${sid.data}/picker`, { org: membership.org_id });
  if (!result.ok) return { ok: false, error: problemMessage(result.problem) };
  return { ok: true, picker: result.data };
}

const folderId = z
  .string()
  .regex(/^[A-Za-z0-9!._:@,-]{1,300}$/)
  .optional();

/** One folder of a OneDrive or Dropbox source, listed by the acquire worker (ADR-0148). */
export async function browseDrive(sourceId: string, folder?: string, drive?: string): Promise<BrowseResult> {
  const { membership } = await requireContext();
  const sid = id.safeParse(sourceId);
  const f = folderId.safeParse(folder);
  const d = folderId.safeParse(drive);
  if (!sid.success || !f.success || !d.success) return { ok: false, error: "Invalid request." };
  const qs = new URLSearchParams();
  if (f.data) qs.set("folder", f.data);
  if (d.data) qs.set("drive", d.data);
  const result = await call<DriveListing>(`/v1/sources/${sid.data}/drive${qs.size ? `?${qs}` : ""}`, { org: membership.org_id });
  if (!result.ok) return { ok: false, error: problemMessage(result.problem) };
  return { ok: true, listing: result.data };
}

const picksSchema = z
  .array(
    z
      .object({
        id: z.string().regex(/^[A-Za-z0-9!._:@-]{1,200}$/),
        name: z.string().min(1).max(255),
        drive_id: z
          .string()
          .regex(/^[A-Za-z0-9!._:@-]{1,200}$/)
          .nullable()
          .optional(),
      })
      .strict(),
  )
  .min(1, "Pick at least one file.")
  .max(50, "Pick at most 50 files.");

/** The drive source's picks, replaced (ADR-0147). Only IDs and names: never a token. */
export async function saveDriveFiles(sourceId: string, picks: unknown): Promise<SourceResult> {
  const { membership } = await requireContext();
  const sid = id.safeParse(sourceId);
  const body = picksSchema.safeParse(picks);
  if (!sid.success) return { ok: false, error: "Invalid request." };
  if (!body.success) return { ok: false, error: body.error.issues.map((i) => i.message).join("; ") };
  const files = body.data.map((p) => (p.drive_id ? p : { id: p.id, name: p.name }));
  const result = await call<Source>(`/v1/sources/${sid.data}/files`, { method: "PUT", org: membership.org_id, body: { files } });
  if (!result.ok) return { ok: false, error: problemMessage(result.problem) };
  revalidatePath(`/sources/${sid.data}`);
  return { ok: true, source: result.data };
}

// ---------------------------------------------------------------- database sources (S-04, S-08; P5-T8a, ADR-0156)

export type LookResult = { ok: true; tables: SourceTables; looking: boolean } | { ok: false; error: string };
export type TableResult = { ok: true; table: SourceTableDetail } | { ok: false; error: string };

/** Connect a database as the read-only user the snippet made. Its password goes to control-api and nowhere else; one
 * signed in to at its vendor's page, or with a key DCS makes, sends none. */
export async function connectDatabase(body: DatabaseSourceIn): Promise<SourceResult> {
  const { membership } = await requireContext();
  const parsed = databaseSchema.safeParse(body);
  if (!parsed.success) return { ok: false, error: parsed.error.issues.map((i) => i.message).join("; ") };
  const result = await call<Source>("/v1/sources", { method: "POST", org: membership.org_id, body: parsed.data });
  if (!result.ok) return { ok: false, error: problemMessage(result.problem) };
  revalidatePath("/sources");
  return { ok: true, source: result.data };
}

/** S-04 opened from O-03 (ADR-0167): connect the database, then tick its plan item. */
export async function connectPlannedDatabase(planItemId: string, body: DatabaseSourceIn): Promise<SourceResult> {
  const connected = await connectDatabase(body);
  if (connected.ok) await tick(planItemId, connected.source.id);
  return connected;
}

/** Look into the database now. A large one takes longer than a request may: `looking`, and `foundTables` says when. */
export async function lookIntoDatabase(sourceId: string): Promise<LookResult> {
  const { membership } = await requireContext();
  const sid = id.safeParse(sourceId);
  if (!sid.success) return { ok: false, error: "Invalid request." };
  const result = await call<SourceDiscover>(`/v1/sources/${sid.data}/discover`, { method: "POST", org: membership.org_id });
  if (!result.ok) return { ok: false, error: problemMessage(result.problem) };
  if (!result.data.tables) return { ok: false, error: "Only a database source has tables." };
  return { ok: true, tables: result.data.tables, looking: result.data.looking };
}

/** What DCS found when it last looked; nothing is asked of the database. */
export async function foundTables(sourceId: string): Promise<LookResult> {
  const { membership } = await requireContext();
  const sid = id.safeParse(sourceId);
  if (!sid.success) return { ok: false, error: "Invalid request." };
  const result = await call<SourceTables>(`/v1/sources/${sid.data}/tables`, { org: membership.org_id });
  if (!result.ok) return { ok: false, error: problemMessage(result.problem) };
  return { ok: true, tables: result.data, looking: false };
}

/** One table's columns, as DCS last found them. */
export async function tableColumns(sourceId: string, stream: string): Promise<TableResult> {
  const { membership } = await requireContext();
  const sid = id.safeParse(sourceId);
  if (!sid.success || !/^[a-z0-9_]{1,64}$/.test(stream)) return { ok: false, error: "Invalid request." };
  const result = await call<SourceTableDetail>(`/v1/sources/${sid.data}/tables/${stream}`, { org: membership.org_id });
  if (!result.ok) return { ok: false, error: problemMessage(result.problem) };
  return { ok: true, table: result.data };
}

export type CertificateResult = { ok: true; shown: ServerCertificate } | { ok: false; error: string };
export type HostKeyResult = { ok: true; shown: ShownHostKey } | { ok: false; error: string };

/** The certificate the database's server shows now, unverified, for its owner to compare (ADR-0166). */
export async function serverCertificate(sourceId: string): Promise<CertificateResult> {
  const { membership } = await requireContext();
  const sid = id.safeParse(sourceId);
  if (!sid.success) return { ok: false, error: "Invalid request." };
  const result = await call<ServerCertificate>(`/v1/sources/${sid.data}/certificate`, { method: "POST", org: membership.org_id });
  if (!result.ok) return { ok: false, error: problemMessage(result.problem) };
  return { ok: true, shown: result.data };
}

/** The host key the source's SSH server shows now, for its owner to compare and confirm (ADR-0175). */
export async function sshHostKey(sourceId: string): Promise<HostKeyResult> {
  const { membership } = await requireContext();
  const sid = id.safeParse(sourceId);
  if (!sid.success) return { ok: false, error: "Invalid request." };
  const result = await call<ShownHostKey>(`/v1/sources/${sid.data}/ssh-host-key`, { method: "POST", org: membership.org_id });
  if (!result.ok) return { ok: false, error: problemMessage(result.problem) };
  return { ok: true, shown: result.data };
}

/** A new key pair of DCS's own for the source, in place of the one it holds: only the public half is ever answered. */
export async function makeKeyPair(sourceId: string): Promise<SourceResult> {
  const { membership } = await requireContext();
  const sid = id.safeParse(sourceId);
  if (!sid.success) return { ok: false, error: "Invalid request." };
  const result = await call<Source>(`/v1/sources/${sid.data}/key-pair`, { method: "POST", org: membership.org_id });
  if (!result.ok) return { ok: false, error: problemMessage(result.problem) };
  revalidatePath(`/sources/${sid.data}`);
  return { ok: true, source: result.data };
}

// ---------------------------------------------------------------- paired computers (S-07, S-08; P5-T8b, ADR-0164)

export type PairingResult = { ok: true; code: BridgePairingCode } | { ok: false; error: string };
export type CompaniesResult = { ok: true; answer: TallyCompanies } | { ok: false; error: string };
export type RevokeResult = { ok: true } | { ok: false; error: string };
/** `runId`: its first sync, when it could be started. */
export type ConnectedResult = { ok: true; source: Source; runId?: string } | { ok: false; error: string; sourceId?: string };

const booksDay = z
  .string()
  .regex(/^\d{4}-\d{2}-\d{2}$/, "Choose a day, or leave it empty.")
  .nullable();
const onComputerSchema = z
  .object({
    channel: z.literal("bridge"),
    name: z.string().trim().min(1, "Give the source a name.").max(120, "Use at most 120 characters."),
    agent_id: id,
    resource_id: id,
    company: z.object({ guid: z.string().min(1).max(100), name: z.string().min(1).max(200) }).strict().optional(), // a Tally's
    from_day: booksDay.optional(),
  })
  .strict();
const bridgeSettingsSchema = z.object({ agent_id: id, resource_id: id, from_day: booksDay }).strict();

/** A code that pairs one computer: this answer, to the person who asked, is the only time it is shown. */
export async function createPairingCode(): Promise<PairingResult> {
  const { membership } = await requireContext();
  const result = await call<BridgePairingCode>("/v1/bridge/pairing-codes", { method: "POST", org: membership.org_id });
  if (!result.ok) return { ok: false, error: problemMessage(result.problem) };
  return { ok: true, code: result.data };
}

/** The computer is disconnected at once, for good; its sources stop until another is chosen for them. */
export async function revokeAgent(agentId: string): Promise<RevokeResult> {
  const { membership } = await requireContext();
  const aid = id.safeParse(agentId);
  if (!aid.success) return { ok: false, error: "Invalid request." };
  const result = await call<unknown>(`/v1/bridge/agents/${aid.data}`, { method: "DELETE", org: membership.org_id });
  if (!result.ok) return { ok: false, error: problemMessage(result.problem) };
  revalidatePath("/sources/bridge");
  revalidatePath("/sources");
  return { ok: true };
}

/** The companies open in Tally on a paired computer, asked now: it may take most of a minute to answer. */
export async function listCompanies(agentId: string, resourceId: string): Promise<CompaniesResult> {
  const { membership } = await requireContext();
  const aid = id.safeParse(agentId);
  const rid = id.safeParse(resourceId);
  if (!aid.success || !rid.success) return { ok: false, error: "Invalid request." };
  const result = await call<TallyCompanies>(`/v1/bridge/agents/${aid.data}/companies`, {
    method: "POST",
    org: membership.org_id,
    body: { resource_id: rid.data },
  });
  if (!result.ok) return { ok: false, error: problemMessage(result.problem) };
  return { ok: true, answer: result.data };
}

/** A Tally company, a folder or a database made a source, and its first sync asked for, but for a database's: nothing is
 * read of one before its tables are chosen. It is connected whether or not the sync could start: the source's page offers
 * it again, and says why. */
export async function connectOnComputer(body: BridgeSourceIn): Promise<ConnectedResult> {
  const { membership } = await requireContext();
  const parsed = onComputerSchema.safeParse(body);
  if (!parsed.success) return { ok: false, error: parsed.error.issues.map((i) => i.message).join("; ") };
  const result = await call<Source>("/v1/sources", { method: "POST", org: membership.org_id, body: parsed.data });
  if (!result.ok) {
    const held = id.safeParse((result.problem as { source_id?: unknown }).source_id);
    return { ok: false, error: problemMessage(result.problem), sourceId: held.success ? held.data : undefined };
  }
  revalidatePath("/sources");
  revalidatePath("/sources/bridge");
  if (chosenTables(result.data)) return { ok: true, source: result.data };
  const synced = await syncSource(result.data.id);
  return { ok: true, source: result.data, runId: synced.ok ? synced.runId : undefined };
}

/** S-07 opened from O-03 (ADR-0167): the same, then the plan item ticked with it. */
export async function connectPlannedOnComputer(planItemId: string, body: BridgeSourceIn): Promise<ConnectedResult> {
  const connected = await connectOnComputer(body);
  if (connected.ok) await tick(planItemId, connected.source.id);
  return connected;
}

/** Where a source is read, and a company from which day: all of it, replaced. The company itself never changes. */
export async function updateBridgeSettings(sourceId: string, settings: BridgeSettingsIn): Promise<SourceResult> {
  const { membership } = await requireContext();
  const sid = id.safeParse(sourceId);
  const body = bridgeSettingsSchema.safeParse(settings);
  if (!sid.success) return { ok: false, error: "Invalid request." };
  if (!body.success) return { ok: false, error: body.error.issues.map((i) => i.message).join("; ") };
  const result = await call<Source>(`/v1/sources/${sid.data}`, {
    method: "PATCH",
    org: membership.org_id,
    body: { bridge: body.data },
  });
  if (!result.ok) return { ok: false, error: problemMessage(result.problem) };
  revalidatePath("/sources");
  revalidatePath(`/sources/${sid.data}`);
  return { ok: true, source: result.data };
}
