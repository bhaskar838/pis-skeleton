"use client";

/**
 * S-04 (P5-T8a, P5-T8c, ADR-0156, ADR-0176): connect a database. The owner says where it is and how DCS gets there,
 * makes DCS's read-only user with the snippet (filled in here, in the browser: the password never travels to be put into
 * it), and DCS signs in. Refused, the settings and the password are corrected in place; signed in, DCS looks into the
 * database and the owner chooses its tables, then syncs. The password is cleared from the form once control-api has it.
 *
 * Some ways need the owner once more before DCS can sign in: the line for their SSH server and its host key, or the
 * lines that give a warehouse the key DCS made. The source exists by then, so a page left halfway is continued from the
 * source's own settings. A sign-in at a vendor's page (BigQuery's, by Google) goes on there, and comes back to the source.
 */
import type { Connector, ConnectorAuth, DatabaseSourceIn, Source } from "@dcs/api-client";
import { Button, Card, CardContent, CardDescription, CardHeader, CardTitle, Field, Input, Notice, Select } from "@dcs/ui";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { type FormEvent, useState, useTransition } from "react";

import type {
  CertificateResult,
  CheckResult,
  HostKeyResult,
  LookResult,
  SignInResult,
  SourceResult,
  SyncResult,
  TableResult,
} from "@/app/(app)/sources/actions";
import { connectorLabel, credentialErrors, credentialValues, providerLabel, SOURCE_NAME_MAX } from "@/lib/connectors";
import {
  databaseAuthOption,
  databaseAuths,
  databaseBody,
  elsewhere,
  GENERATED,
  isWarehouse,
  newPassword,
  READER,
  readTrust,
  snippetValues,
  type TrustForm,
  unconfirmed,
} from "@/lib/databases";

import { SignInControl } from "./api-source-controls";
import { CredentialFields } from "./connection-fields";
import { changedWhere, type DatabasePatch, useWhere, WhereFields } from "./database-connection";
import { Choices, LetDcsIn, ReasonNotice, under, UserSnippet } from "./database-parts";
import { AuthorityFields, KeyPair, ServerTrust, SshServer } from "./database-server";
import { DatabaseTables } from "./database-tables";

export interface ConnectDatabaseProps {
  connector: Connector;
  connect: (body: DatabaseSourceIn) => Promise<SourceResult>;
  check: (sourceId: string) => Promise<CheckResult>;
  save: (sourceId: string, patch: DatabasePatch) => Promise<SourceResult>;
  look: (sourceId: string) => Promise<LookResult>;
  found: (sourceId: string) => Promise<LookResult>;
  columns: (sourceId: string, stream: string) => Promise<TableResult>;
  sync: (sourceId: string) => Promise<SyncResult>;
  certificate: (sourceId: string) => Promise<CertificateResult>;
  hostKey: (sourceId: string) => Promise<HostKeyResult>;
  newKey: (sourceId: string) => Promise<SourceResult>;
  startSignIn: (sourceId: string, provider: string) => Promise<SignInResult>;
  /** Sends the browser to the provider's page; tests watch it instead. */
  navigate?: (url: string) => void;
}

function leave(url: string) {
  window.location.assign(url);
}

/** `waiting`: the owner has something to do at their own server first. */
type Checked =
  | { state: "waiting" }
  | { state: "testing" }
  | { state: "ok" }
  | { state: "refused"; reason: string | null }
  | { state: "error"; error: string };

const fieldsOf = (auth: ConnectorAuth | undefined) => (auth?.type === "oauth2" ? [] : (auth?.fields ?? []));

/** What the form starts with: the user S-04 suggests, where one is typed. */
const startOf = (auth: ConnectorAuth | undefined): Record<string, string> =>
  fieldsOf(auth).some((f) => f.name === "user") ? { user: READER } : {};

export function ConnectDatabase({ connector, startSignIn, navigate = leave, ...act }: ConnectDatabaseProps) {
  const router = useRouter();
  const label = connectorLabel(connector.connector);
  const auths = databaseAuths(connector);
  const [authType, setAuthType] = useState(auths[0]?.type ?? "");
  const auth = auths.find((a) => a.type === authType);
  const fields = fieldsOf(auth);
  const where = useWhere(connector);
  const [name, setName] = useState(label);
  const [trust, setTrust] = useState<TrustForm>({ mode: "public", certificate: "", checkName: true });
  const [credentials, setCredentials] = useState<Record<string, string>>(() => startOf(auth));
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [failure, setFailure] = useState<string>();
  const [source, setSource] = useState<Source>();
  const [checked, setChecked] = useState<Checked>({ state: "testing" });
  const [pending, startTransition] = useTransition();

  if (!connector.database || !auth) {
    return <Notice>DCS cannot connect {label} databases yet.</Notice>;
  }
  const database = connector.database;
  const warehouse = isWarehouse(connector.connector);
  const provider = auth.type === "oauth2" ? (auth.provider ?? undefined) : undefined;
  const generated = auth.type === GENERATED;
  const tunnel = where.ssh.mode === "tunnel";
  const ownTrust = database.transport === "tls" && !tunnel; // behind the owner's SSH server there is nothing to check yet

  async function test(sourceId: string) {
    setChecked({ state: "testing" });
    const result = await act.check(sourceId);
    if (!result.ok) setChecked({ state: "error", error: result.error });
    else setChecked(result.check.ok ? { state: "ok" } : { state: "refused", reason: result.check.reason });
  }

  function submit(e: FormEvent) {
    e.preventDefault();
    setFailure(undefined);
    const read = where.read();
    const trusted = ownTrust ? readTrust(trust) : { tls: undefined };
    const built = databaseBody({
      connector,
      auth,
      name,
      values: credentials,
      settings: "where" in read ? read.where.settings : {},
      ssh: "where" in read ? read.where.ssh : undefined,
      tls: "tls" in trusted ? trusted.tls : undefined,
    });
    where.setErrors("errors" in read ? read.errors : {});
    setErrors({ ...("errors" in built ? built.errors : {}), ...("error" in trusted ? { certificate: trusted.error } : {}) });
    if ("errors" in read || "errors" in built || "error" in trusted) return;
    startTransition(async () => {
      const result = await act.connect(built.body);
      if (!result.ok) {
        setFailure(result.error);
        return;
      }
      setCredentials({}); // control-api holds it now; the form keeps nothing
      setSource(result.source);
      if (provider) {
        const started = await startSignIn(result.source.id, provider);
        if (started.ok) navigate(started.url);
        else setFailure(started.error);
      } else if (generated || unconfirmed(result.source.database)) setChecked({ state: "waiting" });
      else await test(result.source.id);
    });
  }

  /** After a refused sign-in: where it is, and the credential when it is typed again. */
  function correct(e: FormEvent) {
    e.preventDefault();
    const held = source?.database;
    if (!source || !held) return;
    setFailure(undefined);
    const read = where.read();
    const typed = credentialValues(fields, credentials);
    const moved = fields.length > 0 && elsewhere(connector, held, where.now());
    const retyped = moved || Object.values(typed).some((v) => v !== "");
    const wrong = retyped ? credentialErrors(fields, typed) : {};
    where.setErrors("errors" in read ? read.errors : {});
    setErrors(Object.fromEntries(Object.entries(wrong).map(([k, v]) => [`credentials.${k}`, v])));
    if ("errors" in read || Object.keys(wrong).length > 0) return;
    startTransition(async () => {
      const result = await act.save(source.id, { ...changedWhere(held, read.where), ...(retyped ? { credentials: typed } : {}) });
      if (!result.ok) {
        setFailure(result.error);
        return;
      }
      setCredentials({});
      setSource(result.source);
      if (unconfirmed(result.source.database)) setChecked({ state: "waiting" });
      else await test(source.id);
    });
  }

  if (source && provider) {
    return (
      <div className="flex max-w-3xl flex-col gap-4">
        <Notice tone="success">{source.name} is added. DCS reads nothing until you have signed in.</Notice>
        {failure ? <Notice tone="danger">{failure}</Notice> : null}
        <Card>
          <CardHeader>
            <CardTitle>Sign in with {providerLabel(provider)}</CardTitle>
            <CardDescription>
              You go to {providerLabel(provider)}&apos;s own page, and come back to this source to choose its tables.
            </CardDescription>
          </CardHeader>
          <CardContent>
            {pending ? (
              <p className="text-sm text-muted-foreground">Opening {providerLabel(provider)}…</p>
            ) : (
              <SignInControl sourceId={source.id} provider={provider} start={startSignIn} navigate={navigate} />
            )}
          </CardContent>
        </Card>
        <SourceLink id={source.id} />
      </div>
    );
  }

  if (source?.database) {
    const held = source.database;
    const moved = fields.length > 0 && elsewhere(connector, held, where.now());
    const locked = unconfirmed(held);
    return (
      <div className="flex max-w-3xl flex-col gap-4">
        <Notice tone="success">
          {source.name} is added.{" "}
          {generated ? "DCS made its key, and shows nobody the private half." : "DCS holds its credential, encrypted: no page shows it again."}
        </Notice>
        {held.ssh ? (
          <SshServer
            source={source}
            canWrite
            save={act.save}
            look={act.hostKey}
            newKey={act.newKey}
            onSaved={(changed) => {
              setSource(changed);
              setChecked({ state: "waiting" });
            }}
          />
        ) : null}
        {generated ? (
          <KeyPair
            source={source}
            connector={connector}
            label={label}
            canWrite
            newKey={act.newKey}
            onSaved={(changed) => {
              setSource(changed);
              setChecked({ state: "waiting" });
            }}
          />
        ) : null}
        <Card>
          <CardHeader>
            <CardTitle>Sign-in test</CardTitle>
            <CardDescription>
              DCS signs in to {warehouse ? label : "the database"} as its read-only user and reads nothing.
            </CardDescription>
          </CardHeader>
          <CardContent className="flex flex-col gap-4 text-sm">
            {checked.state === "waiting" ? (
              <>
                <p>
                  {held.ssh
                    ? "Test it once DCS's line is on your SSH server and you have confirmed that server's host key, above."
                    : `Test it once the lines above have run in ${label}.`}
                </p>
                <Button className="w-fit" disabled={pending || locked} onClick={() => startTransition(() => test(source.id))}>
                  Test the sign-in
                </Button>
              </>
            ) : null}
            {checked.state === "testing" ? <p className="text-muted-foreground">Signing in…</p> : null}
            {checked.state === "ok" ? (
              <Notice tone="success">Signed in: DCS can read your {warehouse ? "warehouse" : "database"}.</Notice>
            ) : null}
            {checked.state === "error" ? <Notice tone="danger">{checked.error}</Notice> : null}
            {checked.state === "refused" ? (
              <>
                <ReasonNotice code={checked.reason} connector={connector.connector} />
                <form onSubmit={correct} className="flex flex-col gap-4" aria-label="Correct the connection" noValidate>
                  <WhereFields where={where} connector={connector} disabled={pending} />
                  {fields.length > 0 ? (
                    <>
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
                          ? "This is another host. DCS sends the credential it holds to no other host, so type it again."
                          : "Leave this empty to keep the credential DCS holds."}
                      </p>
                    </>
                  ) : null}
                  <div>
                    <Button type="submit" disabled={pending}>
                      {pending ? "Saving…" : "Save and test again"}
                    </Button>
                  </div>
                </form>
              </>
            ) : null}
            {checked.state === "error" ? (
              <Button variant="outline" className="w-fit" disabled={pending} onClick={() => startTransition(() => test(source.id))}>
                Test again
              </Button>
            ) : null}
          </CardContent>
        </Card>
        {checked.state === "refused" && checked.reason === "tls_failed" && database.transport === "tls" ? (
          <ServerTrust
            source={source}
            canWrite
            save={act.save}
            look={act.certificate}
            onSaved={(changed) => {
              setSource(changed);
              startTransition(() => test(changed.id));
            }}
          />
        ) : null}
        {checked.state === "ok" ? (
          <Card>
            <CardHeader>
              <CardTitle>Tables to read</CardTitle>
              <CardDescription>DCS reads the tables you choose, and no others. You can change them later.</CardDescription>
            </CardHeader>
            <CardContent>
              <DatabaseTables
                sourceId={source.id}
                connector={connector.connector}
                initial={null}
                chosen={held.tables}
                canWrite
                lookFirst
                look={act.look}
                found={act.found}
                columns={act.columns}
                save={act.save}
                onSaved={setSource}
              />
            </CardContent>
          </Card>
        ) : null}
        {failure ? <Notice tone="danger">{failure}</Notice> : null}
        <SyncNow
          sourceId={source.id}
          ready={!pending && checked.state === "ok" && held.tables.length > 0}
          sync={act.sync}
          started={(runId) => router.push(`/sources/${source.id}/runs/${runId}`)}
        />
      </div>
    );
  }

  return (
    <form onSubmit={submit} className="flex max-w-3xl flex-col gap-4" aria-label={`Connect ${label}`} noValidate>
      <Card>
        <CardHeader>
          <CardTitle>Where it is</CardTitle>
          <CardDescription>
            {warehouse
              ? `DCS asks ${label} at its own address, over TLS. ${label} charges you for what DCS asks it: each sync asks for what changed, and keeps to a limit. How often is on the source's Schedule tab.`
              : "DCS connects over TLS and checks the server's certificate, or goes through an SSH server of yours."}
          </CardDescription>
        </CardHeader>
        <CardContent className="flex flex-col gap-4">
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
          <WhereFields where={where} connector={connector} disabled={pending} />
          <LetDcsIn addresses={database.addresses} door={warehouse ? "warehouse" : tunnel ? "ssh" : "database"} />
        </CardContent>
      </Card>
      {ownTrust ? (
        <Card>
          <CardHeader>
            <CardTitle>The server&apos;s certificate</CardTitle>
            <CardDescription>
              It proves that the server is yours. If you are not sure, leave this as it is: if DCS cannot trust the server so, it
              says so and shows you its certificate.
            </CardDescription>
          </CardHeader>
          <CardContent className="flex flex-col gap-3">
            <Choices
              legend="Trust it by"
              name="trust"
              value={trust.mode}
              disabled={pending}
              onChange={(mode) => setTrust((old) => ({ ...old, mode }))}
              options={[
                {
                  value: "public",
                  label: "A public authority",
                  help: "The certificate is signed by one that browsers trust too, and names the host. Most hosted databases have one.",
                },
                {
                  value: "ca",
                  label: "An authority of my own, or my provider's",
                  help: "Amazon RDS, Google Cloud SQL and Azure, and companies with their own, publish the authority's certificate.",
                },
              ]}
            />
            {trust.mode === "ca" ? <AuthorityFields form={trust} error={errors.certificate} disabled={pending} onChange={setTrust} /> : null}
          </CardContent>
        </Card>
      ) : null}
      <Card>
        <CardHeader>
          <CardTitle>{generated ? "A key for DCS" : provider || !fields.some((f) => f.name === "user") ? "How DCS signs in" : "A read-only user for DCS"}</CardTitle>
          <CardDescription>
            {auth.help ??
              (provider
                ? `You sign in at ${providerLabel(provider)}'s own page and allow DCS to read. DCS never sees your password: it keeps only ${providerLabel(provider)}'s sign-in, encrypted with your organisation's key.`
                : "Make a user that can only read, and give DCS its name and password.")}
          </CardDescription>
        </CardHeader>
        <CardContent className="flex flex-col gap-3">
          {auths.length > 1 ? (
            <Field label="Sign in with" htmlFor="auth-type">
              <Select
                id="auth-type"
                value={auth.type}
                disabled={pending}
                onChange={(e) => {
                  const next = auths.find((a) => a.type === e.target.value);
                  setAuthType(e.target.value);
                  setCredentials(startOf(next));
                  setErrors({});
                }}
              >
                {auths.map((a) => (
                  <option key={a.type} value={a.type}>
                    {databaseAuthOption(a)}
                  </option>
                ))}
              </Select>
            </Field>
          ) : null}
          {generated ? (
            <p className="text-sm">The next step gives you the lines to run in {label}, with DCS&apos;s public key in them.</p>
          ) : null}
          {fields.length > 0 ? (
            <>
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
              <UserSnippet database={database} values={snippetValues(where.values, credentials)} />
              <p className="text-xs text-muted-foreground">
                What you type here is sent to DCS over an encrypted connection and stored encrypted with your organisation&apos;s
                key. No page shows it again.
              </p>
            </>
          ) : null}
        </CardContent>
      </Card>
      {failure ? <Notice tone="danger">{failure}</Notice> : null}
      <div>
        <Button type="submit" disabled={pending}>
          {pending ? "Connecting…" : provider ? `Continue to ${providerLabel(provider)}` : generated || tunnel ? "Continue" : "Connect and test"}
        </Button>
      </div>
    </form>
  );
}

function SourceLink({ id }: { id: string }) {
  return (
    <Link href={`/sources/${id}`} className="text-sm text-primary hover:underline">
      Open the source
    </Link>
  );
}

function SyncNow({
  sourceId,
  ready,
  sync,
  started,
}: {
  sourceId: string;
  ready: boolean;
  sync: (sourceId: string) => Promise<SyncResult>;
  started: (runId: string) => void;
}) {
  const [failure, setFailure] = useState<string>();
  const [syncing, startSync] = useTransition();

  function now() {
    setFailure(undefined);
    startSync(async () => {
      const result = await sync(sourceId);
      if (result.runId) started(result.runId);
      else if (!result.ok) setFailure(result.error);
    });
  }

  return (
    <>
      {failure ? <Notice tone="danger">{failure}</Notice> : null}
      <div className="flex flex-wrap items-center gap-3">
        <Button disabled={!ready || syncing} onClick={now}>
          {syncing ? "Starting…" : "Sync now"}
        </Button>
        <SourceLink id={sourceId} />
      </div>
    </>
  );
}
