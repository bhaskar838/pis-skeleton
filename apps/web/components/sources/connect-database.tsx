"use client";

/**
 * S-04 (P5-T8a, ADR-0156): connect a database. The owner says where it is, makes DCS's read-only user with the snippet
 * (filled in here, in the browser: the password never travels to be put into it), and DCS signs in. Refused, the
 * settings and the password are corrected in place; signed in, DCS looks into the database and the owner chooses its
 * tables, then syncs. The password is cleared from the form once control-api has it.
 */
import type { Connector, DatabaseSourceIn, Source, TableChoice } from "@dcs/api-client";
import { Button, Card, CardContent, CardDescription, CardHeader, CardTitle, Field, Input, Notice } from "@dcs/ui";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { type FormEvent, useState, useTransition } from "react";

import type { CheckResult, LookResult, SourceResult, SyncResult, TableResult } from "@/app/(app)/sources/actions";
import { connectorLabel, credentialErrors, credentialValues, hostChanged, readSettings, settingsForm, SOURCE_NAME_MAX } from "@/lib/connectors";
import { databaseBody, databaseReason, defaultNamespace, newPassword, READER, snippetText } from "@/lib/databases";
import type { Values } from "@/lib/mytools";

import { CredentialFields, SettingsFields } from "./connection-fields";
import { DatabaseTables } from "./database-tables";

type Patch = { tables?: TableChoice[]; settings?: Record<string, unknown>; credentials?: Record<string, string> };

export interface ConnectDatabaseProps {
  connector: Connector;
  connect: (body: DatabaseSourceIn) => Promise<SourceResult>;
  check: (sourceId: string) => Promise<CheckResult>;
  save: (sourceId: string, patch: Patch) => Promise<SourceResult>;
  look: (sourceId: string) => Promise<LookResult>;
  found: (sourceId: string) => Promise<LookResult>;
  columns: (sourceId: string, stream: string) => Promise<TableResult>;
  sync: (sourceId: string) => Promise<SyncResult>;
}

type Checked = { state: "idle" } | { state: "ok" } | { state: "refused"; reason: string | null } | { state: "error"; error: string };

/** The errors of one part of the form, by field. */
function under(errors: Record<string, string>, part: string): Record<string, string> {
  return Object.fromEntries(
    Object.entries(errors)
      .filter(([k]) => k.startsWith(`${part}.`))
      .map(([k, v]) => [k.slice(part.length + 1), v]),
  );
}

export function ConnectDatabase({ connector, connect, check, save, look, found, columns, sync }: ConnectDatabaseProps) {
  const router = useRouter();
  const label = connectorLabel(connector.connector);
  const fields = connector.auth[0]?.fields ?? [];
  const [form] = useState(() => settingsForm(connector.config_schema));
  const [name, setName] = useState(label);
  const [values, setValues] = useState<Values>(form.values);
  const [json, setJson] = useState(form.json);
  const [credentials, setCredentials] = useState<Record<string, string>>(fields.some((f) => f.name === "user") ? { user: READER } : {});
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [failure, setFailure] = useState<string>();
  const [source, setSource] = useState<Source>();
  const [checked, setChecked] = useState<Checked>({ state: "idle" });
  const [pending, startTransition] = useTransition();
  const [syncing, startSync] = useTransition();

  if (!connector.database || fields.length === 0) {
    return <Notice>DCS cannot connect {label} databases yet.</Notice>;
  }
  const database = connector.database;

  async function test(sourceId: string) {
    setChecked({ state: "idle" });
    const result = await check(sourceId);
    if (!result.ok) setChecked({ state: "error", error: result.error });
    else setChecked(result.check.ok ? { state: "ok" } : { state: "refused", reason: result.check.reason });
  }

  function submit(e: FormEvent) {
    e.preventDefault();
    setFailure(undefined);
    const read = readSettings(form, values, json);
    const built = databaseBody({ connector, name, values: credentials, settings: "settings" in read ? read.settings : {} });
    setErrors({
      ...("errors" in read ? Object.fromEntries(Object.entries(read.errors).map(([k, v]) => [`settings.${k}`, v])) : {}),
      ...("errors" in built ? built.errors : {}),
    });
    if ("errors" in read || "errors" in built) return;
    startTransition(async () => {
      const result = await connect(built.body);
      if (!result.ok) {
        setFailure(result.error);
        return;
      }
      setCredentials({}); // control-api holds it now; the form keeps nothing
      setSource(result.source);
      await test(result.source.id);
    });
  }

  /** After a refused sign-in: the settings, and the user and password when they are typed again. */
  function correct(e: FormEvent) {
    e.preventDefault();
    if (!source) return;
    setFailure(undefined);
    const read = readSettings(form, values, json);
    const typed = credentialValues(fields, credentials);
    const moved = "settings" in read && hostChanged(connector, source.database?.settings ?? {}, read.settings);
    const retyped = moved || Object.values(typed).some((v) => v !== "");
    const wrong = retyped ? credentialErrors(fields, typed) : {};
    setErrors({
      ...("errors" in read ? Object.fromEntries(Object.entries(read.errors).map(([k, v]) => [`settings.${k}`, v])) : {}),
      ...Object.fromEntries(Object.entries(wrong).map(([k, v]) => [`credentials.${k}`, v])),
    });
    if ("errors" in read || Object.keys(wrong).length > 0) return;
    startTransition(async () => {
      const result = await save(source.id, { settings: read.settings, ...(retyped ? { credentials: typed } : {}) });
      if (!result.ok) {
        setFailure(result.error);
        return;
      }
      setCredentials({});
      setSource(result.source);
      await test(source.id);
    });
  }

  function syncNow() {
    if (!source) return;
    setFailure(undefined);
    startSync(async () => {
      const result = await sync(source.id);
      if (result.ok || result.runId) router.push(`/sources/${source.id}/runs/${result.runId}`);
      else setFailure(result.error);
    });
  }

  const settings = (
    <SettingsFields
      idPrefix="setting"
      fields={form.fields}
      simple={form.simple}
      values={values}
      json={json}
      errors={under(errors, "settings")}
      disabled={pending}
      onChange={(k, v) => setValues((old) => ({ ...old, [k]: v }))}
      onJson={setJson}
    />
  );

  if (source) {
    const reason = checked.state === "refused" ? databaseReason(checked.reason) : undefined;
    const chosen = source.database?.tables ?? [];
    const typing = readSettings(form, values, json);
    const moved = "settings" in typing && hostChanged(connector, source.database?.settings ?? {}, typing.settings);
    return (
      <div className="flex max-w-3xl flex-col gap-4">
        <Notice tone="success">{source.name} is added. DCS holds its password, encrypted: no page shows it again.</Notice>
        <Card>
          <CardHeader>
            <CardTitle>Sign-in test</CardTitle>
            <CardDescription>DCS signs in to the database as its read-only user and reads nothing.</CardDescription>
          </CardHeader>
          <CardContent className="flex flex-col gap-3 text-sm">
            {checked.state === "idle" ? <p className="text-muted-foreground">Signing in…</p> : null}
            {checked.state === "ok" ? <Notice tone="success">Signed in: DCS can read your database.</Notice> : null}
            {checked.state === "error" ? <Notice tone="danger">{checked.error}</Notice> : null}
            {reason ? (
              <Notice tone="danger">
                <p className="font-medium">{reason.title}</p>
                <p className="mt-1">{reason.help}</p>
              </Notice>
            ) : null}
            {checked.state === "refused" ? (
              <form onSubmit={correct} className="flex flex-col gap-3" aria-label="Correct the connection" noValidate>
                {settings}
                <CredentialFields
                  idPrefix="replace"
                  fields={fields}
                  values={credentials}
                  errors={under(errors, "credentials")}
                  disabled={pending}
                  onChange={(k, v) => setCredentials((old) => ({ ...old, [k]: v }))}
                />
                <p className="text-xs text-muted-foreground">
                  {moved
                    ? "This is another host. DCS sends the user and password it holds to no other host, so type them again."
                    : "Leave both empty to keep the user and password DCS holds."}
                </p>
                <div>
                  <Button type="submit" disabled={pending}>
                    {pending ? "Saving…" : "Save and test again"}
                  </Button>
                </div>
              </form>
            ) : null}
            {checked.state === "error" ? (
              <Button variant="outline" className="w-fit" disabled={pending} onClick={() => startTransition(() => test(source.id))}>
                Test again
              </Button>
            ) : null}
          </CardContent>
        </Card>
        {checked.state === "ok" ? (
          <Card>
            <CardHeader>
              <CardTitle>Tables to read</CardTitle>
              <CardDescription>DCS reads the tables you choose, and no others. You can change them later.</CardDescription>
            </CardHeader>
            <CardContent>
              <DatabaseTables
                sourceId={source.id}
                initial={null}
                chosen={chosen}
                canWrite
                lookFirst
                look={look}
                found={found}
                columns={columns}
                save={save}
                onSaved={setSource}
              />
            </CardContent>
          </Card>
        ) : null}
        {failure ? <Notice tone="danger">{failure}</Notice> : null}
        <div className="flex flex-wrap items-center gap-3">
          <Button disabled={pending || syncing || checked.state !== "ok" || chosen.length === 0} onClick={syncNow}>
            {syncing ? "Starting…" : "Sync now"}
          </Button>
          <Link href={`/sources/${source.id}`} className="text-sm text-primary hover:underline">
            Open the source
          </Link>
        </div>
      </div>
    );
  }

  return (
    <form onSubmit={submit} className="flex max-w-3xl flex-col gap-4" aria-label={`Connect ${label}`} noValidate>
      <Card>
        <CardHeader>
          <CardTitle>Where it is</CardTitle>
          <CardDescription>
            DCS connects over TLS and checks that the server&apos;s certificate is for this host and signed by a public
            authority. The database must accept connections from the internet: SSH tunnels, certificates of your own and the
            DCS Bridge for databases inside your network are coming.
          </CardDescription>
        </CardHeader>
        <CardContent className="flex flex-col gap-3">
          <Field label="Source name" htmlFor="source-name" hint="How this source is shown across DCS. Names are unique in your organisation.">
            <Input
              id="source-name"
              value={name}
              maxLength={SOURCE_NAME_MAX}
              required
              disabled={pending}
              aria-invalid={errors.name ? true : undefined}
              onChange={(e) => setName(e.target.value)}
            />
          </Field>
          {errors.name ? <p className="text-xs text-destructive">{errors.name}</p> : null}
          {settings}
          <LetDcsIn addresses={database.addresses} />
        </CardContent>
      </Card>
      <Card>
        <CardHeader>
          <CardTitle>A read-only user for DCS</CardTitle>
          <CardDescription>
            {connector.auth[0]?.help ?? "Make a user that can only read, and give DCS its name and password."}
          </CardDescription>
        </CardHeader>
        <CardContent className="flex flex-col gap-3">
          <CredentialFields
            idPrefix="credential"
            fields={fields}
            values={credentials}
            errors={under(errors, "credentials")}
            disabled={pending}
            onChange={(k, v) => setCredentials((old) => ({ ...old, [k]: v }))}
          />
          {fields.some((f) => f.name === "password") ? (
            <Button
              type="button"
              variant="outline"
              size="sm"
              className="w-fit"
              disabled={pending}
              onClick={() => setCredentials((old) => ({ ...old, password: newPassword() }))}
            >
              Make a strong password
            </Button>
          ) : null}
          <UserSnippet
            database={database}
            values={{ ...Object.fromEntries(Object.entries(values).map(([k, v]) => [k, String(v)])), ...credentials }}
          />
          <p className="text-xs text-muted-foreground">
            The password is sent to DCS over an encrypted connection and stored encrypted with your organisation&apos;s key. No
            page shows it again.
          </p>
        </CardContent>
      </Card>
      {failure ? <Notice tone="danger">{failure}</Notice> : null}
      <div>
        <Button type="submit" disabled={pending}>
          {pending ? "Connecting…" : "Connect and test"}
        </Button>
      </div>
    </form>
  );
}

/** The addresses an owner's firewall lets in (ADR-0166): DCS's fixed ones in the organisation's region, or that it has
 * none there, which is no reason to open a database to everyone. */
function LetDcsIn({ addresses }: { addresses: string[] }) {
  const [copied, setCopied] = useState(false);
  const [failed, setFailed] = useState(false);

  async function copy() {
    setFailed(false);
    try {
      await navigator.clipboard.writeText(addresses.join("\n"));
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      setFailed(true);
    }
  }

  if (addresses.length === 0) {
    return (
      <p className="text-xs text-muted-foreground">
        DCS has no fixed address in your region yet, so a firewall cannot let it in by address. Do not open your database to
        the whole internet for DCS.
      </p>
    );
  }
  return (
    <section aria-label="Let DCS in" className="flex flex-col gap-2 text-sm">
      <p>If a firewall says who may connect to your database, let these addresses in, and no others for DCS:</p>
      <ul className="flex flex-wrap gap-2">
        {addresses.map((a) => (
          <li key={a} className="rounded-md bg-muted px-2 py-1 font-mono text-xs">
            {a}
          </li>
        ))}
      </ul>
      <Button type="button" size="sm" variant="outline" className="w-fit" onClick={() => void copy()}>
        {copied ? "Copied" : "Copy the addresses"}
      </Button>
      {failed ? <p className="text-xs text-destructive">Could not copy. Select the addresses and copy them yourself.</p> : null}
    </section>
  );
}

/** The snippet that makes the user, filled in as the owner types. Its password stays hidden on the page; copying the
 * snippet copies it. */
function UserSnippet({ database, values }: { database: NonNullable<Connector["database"]>; values: Record<string, string> }) {
  const [namespace, setNamespace] = useState(() => defaultNamespace(database.engine));
  const [shown, setShown] = useState(false);
  const [copied, setCopied] = useState(false);
  const [error, setError] = useState<string>();
  const hidden = Boolean(values.password) && !shown;
  const typed = { ...values, namespace };

  async function copy() {
    setError(undefined);
    try {
      await navigator.clipboard.writeText(snippetText(database.engine, database.snippet.text, typed));
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      setError("Could not copy. Show the password, then select the text and copy it yourself.");
    }
  }

  return (
    <div className="flex flex-col gap-2">
      {database.snippet.text.includes("{{namespace}}") ? (
        <Field
          label={`${database.namespace.charAt(0).toUpperCase()}${database.namespace.slice(1)} to read`}
          htmlFor="snippet-namespace"
          hint="Used in the lines below only."
        >
          <Input id="snippet-namespace" value={namespace} maxLength={300} spellCheck={false} onChange={(e) => setNamespace(e.target.value)} />
        </Field>
      ) : null}
      <pre className="overflow-x-auto rounded-md bg-muted p-3 text-xs" data-testid="snippet" tabIndex={0} aria-label="Lines that make the user">
        {snippetText(database.engine, database.snippet.text, hidden ? { ...typed, password: "••••••••" } : typed)}
      </pre>
      <div className="flex flex-wrap items-center gap-2">
        <Button type="button" size="sm" variant="outline" onClick={() => void copy()}>
          {copied ? "Copied" : "Copy these lines"}
        </Button>
        {values.password ? (
          <Button type="button" size="sm" variant="ghost" aria-pressed={shown} onClick={() => setShown(!shown)}>
            {shown ? "Hide the password" : "Show the password"}
          </Button>
        ) : null}
      </div>
      {database.snippet.help ? <p className="text-xs text-muted-foreground">{database.snippet.help}</p> : null}
      {error ? <Notice tone="danger">{error}</Notice> : null}
    </div>
  );
}
