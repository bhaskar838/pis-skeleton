/**
 * API sources (S-03, S-08; P4-T9a, ADR-0118): the form a connector's spec draws (its key auths, their fields, its
 * settings and streams), what each sign-in check's reason means, and the body `POST /v1/sources` takes. The API checks
 * everything again; these checks only spare a round trip. A credential's value never leaves the form but to the API.
 */
import type { ApiSourceIn, Connector, ConnectorAuth, ConnectorAuthField, ConnectorStream } from "@dcs/api-client";

import type { ReasonText } from "./ingest";
import { type ParamField, paramFields, parseParams, readParams, type Values } from "./mytools";

/** The auths a person can sign in with by typing: every one but OAuth (P4-T5b), which has no fields to type. */
export function keyAuths(connector: Pick<Connector, "auth">): ConnectorAuth[] {
  return connector.auth.filter((a) => a.type !== "oauth2" && (a.fields ?? []).length > 0);
}

/** An auth type in words: the spec names types, not titles. */
export function authLabel(type: string): string {
  return (
    {
      api_key: "API key",
      api_key_pair: "Key ID and secret",
      basic: "Username and password",
      bearer: "Access token",
      oauth2: "Sign in with the app",
    }[type] ?? type.replaceAll("_", " ")
  );
}

/** A connector's name in words: its ID with a capital (the spec has no title). */
export function connectorLabel(id: string): string {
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
  const fields = input.auth.fields ?? [];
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
      credentials: credentialValues(fields, input.values),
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
  connector_unknown: { title: "Connector not available", help: "This release does not ship the source's connector." },
  source_needs_reauth: { title: "Sign in again", help: "The app stopped accepting the credential. Save a new one in Settings." },
  source_paused: { title: "Source paused", help: "The source was paused before the sync began." },
  source_deleted: { title: "Source removed", help: "The source was removed before the sync began." },
};

export function checkReason(code: string | null | undefined): ReasonText | undefined {
  if (!code) return undefined;
  return CHECK_REASONS[code] ?? { title: "Stopped", help: `The sync stopped (${code}).` };
}
