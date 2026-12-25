/**
 * Database sources (S-04, S-08, S-09; P5-T8a, ADR-0156): the engines this release connects, the snippet that makes
 * DCS's read-only user, the body `POST /v1/sources` takes, and the tables an owner chooses. The API checks everything
 * again. A password lives in the form until control-api has it: the snippet is filled in here, in the browser, so the
 * password never travels to be put into it.
 */
import type { Connector, DatabaseSourceIn, SourceColumn, SourceTable, TableChoice } from "@dcs/api-client";

import { credentialErrors, credentialValues, SOURCE_NAME_MAX } from "./connectors";
import type { ReasonText } from "./ingest";

export const TABLES_MAX = 200; // the API's limit for one source
export const SHOWN_MAX = 100; // rows drawn at once: a database may hold five thousand tables
export const READER = "dcs_reader"; // the read-only user S-04 suggests

/** The connectors that read a database, for S-04; S-03 offers the others. */
export function databaseConnectors<T extends Pick<Connector, "database">>(connectors: T[]): T[] {
  return connectors.filter((c) => Boolean(c.database));
}

export function appConnectors<T extends Pick<Connector, "database">>(connectors: T[]): T[] {
  return connectors.filter((c) => !c.database);
}

// ---------------------------------------------------------------- the read-only user

type Quoting = { quote: (name: string) => string; literal: (text: string) => string; namespace: string };

/** MySQL's way, and MariaDB's: a backslash in a text escapes too. One database is one source: there is no schema. */
const MYSQL: Quoting = {
  quote: (name) => `\`${name.replaceAll("`", "``")}\``,
  literal: (text) => `'${text.replaceAll("\\", "\\\\").replaceAll("'", "''")}'`,
  namespace: "",
};

/** MongoDB's snippet is JavaScript, run in its own shell. A source is one database there too. */
const MONGODB: Quoting = { quote: JSON.stringify, literal: JSON.stringify, namespace: "" };

/** What the snippet needs of an engine: how it quotes a name, and the namespace most databases keep their tables in. */
const SNIPPETS: Record<string, Quoting> = {
  postgres: {
    quote: (name) => `"${name.replaceAll('"', '""')}"`,
    literal: (text) => `'${text.replaceAll("'", "''")}'`,
    namespace: "public",
  },
  mysql: MYSQL,
  mariadb: MYSQL,
  mongodb: MONGODB,
};

export function defaultNamespace(engine: string): string {
  return SNIPPETS[engine]?.namespace ?? "";
}

/**
 * The snippet with what the owner typed: names quoted and the password a literal, as the engine writes them, so a
 * value with a quote in it stays a value. What is not typed yet stays a marker (`<password>`). An engine this file
 * does not know how to quote for keeps its snippet as the spec has it.
 */
export function snippetText(engine: string, text: string, values: Record<string, string>): string {
  const how = SNIPPETS[engine];
  if (!how) return text;
  return text.replace(/'\{\{(\w+)\}\}'|\{\{(\w+)\}\}/g, (_, literal?: string, name?: string) => {
    const key = literal ?? name ?? "";
    const value = Object.prototype.hasOwnProperty.call(values, key) ? (values[key] ?? "").trim() : "";
    if (literal) return value ? how.literal(value) : `'<${key}>'`;
    return value ? how.quote(value) : `<${key}>`;
  });
}

const LETTERS = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"; // none that read alike

/** A password for the new user, made in the browser: 32 letters and digits, so no engine needs it escaped. */
export function newPassword(length = 32, random: (bytes: Uint8Array) => Uint8Array = (b) => crypto.getRandomValues(b)): string {
  const fair = 256 - (256 % LETTERS.length); // a byte above it would make the first letters likelier
  let out = "";
  while (out.length < length) {
    for (const byte of random(new Uint8Array(length))) {
      if (byte < fair && out.length < length) out += LETTERS[byte % LETTERS.length];
    }
  }
  return out;
}

// ---------------------------------------------------------------- connecting

/** The body of `POST /v1/sources` for a database, or what is wrong with the form. */
export function databaseBody(input: {
  connector: Pick<Connector, "connector" | "auth">;
  name: string;
  values: Record<string, string>;
  settings: Record<string, unknown>;
}): { body: DatabaseSourceIn } | { errors: Record<string, string> } {
  const auth = input.connector.auth[0];
  const fields = auth?.fields ?? [];
  const typed = credentialValues(fields, input.values);
  const errors: Record<string, string> = Object.fromEntries(
    Object.entries(credentialErrors(fields, typed)).map(([k, v]) => [`credentials.${k}`, v]),
  );
  const name = input.name.trim();
  if (name === "") errors.name = "Give the source a name.";
  else if (name.length > SOURCE_NAME_MAX) errors.name = `Use at most ${SOURCE_NAME_MAX} characters.`;
  if (Object.keys(errors).length > 0) return { errors };
  return {
    body: {
      channel: "database",
      connector: input.connector.connector,
      auth_type: auth?.type ?? "",
      name,
      settings: input.settings,
      credentials: typed,
    },
  };
}

/** What a failed check, look or sync of a database means, by the connector's reason code (never the engine's words). */
export const DATABASE_REASONS: Record<string, ReasonText> = {
  unauthorized: {
    title: "The database refused the sign-in",
    help: "It did not accept this user and password. Check that the snippet was run, then type the password again.",
  },
  forbidden: {
    title: "Not allowed",
    help: "The server does not let this user in from DCS's address, or lets them read nothing here. Run the snippet's GRANT lines again, for each schema DCS should read.",
  },
  not_found: { title: "Not found", help: "The server has no database, or no table, by this name. Check the settings." },
  rate_limited: { title: "The database is busy", help: "It has no free connections for now. Try again later." },
  unreachable: {
    title: "DCS could not reach the database",
    help: "Check the host and port, and that its firewall accepts connections from DCS. A database that is not open to the internet needs an SSH tunnel or the DCS Bridge, which are coming.",
  },
  vendor_error: { title: "The database had a problem", help: "It answered with an error of its own. Try again later." },
  invalid_settings: { title: "Settings do not fit", help: "The database does not accept these settings. Check the host, the port and the names." },
  blocked_address: {
    title: "Address not allowed",
    help: "DCS connects only to public internet addresses, and this host has a private one. A database inside your network needs an SSH tunnel or the DCS Bridge, which are coming.",
  },
  tls_failed: {
    title: "The connection could not be secured",
    help: "DCS reads a database only over TLS, with a certificate for this host name that a public authority signed. Check the host name, and that the server offers TLS.",
  },
  cost_limit: {
    title: "It would cost you too much",
    help: "The warehouse charges you for what DCS's queries scan, and this would pass the limit DCS keeps to in one sync. A view costs the most, or a table whose changes are not read by the column it is partitioned by: choose the table behind the view, or that column.",
  },
  version_unsupported: {
    title: "The server is too old",
    help: "DCS cannot read this version of the database. The oldest one it reads is named beside the snippet.",
  },
  ssh_host_key_unconfirmed: {
    title: "Confirm the SSH server's host key",
    help: "DCS signs in to your SSH server only once you have confirmed it is yours: compare the fingerprint it shows with the server's own, in Settings.",
  },
  ssh_host_key_changed: {
    title: "Your SSH server is not the one you confirmed",
    help: "It showed another host key, so DCS did not sign in. If the server was replaced, compare its new key in Settings and confirm it. If nobody replaced it, someone else may be answering in its place.",
  },
  ssh_unreachable: {
    title: "DCS could not reach your SSH server",
    help: "Check its host and port, that it runs, and that its firewall accepts connections from DCS.",
  },
  ssh_refused: {
    title: "Your SSH server did not let DCS in",
    help: "Check the user, and that DCS's line, as Settings shows it, is in that user's authorized_keys file on the server.",
  },
  ssh_forward_refused: {
    title: "Your SSH server did not let DCS through to the database",
    help: "Its rules allow another address, or none. Put the line Settings shows in authorized_keys again, and check that AllowTcpForwarding is not off in the server's sshd_config.",
  },
  ssh_database_unreachable: {
    title: "Your SSH server could not reach the database",
    help: "DCS got in, but the server found no database at this host and port. Use the name and port the server itself connects to it by.",
  },
  timed_out: { title: "The database took too long", help: "A query ran past the time DCS allows. An index on the column changes are read by usually helps." },
  table_too_large: {
    title: "Too large to read whole",
    help: "The table has no key and holds more rows than one sync reads. Name the columns that identify a row, on the Tables tab.",
  },
  key_not_unique: {
    title: "The chosen key does not identify a row",
    help: "Some rows share the columns named as its key, or leave them empty. Choose others on the Tables tab.",
  },
  connector_unknown: { title: "Connector not available", help: "This release does not ship the source's connector." },
  source_needs_reauth: { title: "The database stopped accepting the sign-in", help: "Save the user's new password in Settings." },
  source_paused: { title: "Source paused", help: "The source was paused before the sync began." },
  source_deleted: { title: "Source removed", help: "The source was removed before the sync began." },
};

export function databaseReason(code: string | null | undefined): ReasonText | undefined {
  if (!code) return undefined;
  if (Object.prototype.hasOwnProperty.call(DATABASE_REASONS, code)) return DATABASE_REASONS[code];
  return { title: "Stopped", help: `The sync stopped (${code}).` };
}

// ---------------------------------------------------------------- the tables

/** How each chosen table is read, by the name DCS gives it. */
export type Picks = Record<string, Omit<TableChoice, "stream">>;

export function picksOf(tables: TableChoice[]): Picks {
  return Object.fromEntries(tables.map(({ stream, cursor, key }) => [stream, { cursor, key }]));
}

/** What the API takes: every chosen table, by name. */
export function choicesOf(picks: Picks): TableChoice[] {
  return Object.entries(picks)
    .map(([stream, pick]) => ({ stream, ...pick }))
    .sort((a, b) => (a.stream < b.stream ? -1 : 1));
}

export function samePicks(a: Picks, b: Picks): boolean {
  return JSON.stringify(choicesOf(a)) === JSON.stringify(choicesOf(b));
}

/** Whether DCS can tell this table's rows apart: by its own key, or by the columns the owner named. */
export function hasKey(table: Pick<SourceTable, "key">, pick?: Picks[string]): boolean {
  return table.key.length > 0 || (pick?.key.length ?? 0) > 0;
}

/** A table just ticked: read by its likeliest column when it has a key, else whole. The owner sees it and may change it. */
export function firstPick(table: Pick<SourceTable, "key" | "cursors">): Picks[string] {
  return { cursor: table.key.length > 0 ? (table.cursors[0] ?? null) : null, key: [] };
}

/** The columns changes can be read by: DCS's proposals first, then the rest once the columns are known. */
export function cursorChoices(table: Pick<SourceTable, "cursors">, columns: SourceColumn[] | undefined, current: string | null): string[] {
  const out = [...table.cursors, ...(columns ?? []).filter((c) => c.cursor).map((c) => c.name)];
  if (current) out.push(current);
  return [...new Set(out)];
}

/** The pick with these key columns, in the table's own order. Changes cannot be read without a key. */
export function withKey(pick: Picks[string], key: string[], columns: SourceColumn[]): Picks[string] {
  const ordered = columns.map((c) => c.name).filter((n) => key.includes(n));
  return { cursor: ordered.length > 0 ? pick.cursor : null, key: ordered };
}

export function rowsText(rows: number | null): string {
  if (rows === null) return "size not known";
  return `about ${rows.toLocaleString("en-IN")} ${rows === 1 ? "row" : "rows"}`;
}

/** The tables a search finds: each word somewhere in the table's name. */
export function findTables<T extends Pick<SourceTable, "title" | "stream">>(tables: T[], q: string): T[] {
  const words = q.toLocaleLowerCase().split(/\s+/).filter(Boolean);
  if (words.length === 0) return tables;
  return tables.filter((t) => words.every((w) => t.title.toLocaleLowerCase().includes(w) || t.stream.includes(w)));
}

/** Chosen tables DCS did not find when it last looked: dropped, renamed, or no longer readable by its user. */
export function missingTables(picks: Picks, tables: Pick<SourceTable, "stream">[]): string[] {
  const found = new Set(tables.map((t) => t.stream));
  return Object.keys(picks)
    .filter((s) => !found.has(s))
    .sort();
}
