/**
 * Database sources (S-04, S-08, S-09; P5-T8a, ADR-0156): the engines this release connects, the snippet that makes
 * DCS's read-only user, the body `POST /v1/sources` takes, and the tables an owner chooses. The API checks everything
 * again. A password lives in the form until control-api has it: the snippet is filled in here, in the browser, so the
 * password never travels to be put into it. How a database is reached and trusted (P5-T8c, ADR-0176): directly or
 * through its owner's SSH server, and by whose certificate; and the warehouses, asked at their vendor's own address.
 */
import type {
  Connector,
  ConnectorAuth,
  DatabaseSource,
  DatabaseSourceIn,
  DatabaseSsh,
  DatabaseSshIn,
  DatabaseTls,
  DatabaseTlsIn,
  SourceColumn,
  SourceTable,
  TableChoice,
} from "@dcs/api-client";

import { authLabel, credentialErrors, credentialValues, hostChanged, providerLabel, SOURCE_NAME_MAX } from "./connectors";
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

/** The engines asked over their vendor's own address, which charges their owner for what is asked
 * (`connector_spec.WAREHOUSES`): no host to name, no certificate to trust, no SSH server. */
const WAREHOUSES = new Set(["bigquery", "snowflake"]);

export function isWarehouse(connector: string | null | undefined): boolean {
  return WAREHOUSES.has(connector ?? "");
}

/** Whether DCS can reach this kind of database through an SSH server of its owner's (ADR-0175). */
export function takesSsh(connector: Pick<Connector, "database">): boolean {
  return connector.database?.networks.includes("ssh") ?? false;
}

/** The engines DCS Bridge reads on a computer in their owner's office (`BRIDGE_ENGINES` in control-api's catalog). */
const IN_OFFICE = new Set(["postgres", "mysql", "mariadb", "oracle", "mssql"]);

export function readsInOffice(connector: string): boolean {
  return IN_OFFICE.has(connector);
}

/** What S-04's list says of an engine: how DCS gets to it. */
export function engineLine(connector: Pick<Connector, "connector" | "database">): string {
  if (isWarehouse(connector.connector)) return "At its vendor's own address, reading only";
  return takesSsh(connector) ? "Over TLS or through your SSH server, with a read-only user" : "Over TLS, with a read-only user";
}

// ---------------------------------------------------------------- the read-only user

/** The way a warehouse or a database signs DCS in with a key DCS makes for the source itself (ADR-0174). */
export const GENERATED = "generated_key_pair";

/** The ways S-04 offers to sign in, in the spec's order: fields to type, the vendor's own page, or DCS's own key. */
export function databaseAuths(connector: Pick<Connector, "auth">): ConnectorAuth[] {
  return connector.auth.filter((a) => (a.type === "oauth2" ? Boolean(a.provider) : a.type === GENERATED || (a.fields ?? []).length > 0));
}

/** A sign-in as the choice between them names it: a provider's page, or the one thing to paste. */
export function databaseAuthOption(auth: ConnectorAuth): string {
  if (auth.type === "oauth2") return `Sign in with ${providerLabel(auth.provider)}`;
  const only = auth.fields?.length === 1 ? auth.fields[0] : undefined;
  return only?.title ?? authLabel(auth.type);
}

type Quoting = {
  quote: (name: string) => string;
  literal: (text: string) => string;
  namespace: string;
  /** The name as it stands after an @ sign, where that is another way of writing it. */
  after?: (name: string) => string;
  /** What stands for a value not typed yet; `<name>` without it. */
  missing?: (key: string) => string;
  /** A password that is no text to the engine, but written as a name is. */
  password?: (typed: string) => string;
};

/** MySQL's way, and MariaDB's: a backslash in a text escapes too. One database is one source: there is no schema. */
const MYSQL: Quoting = {
  quote: (name) => `\`${name.replaceAll("`", "``")}\``,
  literal: (text) => `'${text.replaceAll("\\", "\\\\").replaceAll("'", "''")}'`,
  namespace: "",
};

/** MongoDB's snippet is JavaScript, run in its own shell. A source is one database there too. */
const MONGODB: Quoting = { quote: JSON.stringify, literal: JSON.stringify, namespace: "" };

/** One word of a shell command: as it is when nothing in it means anything to a shell, else in quotes. */
const shellWord = (text: string) => (/^[A-Za-z0-9._:-]+$/.test(text) ? text : `'${text.replaceAll("'", "'\\''")}'`);

/** BigQuery's are commands for Google's Cloud Shell; its one name is the project's. A project of an organisation's
 * domain (`example.com:shop`) is written the other way round in a service account's address. */
const BIGQUERY: Quoting = {
  quote: shellWord,
  literal: shellWord,
  namespace: "",
  after: (name) => shellWord(name.includes(":") ? name.split(":").reverse().join(".") : name),
  missing: () => "PROJECT_ID", // a shell reads < and > itself
};

/** Snowflake keeps a name written without quotes in capitals, and DCS reads a plain name the same way: it stays
 * without. Any other is quoted, and one its owner typed in quotes is that exact name. */
const SNOWFLAKE: Quoting = {
  quote: (name) => {
    if (/^[A-Za-z_][A-Za-z0-9_$]*$/.test(name)) return name;
    const exact = name.length > 2 && name.startsWith('"') && name.endsWith('"') ? name.slice(1, -1).replaceAll('""', '"') : name;
    return `"${exact.replaceAll('"', '""')}"`;
  },
  literal: MYSQL.literal,
  namespace: "",
};

const ORACLE_PLAIN = /^[A-Za-z][A-Za-z0-9_$#]*$/;
const inQuotes = (name: string) => `"${name.replaceAll('"', '""')}"`;

/** Oracle keeps a name written without quotes in capitals too. The snippet names the schema as a text, which has to be
 * the name as it is kept; a password stands in double quotes, which none may hold. */
const ORACLE: Quoting = {
  quote: (name) => (ORACLE_PLAIN.test(name) ? name : inQuotes(name)),
  literal: (name) => {
    const exact = name.length > 2 && name.startsWith('"') && name.endsWith('"') ? name.slice(1, -1) : name;
    return `'${(ORACLE_PLAIN.test(name) ? name.toUpperCase() : exact).replaceAll("'", "''")}'`;
  },
  namespace: "",
  password: inQuotes,
};

/** SQL Server's names stand in brackets, and a password is a text in Unicode: without the N, a letter its own code page
 * lacks would become another. */
const MSSQL: Quoting = {
  quote: (name) => `[${name.replaceAll("]", "]]")}]`,
  literal: (text) => `N'${text.replaceAll("'", "''")}'`,
  namespace: "dbo",
  password: (typed) => `N'${typed.replaceAll("'", "''")}'`,
};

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
  bigquery: BIGQUERY,
  snowflake: SNOWFLAKE,
  oracle: ORACLE,
  mssql: MSSQL,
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
  const missing = how.missing ?? ((key: string) => `<${key}>`);
  return text.replace(/'\{\{(\w+)\}\}'|\{\{(\w+)\}\}/g, (_, literal: string | undefined, name: string | undefined, at: number) => {
    const key = literal ?? name ?? "";
    const value = Object.prototype.hasOwnProperty.call(values, key) ? (values[key] ?? "").trim() : "";
    if (literal) return value ? how.literal(value) : `'${missing(key)}'`;
    if (!value) return missing(key);
    if (how.password && key === "password") return how.password(value);
    return how.after && text[at - 1] === "@" ? how.after(value) : how.quote(value);
  });
}

/** What a snippet is filled in with: the settings by their names, the credential, and what a warehouse calls its
 * database (BigQuery's project). */
export function snippetValues(settings: Record<string, unknown>, more: Record<string, string> = {}): Record<string, string> {
  const typed = Object.fromEntries(Object.entries(settings).map(([k, v]) => [k, v === undefined || v === null ? "" : String(v)]));
  return { ...typed, database: typed.database ?? typed.project ?? "", ...more };
}

const LETTERS = "ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789"; // none that read alike

/** A password for the new user, made in the browser: letters and digits, so no engine needs it escaped, as many as an
 * Oracle before 23ai takes, and some of each kind, as many servers' own rules ask. */
export function newPassword(length = 30, random: (bytes: Uint8Array) => Uint8Array = (b) => crypto.getRandomValues(b)): string {
  const fair = 256 - (256 % LETTERS.length); // a byte above it would make the first letters likelier
  for (;;) {
    let out = "";
    while (out.length < length) {
      for (const byte of random(new Uint8Array(length))) {
        if (byte < fair && out.length < length) out += LETTERS[byte % LETTERS.length];
      }
    }
    if (/[A-Z]/.test(out) && /[a-z]/.test(out) && /\d/.test(out)) return out;
  }
}

// ---------------------------------------------------------------- connecting

/** The body of `POST /v1/sources` for a database, or what is wrong with the form. A sign-in at a vendor's page and a
 * key DCS makes have no fields, so nothing to send. `ssh` and `tls` are sent only where they are not the usual way. */
export function databaseBody(input: {
  connector: Pick<Connector, "connector" | "auth">;
  auth?: ConnectorAuth;
  name: string;
  values: Record<string, string>;
  settings: Record<string, unknown>;
  ssh?: DatabaseSshIn;
  tls?: DatabaseTlsIn;
}): { body: DatabaseSourceIn } | { errors: Record<string, string> } {
  const auth = input.auth ?? input.connector.auth[0];
  const fields = auth?.type === "oauth2" ? [] : (auth?.fields ?? []);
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
      ...(fields.length > 0 ? { credentials: typed } : {}),
      ...(input.ssh?.mode === "tunnel" ? { ssh: input.ssh } : {}),
      ...(input.tls && input.tls.mode !== "public" ? { tls: input.tls } : {}),
    },
  };
}

// ---------------------------------------------------------------- the way there: an SSH server (ADR-0175)

export interface SshForm {
  mode: DatabaseSshIn["mode"];
  host: string;
  port: string;
  user: string;
}

/** The form for the SSH server a source is reached through, or for one it is not yet. */
export function sshForm(now?: DatabaseSsh | null): SshForm {
  if (!now) return { mode: "direct", host: "", port: "22", user: "dcs" };
  return { mode: "tunnel", host: now.host, port: String(now.port), user: now.user };
}

/** What the API takes, or what is wrong with each field; its own rules, said here first. */
export function readSsh(form: SshForm): { ssh: DatabaseSshIn } | { errors: Record<string, string> } {
  if (form.mode === "direct") return { ssh: { mode: "direct", port: 22 } };
  const host = form.host.trim();
  const user = form.user.trim();
  const port = form.port.trim() === "" ? 22 : Number(form.port);
  const errors: Record<string, string> = {};
  if (host === "") errors.host = "Required.";
  else if (!/^[A-Za-z0-9._:-]{1,253}$/.test(host)) errors.host = "The server's name or address alone, without ssh:// or a user.";
  if (user === "") errors.user = "Required.";
  else if (!/^[A-Za-z0-9._@\\+-]{1,64}$/.test(user)) errors.user = "This does not look like a user's name.";
  if (!Number.isInteger(port) || port < 1 || port > 65535) errors.port = "A port from 1 to 65535.";
  return Object.keys(errors).length > 0 ? { errors } : { ssh: { mode: "tunnel", host, port, user } };
}

/** Where a database is, as it is saved or as it is being typed. */
export interface Place {
  settings: Record<string, unknown>;
  ssh?: { mode?: DatabaseSshIn["mode"]; host?: string | null; port?: number | string; user?: string | null } | null;
}

/** Whether DCS would sign in to another host than the one its credential was typed for: another database's name, or
 * another SSH server, which says what machine that name means. It is typed again then (the API's rule, ADR-0166 §4). */
export function elsewhere(connector: Pick<Connector, "hosts">, saved: Place, now: Place): boolean {
  if (hostChanged(connector, saved.settings, now.settings)) return true;
  const through = ({ ssh }: Place) => (!ssh || ssh.mode === "direct" ? null : (ssh.host ?? ""));
  const [was, is] = [through(saved), through(now)];
  if (was === null || is === null) return was !== is;
  return hostChanged({ hosts: ["host"] }, { host: was }, { host: is });
}

/** Whether the owner still has to confirm the SSH server's host key: DCS signs in to no server they have not. */
export function unconfirmed(database: Pick<DatabaseSource, "ssh"> | null | undefined): boolean {
  return Boolean(database?.ssh) && !database?.ssh?.host_key;
}

/** The command that prints the same fingerprint on the server itself, by the kind of key it showed. */
export function hostKeyCommand(algorithm: string): string {
  const kind = algorithm.startsWith("ecdsa") ? "ecdsa" : algorithm.includes("ed25519") ? "ed25519" : "rsa";
  return `ssh-keygen -lf /etc/ssh/ssh_host_${kind}_key.pub`;
}

// ---------------------------------------------------------------- the server's certificate (ADR-0166)

export interface TrustForm {
  mode: "public" | "ca";
  certificate: string;
  checkName: boolean;
}

const CERTIFICATE_MAX = 65_536; // the API's

/** What a database's server is to be trusted by, or what is wrong. A private key pasted with the certificate is
 * stopped here: it never leaves the browser. */
export function readTrust(form: TrustForm): { tls: DatabaseTlsIn } | { error: string } {
  if (form.mode === "public") return { tls: { mode: "public", check_name: true } };
  const certificate = form.certificate.trim();
  if (certificate === "") return { error: "Paste the certificate, or choose its file." };
  if (certificate.includes("PRIVATE KEY")) {
    return { error: "This holds a private key. Nothing was sent: paste the certificate alone, and keep the key to yourself." };
  }
  if (!certificate.includes("-----BEGIN CERTIFICATE-----")) {
    return { error: "This is not a certificate in PEM form, which starts with -----BEGIN CERTIFICATE-----." };
  }
  if (certificate.length > CERTIFICATE_MAX) return { error: "This is larger than 64 KiB: use your region's certificates, not every region's." };
  return { tls: { mode: "ca", certificate, check_name: form.checkName } };
}

/** What a source's server is trusted by now, in words. */
export function trustText(tls: Pick<DatabaseTls, "mode" | "check_name">, tunnelled = false): string {
  if (tls.mode === "pinned") return "One certificate, the server's own";
  if (tls.mode === "ca") return tls.check_name ? "Your own authority's certificate" : "Your own authority's certificate, whatever name the server's has";
  return tunnelled ? "The SSH connection, and TLS where the database offers it" : "A public authority";
}

/** A certificate's fingerprint as `openssl x509 -fingerprint -sha256` prints it. */
export function fingerprintText(sha256: string): string {
  return (sha256.toUpperCase().match(/.{1,2}/g) ?? []).join(":");
}

// ---------------------------------------------------------------- why it stopped

/** What is wrong with the tables themselves, or the choice of them: the same whoever reads the database. */
export const TABLE_REASONS: Record<string, ReasonText> = {
  table_too_large: {
    title: "Too large to read whole",
    help: "The table has no key and holds more rows than one sync reads. Name the columns that identify a row, on the Tables tab.",
  },
  key_not_unique: {
    title: "The chosen key does not identify a row",
    help: "Some rows share the columns named as its key, or leave them empty. Choose others on the Tables tab.",
  },
  no_tables: { title: "No tables chosen", help: "Choose the tables DCS should read, on the Tables tab." },
};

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
  not_found: { title: "Not found", help: "The server has no database, or no table, by this name, or does not let this user into it. Check the settings, and that the user was made in that database." },
  rate_limited: { title: "The database is busy", help: "It has no free connections for now. Try again later." },
  unreachable: {
    title: "DCS could not reach the database",
    help: "Check the host and port, and that its firewall accepts connections from DCS. One that is not open to the internet is reached through an SSH server of yours: choose that way under Where it is.",
  },
  vendor_error: { title: "The database had a problem", help: "It answered with an error of its own. Try again later." },
  invalid_settings: { title: "Settings do not fit", help: "The database does not accept these settings. Check the host, the port and the names." },
  blocked_address: {
    title: "Address not allowed",
    help: "DCS connects only to public internet addresses, and this host has a private one. One inside your network is reached through an SSH server of yours: choose that way under Where it is.",
  },
  tls_failed: {
    title: "The connection could not be secured",
    help: "The server offers no TLS, or DCS does not trust its certificate: it is for another host name, or signed by an authority of your own or your provider's. Check the host name, or say what to trust it by.",
  },
  redirected: {
    title: "The server sent DCS to another address",
    help: "DCS connects only to the address you gave, and this server passes its visitors on to others, as a cluster's shared address does. Give the host and port of one server of the cluster instead.",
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
  ...TABLE_REASONS,
  connector_unknown: { title: "Connector not available", help: "This release does not ship the source's connector." },
  source_needs_reauth: { title: "The database stopped accepting the sign-in", help: "Save the user's new password in Settings." },
  source_paused: { title: "Source paused", help: "The source was paused before the sync began." },
  source_deleted: { title: "Source removed", help: "The source was removed before the sync began." },
};

/** The same of a warehouse, where they mean something else: no host, no port, no password, and a vendor's address. */
export const WAREHOUSE_REASONS: Record<string, ReasonText> = {
  unauthorized: {
    title: "The warehouse refused the sign-in",
    help: "It did not accept DCS's key or sign-in. Check that the lines were run with the key shown, for the account and user named in the settings.",
  },
  forbidden: {
    title: "Not allowed",
    help: "The warehouse signed DCS in, but lets it read nothing here. Run the lines that give it access again. If you named a warehouse of your own, let DCS use that one too.",
  },
  not_found: { title: "Not found", help: "The account, project or database was not found, or DCS may not see it. Check the settings." },
  rate_limited: { title: "The warehouse asked DCS to slow down", help: "It refused more requests for now, or a limit of your account's is reached. Try again later." },
  unreachable: { title: "The warehouse did not answer", help: "Check the account in the settings, and try again in a few minutes." },
  vendor_error: { title: "The warehouse had a problem", help: "It answered with an error of its own. Try again later." },
  invalid_settings: { title: "Settings do not fit", help: "The warehouse does not accept these settings. Check the names, and paste the key again whole." },
  tls_failed: { title: "The connection could not be secured", help: "The warehouse's address did not show its vendor's certificate. Check the account in the settings." },
  timed_out: { title: "The warehouse took too long", help: "A query ran past the time DCS allows. Reading a table's changes by the column it is partitioned or clustered by usually helps." },
  source_needs_reauth: { title: "The warehouse stopped accepting DCS's sign-in", help: "Sign in again, or give it DCS's key again, in Settings." },
};

/** `connector`: the source's, where it is known; a warehouse's reasons have words of their own. */
export function databaseReason(code: string | null | undefined, connector?: string | null): ReasonText | undefined {
  if (!code) return undefined;
  if (isWarehouse(connector) && Object.prototype.hasOwnProperty.call(WAREHOUSE_REASONS, code)) return WAREHOUSE_REASONS[code];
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
