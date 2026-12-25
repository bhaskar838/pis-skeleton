/**
 * API sources (S-03, S-08; P4-T9a, ADR-0118): the form a connector's spec draws (its key auths, their fields, its
 * settings and streams), what each sign-in check's reason means, and the body `POST /v1/sources` takes. The API checks
 * everything again; these checks only spare a round trip. A credential's value never leaves the form but to the API.
 * An OAuth sign-in (P4-T5b2, ADR-0122) has no fields: the person signs in at the provider's own page, which sends them
 * back to `/oauth/callback`; `signinTarget` says where that route goes next and `signinNotice` what the page says.
 */
import type { ApiSourceIn, Connector, ConnectorAuth, ConnectorAuthField, ConnectorStream } from "@dcs/api-client";

import type { ReasonText } from "./ingest";
import { type ParamField, paramFields, parseParams, readParams, type Values } from "./mytools";

/** The auths a person can sign in with by typing: every one but OAuth (P4-T5b), which has no fields to type. */
export function keyAuths(connector: Pick<Connector, "auth">): ConnectorAuth[] {
  return connector.auth.filter((a) => a.type !== "oauth2" && (a.fields ?? []).length > 0);
}

/** The connector's OAuth sign-in, if it has one: the provider's own page, no fields (P4-T5b2, ADR-0122). */
export function oauthAuth(connector: Pick<Connector, "auth">): ConnectorAuth | undefined {
  return connector.auth.find((a) => a.type === "oauth2" && typeof a.provider === "string" && a.provider !== "");
}

/** Every way S-03 offers to sign in: the key auths, then OAuth. */
export function signInAuths(connector: Pick<Connector, "auth">): ConnectorAuth[] {
  const oauth = oauthAuth(connector);
  return [...keyAuths(connector), ...(oauth ? [oauth] : [])];
}

const PROVIDERS: Record<string, string> = { hubspot: "HubSpot" };

/** An OAuth provider's name in words: the files name providers by ID. */
export function providerLabel(id: string | null | undefined): string {
  if (!id) return "the app";
  return PROVIDERS[id] ?? connectorLabel(id);
}

/** An auth as S-03's choice names it: OAuth by its provider. */
export function authOption(auth: Pick<ConnectorAuth, "type" | "provider">): string {
  return auth.type === "oauth2" ? `Sign in with ${providerLabel(auth.provider)}` : authLabel(auth.type);
}

/** An auth type in words: the spec names types, not titles. */
export function authLabel(type: string): string {
  return (
    {
      api_key: "API key",
      api_key_pair: "Key ID and secret",
      basic: "Username and password",
      bearer: "Access token",
      generated_key_pair: "A key DCS made",
      oauth2: "Sign in with the app",
    }[type] ?? type.replaceAll("_", " ")
  );
}

const NAMES: Record<string, string> = {
  bigquery: "BigQuery",
  mariadb: "MariaDB",
  mongodb: "MongoDB",
  mssql: "SQL Server",
  mysql: "MySQL",
  odbc: "Access or ODBC data source", // what a driver on the owner's computer reads (ADR-0180)
  postgres: "PostgreSQL",
};

/** A connector's name in words: its ID with a capital (the spec has no title), or the name its ID cannot give. */
export function connectorLabel(id: string): string {
  const named = own(NAMES, id) ? NAMES[id] : undefined;
  if (named) return named;
  const w = id.replaceAll("_", " ");
  return w.charAt(0).toUpperCase() + w.slice(1);
}

const FIELD_MAX = 4096; // the contract's MAX_FIELD

function matches(pattern: string, value: string): boolean {
  try {
    return new RegExp(pattern).test(value);
  } catch {
    return true; // a pattern this browser cannot read: the API checks it
  }
}

/**
 * What each typed field breaks, as the API's `credential_errors` checks it: every field is required, a string within
 * its length that matches its pattern. The message names the rule, never the value.
 */
export function credentialErrors(fields: ConnectorAuthField[], values: Record<string, string>): Record<string, string> {
  const errors: Record<string, string> = {};
  for (const f of fields) {
    const value = values[f.name] ?? "";
    if (value === "") errors[f.name] = "Required.";
    else if (value.length > (f.max_length ?? FIELD_MAX)) errors[f.name] = `At most ${f.max_length ?? FIELD_MAX} characters.`;
    else if (f.pattern && !matches(f.pattern, value)) errors[f.name] = `This does not look like a ${f.title.toLowerCase()}.`;
  }
  return errors;
}

/** Only the auth's own fields, trimmed of the spaces a paste brings: the API refuses any other name. */
export function credentialValues(fields: ConnectorAuthField[], values: Record<string, string>): Record<string, string> {
  return Object.fromEntries(fields.map((f) => [f.name, (values[f.name] ?? "").trim()]));
}

/** The streams a new source reads unless the person chooses: those the spec marks `default`. */
export function defaultStreams(streams: Pick<ConnectorStream, "name" | "default">[]): string[] {
  return streams.filter((s) => s.default).map((s) => s.name);
}

/** How a stream is read: from where the last sync stopped when it has a cursor, else all of it each time. */
export function readMode(stream: Pick<ConnectorStream, "cursor_field">): string {
  return stream.cursor_field ? "New and changed records each sync" : "Everything, each sync";
}

export interface SettingsForm {
  fields: ParamField[];
  simple: boolean;
  values: Values;
  json: string;
}

/** The settings form for a connector's `config_schema`, starting from a source's current settings or the defaults. */
export function settingsForm(schema: unknown, current: Record<string, unknown> = {}): SettingsForm {
  const { fields, simple } = paramFields(schema);
  const values: Values = Object.fromEntries(
    fields.map((f) => {
      const now = current[f.name];
      if (f.kind === "boolean") return [f.name, typeof now === "boolean" ? now : f.defaultValue === true];
      if (typeof now === "string" || typeof now === "number") return [f.name, String(now)];
      return [f.name, typeof f.defaultValue === "string" ? f.defaultValue : ""];
    }),
  );
  return { fields, simple, values, json: JSON.stringify(current, null, 2) };
}

/** The form's settings, or what is wrong with each field (`json` for the JSON form). Empty optional fields are left out. */
export function readSettings(
  form: Pick<SettingsForm, "fields" | "simple">,
  values: Values,
  json: string,
): { settings: Record<string, unknown> } | { errors: Record<string, string> } {
  if (!form.simple) {
    const parsed = parseParams(json);
    return "error" in parsed ? { errors: { json: parsed.error.replace("parameters", "settings") } } : { settings: parsed.params };
  }
  const read = readParams(form.fields, values);
  return Object.keys(read.errors).length > 0 ? { errors: read.errors } : { settings: read.params };
}

/** Whether settings name another host than the ones saved: DCS sends the credential it holds to no other host, so it is
 * typed again (ADR-0166; the API's rule). */
export function hostChanged(connector: Pick<Connector, "hosts">, saved: Record<string, unknown>, now: Record<string, unknown>): boolean {
  const host = (v: unknown) => String(v ?? "").trim().replace(/[./]+$/, "").toLowerCase();
  return connector.hosts.some((name) => host(saved[name]) !== host(now[name]));
}

export const SOURCE_NAME_MAX = 120;

/** The body of `POST /v1/sources`, or what is wrong with the form. */
export function connectBody(input: {
  connector: string;
  name: string;
  auth: ConnectorAuth;
  values: Record<string, string>;
  settings: Record<string, unknown>;
  streams: string[];
}): { body: ApiSourceIn } | { errors: Record<string, string> } {
  const oauth = input.auth.type === "oauth2"; // signs in at the provider's page: no credential in the body
  const fields = oauth ? [] : (input.auth.fields ?? []);
  const errors: Record<string, string> = Object.fromEntries(
    Object.entries(credentialErrors(fields, credentialValues(fields, input.values))).map(([k, v]) => [`credentials.${k}`, v]),
  );
  const name = input.name.trim();
  if (name === "") errors.name = "Give the source a name.";
  else if (name.length > SOURCE_NAME_MAX) errors.name = `Use at most ${SOURCE_NAME_MAX} characters.`;
  if (input.streams.length === 0) errors.streams = "Choose at least one kind of data to read.";
  if (Object.keys(errors).length > 0) return { errors };
  return {
    body: {
      channel: "api",
      connector: input.connector,
      auth_type: input.auth.type,
      ...(oauth ? {} : { credentials: credentialValues(fields, input.values) }),
      name,
      settings: input.settings,
      streams: [...input.streams].sort(),
    },
  };
}

/** What a failed sign-in check or sync means, by the connector's reason code (never the app's own words). */
export const CHECK_REASONS: Record<string, ReasonText> = {
  unauthorized: {
    title: "Sign-in refused",
    help: "The app did not accept these credentials. Check them, or make new ones in the app, and save them again.",
  },
  forbidden: {
    title: "Not allowed",
    help: "The app accepted the credentials, but the account or its plan may not read this data.",
  },
  not_found: { title: "Account not found", help: "The app did not find the account or address. Check the settings." },
  rate_limited: { title: "The app asked us to slow down", help: "It kept refusing requests for now. Try again later." },
  unreachable: { title: "The app did not answer", help: "It could not be reached. Try again in a few minutes." },
  vendor_error: {
    title: "The app had a problem",
    help: "It answered with an error, or with something its API does not document. Try again later.",
  },
  invalid_settings: { title: "Settings do not fit", help: "The settings or credentials do not fit what the app expects." },
  blocked_address: { title: "Address not allowed", help: "DCS only connects to public internet addresses." },
  file_too_large: {
    title: "A file was too large",
    help: "A picked file is larger than this workspace accepts for uploads. It was skipped; the others were read.",
  },
  connector_unknown: { title: "Connector not available", help: "This release does not ship the source's connector." },
  source_needs_reauth: { title: "Sign in again", help: "The app stopped accepting the credential. Save a new one in Settings." },
  source_paused: { title: "Source paused", help: "The source was paused before the sync began." },
  source_deleted: { title: "Source removed", help: "The source was removed before the sync began." },
};

export function checkReason(code: string | null | undefined): ReasonText | undefined {
  if (!code) return undefined;
  return CHECK_REASONS[code] ?? { title: "Stopped", help: `The sync stopped (${code}).` };
}

// ---------------------------------------------------------------- OAuth sign-in (P4-T5b2, ADR-0122)

/** A provider ID as the API names one: the route's path segment. */
export const PROVIDER_ID = /^[a-z][a-z0-9_]{1,47}$/;
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

export type SigninKey = "ok" | "denied" | "expired" | "used" | "invalid" | "code_invalid" | "not_completed" | "unavailable" | "failed";

/** What the callback's answer means, by control-api's problem slug. */
const SIGNIN_SLUGS: Record<string, SigninKey> = {
  "oauth-denied": "denied",
  "oauth-state-expired": "expired",
  "oauth-state-used": "used",
  "oauth-state-invalid": "invalid",
  "oauth-code-invalid": "code_invalid",
  "oauth-not-completed": "not_completed",
  "oauth-unavailable": "unavailable",
  "oauth-app-missing": "unavailable",
};

export interface SigninText {
  tone: "success" | "danger" | "warning";
  title: string;
  help: string;
}

export const SIGNIN_OUTCOMES: Record<SigninKey, SigninText> = {
  ok: { tone: "success", title: "Signed in", help: "DCS holds the app's sign-in, encrypted. Test it or sync now." },
  denied: {
    tone: "warning",
    title: "Sign-in not allowed",
    help: "The sign-in was cancelled or refused at the app. Sign in again when you are ready.",
  },
  expired: { tone: "warning", title: "The sign-in took too long", help: "It must finish within ten minutes. Sign in again." },
  used: { tone: "warning", title: "That sign-in was finished already", help: "Sign in again if the source still asks for it." },
  invalid: {
    tone: "danger",
    title: "This sign-in was not started for you",
    help: "Start it again from the source's page, signed in to DCS as yourself and in the same organisation.",
  },
  code_invalid: { tone: "danger", title: "The app sent no usable sign-in", help: "Sign in again." },
  not_completed: {
    tone: "danger",
    title: "DCS could not finish signing in",
    help: "Sign in again. If it keeps failing, the app may be unavailable.",
  },
  unavailable: { tone: "danger", title: "Signing in to apps is not available", help: "It is not set up on this deployment yet." },
  failed: { tone: "danger", title: "The sign-in did not finish", help: "Sign in again from the source's page." },
};

/** Why an exchange did not finish, by the acquire worker's reason code (never the vendor's words). */
const SIGNIN_REASONS: Record<string, string> = {
  code_refused: "The app refused the sign-in code. Sign in again.",
  app_refused: "The app did not accept DCS's registration with it. Ask the DCS team.",
  app_missing: "DCS's registration with this app is not set up on this deployment yet.",
  unreachable: "The app did not answer. Try again in a few minutes.",
  vendor_error: "The app answered with something DCS could not use. Try again later.",
  blocked_address: "DCS only connects to public internet addresses.",
  unavailable: "DCS could not finish it just now. Try again shortly.",
};

/** Whether `key` is one of the table's own words (never a name the prototype brings, such as `toString`). */
function own(table: object, key: unknown): key is string {
  return typeof key === "string" && Object.prototype.hasOwnProperty.call(table, key);
}

/** The callback's query for control-api: only the state, the code, OAuth's error and a regional server, each within its length. */
export function callbackQuery(params: URLSearchParams): URLSearchParams | undefined {
  const state = params.get("state");
  if (!state || state.length > 1024) return undefined;
  const out = new URLSearchParams({ state });
  const code = params.get("code") ?? params.get("spapi_oauth_code"); // Amazon names its code so (ADR-0137)
  const error = params.get("error");
  if (code !== null) out.set("code", code.slice(0, 4096));
  if (error !== null) out.set("error", error.slice(0, 64));
  // An account's own server (ADR-0130, ADR-0136): Zoho names its region's in `accounts-server`, Shopify the shop in
  // `shop`; control-api checks it.
  const server = params.get("accounts-server") ?? params.get("shop");
  if (server !== null) out.set("server", server.slice(0, 200));
  // QuickBooks names the company signed in to (ADR-0133); control-api checks it against the provider's pattern.
  const realm = params.get("realmId");
  if (realm !== null) out.set("realmId", realm.slice(0, 64));
  // Amazon names the seller signed in (ADR-0137); control-api checks it against the provider's pattern.
  const seller = params.get("selling_partner_id");
  if (seller !== null) out.set("selling_partner_id", seller.slice(0, 64));
  return out;
}

/**
 * Where `/oauth/callback` sends the browser: the source, with what happened, or the sources list when the answer names
 * no source. Only fixed words go into the address: never the state, the code or the app's words.
 */
export function signinTarget(
  outcome: { ok: true; sourceId: string } | { ok: false; slug?: string; sourceId?: unknown; reason?: unknown },
): string {
  if (outcome.ok) return UUID.test(outcome.sourceId) ? `/sources/${outcome.sourceId}?signin=ok` : "/sources?signin=ok";
  const key: SigninKey = (own(SIGNIN_SLUGS, outcome.slug) && SIGNIN_SLUGS[outcome.slug]) || "failed";
  const qs = new URLSearchParams({ signin: key });
  if (own(SIGNIN_REASONS, outcome.reason)) qs.set("reason", outcome.reason);
  return typeof outcome.sourceId === "string" && UUID.test(outcome.sourceId) ? `/sources/${outcome.sourceId}?${qs}` : `/sources?${qs}`;
}

/** What a page says after a sign-in, from its address; a value this app did not put there says nothing. */
export function signinNotice(signin: string | undefined, reason?: string): SigninText | undefined {
  if (!own(SIGNIN_OUTCOMES, signin)) return undefined;
  const text = SIGNIN_OUTCOMES[signin as SigninKey];
  const why = own(SIGNIN_REASONS, reason) ? SIGNIN_REASONS[reason] : undefined;
  return why ? { ...text, help: why } : text;
}

type SignedIn = { auth_type: string; credential: boolean } | null;

/** An OAuth source, an app's or a warehouse's, that needs its owner to sign in: none held yet, or it stopped being
 * accepted. */
export function needsSignIn(source: { status: string; api?: SignedIn; database?: SignedIn }): boolean {
  const how = source.api ?? source.database;
  return how?.auth_type === "oauth2" && (!how.credential || source.status === "needs_reauth");
}
