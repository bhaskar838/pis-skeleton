"use client";

/**
 * S-03 for key-auth connectors (P4-T9a, ADR-0118): the form the connector's spec draws (a name, the key auth's fields,
 * its settings, the streams to read), then "Connect and test": the source is created with the credential, DCS tries to
 * sign in, and the person syncs it now. A refused sign-in keeps the source and asks for the credential again. The
 * credential is cleared from the form once control-api has it; the API decides everything and its words are shown.
 * A connector that signs in with OAuth (P4-T5b2, ADR-0122) offers "Sign in with <provider>": the source is created
 * without a credential and the browser goes to the provider's own page, which sends it back to `/oauth/callback`.
 */
import type { ApiSourceIn, Connector, Source } from "@dcs/api-client";
import { Button, Card, CardContent, CardDescription, CardHeader, CardTitle, Field, Input, Notice, Select } from "@dcs/ui";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { type FormEvent, useState, useTransition } from "react";

import type { CheckResult, SignInResult, SourceResult, SyncResult } from "@/app/(app)/sources/actions";
import {
  authOption,
  checkReason,
  connectBody,
  connectorLabel,
  credentialErrors,
  credentialValues,
  defaultStreams,
  providerLabel,
  readSettings,
  settingsForm,
  signInAuths,
  SOURCE_NAME_MAX,
} from "@/lib/connectors";
import type { Values } from "@/lib/mytools";

import { CredentialFields, SettingsFields, StreamPicker } from "./connection-fields";

export interface ConnectApiSourceProps {
  connector: Connector;
  connect: (body: ApiSourceIn) => Promise<SourceResult>;
  check: (sourceId: string) => Promise<CheckResult>;
  sync: (sourceId: string) => Promise<SyncResult>;
  saveCredential: (sourceId: string, patch: { credentials: Record<string, string> }) => Promise<SourceResult>;
  startSignIn: (sourceId: string, provider: string) => Promise<SignInResult>;
  /** Sends the browser to the provider's page; tests watch it instead. */
  navigate?: (url: string) => void;
}

function leave(url: string) {
  window.location.assign(url);
}

type Checked = { state: "idle" } | { state: "ok" } | { state: "refused"; reason: string | null } | { state: "error"; error: string };

export function ConnectApiSource({
  connector,
  connect,
  check,
  sync,
  saveCredential,
  startSignIn,
  navigate = leave,
}: ConnectApiSourceProps) {
  const router = useRouter();
  const auths = signInAuths(connector);
  const [authType, setAuthType] = useState(auths[0]?.type ?? "");
  const auth = auths.find((a) => a.type === authType) ?? auths[0];
  const [form] = useState(() => settingsForm(connector.config_schema));
  const [name, setName] = useState(connectorLabel(connector.connector));
  const [credentials, setCredentials] = useState<Record<string, string>>({});
  const [values, setValues] = useState<Values>(form.values);
  const [json, setJson] = useState(form.json);
  const [streams, setStreams] = useState(() => defaultStreams(connector.streams));
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [failure, setFailure] = useState<string>();
  const [source, setSource] = useState<Source>();
  const [checked, setChecked] = useState<Checked>({ state: "idle" });
  const [signinError, setSigninError] = useState<string>();
  const [pending, startTransition] = useTransition();
  const [syncing, startSync] = useTransition();

  if (!auth) {
    return <Notice>{connectorLabel(connector.connector)} has no way to sign in that DCS offers yet.</Notice>;
  }
  const oauth = auth.type === "oauth2";
  const provider = providerLabel(auth.provider);
  const waiting = oauth && auth.awaiting_approval === true; // the vendor has not approved DCS's app yet (ADR-0137)
  const fields = oauth ? [] : (auth.fields ?? []);
  const chosenAuth = auth;

  /** To the provider's page; it sends the browser back to /oauth/callback, which returns to the source. */
  async function signIn(sourceId: string) {
    setSigninError(undefined);
    const started = await startSignIn(sourceId, chosenAuth.provider ?? "");
    if (started.ok) navigate(started.url);
    else setSigninError(started.error);
  }

  function test(sourceId: string) {
    startTransition(async () => {
      const result = await check(sourceId);
      if (!result.ok) setChecked({ state: "error", error: result.error });
      else setChecked(result.check.ok ? { state: "ok" } : { state: "refused", reason: result.check.reason });
    });
  }

  function submit(e: FormEvent) {
    e.preventDefault();
    setFailure(undefined);
    const read = readSettings(form, values, json);
    const built = connectBody({
      connector: connector.connector,
      name,
      auth: chosenAuth,
      values: credentials,
      settings: "settings" in read ? read.settings : {},
      streams,
    });
    const settingErrors = "errors" in read ? read.errors : {};
    const found = {
      ...Object.fromEntries(Object.entries(settingErrors).map(([k, v]) => [`settings.${k}`, v])),
      ...("errors" in built ? built.errors : {}),
    };
    setErrors(found);
    if ("errors" in built || "errors" in read) return;
    startTransition(async () => {
      const result = await connect(built.body);
      if (!result.ok) {
        setFailure(result.error);
        return;
      }
      setCredentials({}); // control-api holds it now; the form keeps nothing
      setSource(result.source);
      if (oauth) {
        await signIn(result.source.id);
        return;
      }
      const tested = await check(result.source.id);
      if (!tested.ok) setChecked({ state: "error", error: tested.error });
      else setChecked(tested.check.ok ? { state: "ok" } : { state: "refused", reason: tested.check.reason });
    });
  }

  function replace(e: FormEvent) {
    e.preventDefault();
    if (!source) return;
    const found = credentialErrors(fields, credentialValues(fields, credentials));
    setErrors(Object.fromEntries(Object.entries(found).map(([k, v]) => [`credentials.${k}`, v])));
    if (Object.keys(found).length > 0) return;
    setFailure(undefined);
    startTransition(async () => {
      const saved = await saveCredential(source.id, { credentials: credentialValues(fields, credentials) });
      if (!saved.ok) {
        setFailure(saved.error);
        return;
      }
      setCredentials({});
      const tested = await check(source.id);
      if (!tested.ok) setChecked({ state: "error", error: tested.error });
      else setChecked(tested.check.ok ? { state: "ok" } : { state: "refused", reason: tested.check.reason });
    });
  }

  function syncNow() {
    if (!source) return;
    setFailure(undefined);
    startSync(async () => {
      const result = await sync(source.id);
      if (result.ok) router.push(`/sources/${source.id}/runs/${result.runId}`);
      else if (result.runId) router.push(`/sources/${source.id}/runs/${result.runId}`);
      else setFailure(result.error);
    });
  }

  const credentialErrorsShown = Object.fromEntries(
    Object.entries(errors)
      .filter(([k]) => k.startsWith("credentials."))
      .map(([k, v]) => [k.slice("credentials.".length), v]),
  );

  if (source && oauth) {
    return (
      <div className="flex max-w-2xl flex-col gap-4">
        <Card>
          <CardHeader>
            <CardTitle>Sign in with {provider}</CardTitle>
            <CardDescription>
              {source.name} is added. DCS reads nothing until you sign in at {provider} and allow it.
            </CardDescription>
          </CardHeader>
          <CardContent className="flex flex-col gap-3 text-sm">
            {signinError ? <Notice tone="danger">{signinError}</Notice> : <p className="text-muted-foreground">Opening {provider}…</p>}
            <div className="flex flex-wrap items-center gap-3">
              <Button disabled={pending} onClick={() => startTransition(() => signIn(source.id))}>
                Sign in with {provider}
              </Button>
              <Link href={`/sources/${source.id}`} className="text-sm text-primary hover:underline">
                Open the source
              </Link>
            </div>
          </CardContent>
        </Card>
      </div>
    );
  }

  if (source) {
    const reason = checked.state === "refused" ? checkReason(checked.reason) : undefined;
    return (
      <div className="flex max-w-2xl flex-col gap-4">
        <Notice tone="success">
          {source.name} is connected. DCS holds its credential, encrypted: no page shows it again.
        </Notice>
        <Card>
          <CardHeader>
            <CardTitle>Sign-in test</CardTitle>
            <CardDescription>DCS signs in to {connectorLabel(connector.connector)} with the credential and reads nothing.</CardDescription>
          </CardHeader>
          <CardContent className="flex flex-col gap-3 text-sm">
            {pending && checked.state === "idle" ? <p className="text-muted-foreground">Signing in…</p> : null}
            {checked.state === "ok" ? <Notice tone="success">Signed in: DCS can read your data.</Notice> : null}
            {checked.state === "error" ? (
              <>
                <Notice tone="danger">{checked.error}</Notice>
                <Button variant="outline" className="w-fit" disabled={pending} onClick={() => test(source.id)}>
                  Test again
                </Button>
              </>
            ) : null}
            {checked.state === "refused" && reason ? (
              <>
                <Notice tone="danger">
                  <p className="font-medium">{reason.title}</p>
                  <p className="mt-1">{reason.help}</p>
                </Notice>
                <form onSubmit={replace} className="flex flex-col gap-3" aria-label="Replace the credential" noValidate>
                  <CredentialFields
                    idPrefix="replace"
                    fields={fields}
                    values={credentials}
                    errors={credentialErrorsShown}
                    disabled={pending}
                    onChange={(k, v) => setCredentials((old) => ({ ...old, [k]: v }))}
                  />
                  <div className="flex gap-2">
                    <Button type="submit" disabled={pending}>
                      {pending ? "Saving…" : "Save and test again"}
                    </Button>
                    <Button type="button" variant="ghost" disabled={pending} onClick={() => test(source.id)}>
                      Test again
                    </Button>
                  </div>
                </form>
              </>
            ) : null}
          </CardContent>
        </Card>
        {failure ? <Notice tone="danger">{failure}</Notice> : null}
        <div className="flex flex-wrap items-center gap-3">
          <Button disabled={pending || syncing || checked.state !== "ok"} onClick={syncNow}>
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
    <form onSubmit={submit} className="flex max-w-2xl flex-col gap-4" aria-label={`Connect ${connectorLabel(connector.connector)}`} noValidate>
      <Card>
        <CardHeader>
          <CardTitle>Name</CardTitle>
        </CardHeader>
        <CardContent>
          <Field label="Source name" htmlFor="source-name" hint="How this source is shown across DCS. Names are unique in your organisation.">
            <Input
              id="source-name"
              value={name}
              maxLength={SOURCE_NAME_MAX}
              required
              aria-invalid={errors.name ? true : undefined}
              onChange={(e) => setName(e.target.value)}
            />
          </Field>
          {errors.name ? <p className="mt-1 text-xs text-destructive">{errors.name}</p> : null}
        </CardContent>
      </Card>
      <Card>
        <CardHeader>
          <CardTitle>Sign in</CardTitle>
          {auth.help ? <CardDescription>{auth.help}</CardDescription> : null}
        </CardHeader>
        <CardContent className="flex flex-col gap-3">
          {auths.length > 1 ? (
            <Field label="Sign in with" htmlFor="auth-type">
              <Select
                id="auth-type"
                value={auth.type}
                onChange={(e) => {
                  setAuthType(e.target.value);
                  setCredentials({});
                }}
              >
                {auths.map((a) => (
                  <option key={a.type} value={a.type}>
                    {authOption(a)}
                  </option>
                ))}
              </Select>
            </Field>
          ) : null}
          {waiting ? (
            <Notice>
              {provider} approves each app before it can read sellers&apos; data, and has not approved DCS&apos;s yet. Until it
              has, <Link href="/sources/upload">upload {provider}&apos;s reports as files</Link>.
            </Notice>
          ) : oauth ? (
            <p className="text-sm text-muted-foreground">
              You sign in at {provider}&apos;s own page and allow DCS to read your data. DCS never sees your password: it keeps
              only {provider}&apos;s sign-in, encrypted with your organisation&apos;s key.
            </p>
          ) : (
            <>
              <CredentialFields
                idPrefix="credential"
                fields={fields}
                values={credentials}
                errors={credentialErrorsShown}
                disabled={pending}
                onChange={(k, v) => setCredentials((old) => ({ ...old, [k]: v }))}
              />
              <p className="text-xs text-muted-foreground">
                Sent to DCS over an encrypted connection and stored encrypted with your organisation&apos;s key. No page shows
                it again.
              </p>
            </>
          )}
        </CardContent>
      </Card>
      {form.fields.length > 0 || !form.simple ? (
        <Card>
          <CardHeader>
            <CardTitle>Settings</CardTitle>
          </CardHeader>
          <CardContent>
            <SettingsFields
              idPrefix="setting"
              fields={form.fields}
              simple={form.simple}
              values={values}
              json={json}
              errors={Object.fromEntries(
                Object.entries(errors)
                  .filter(([k]) => k.startsWith("settings."))
                  .map(([k, v]) => [k.slice("settings.".length), v]),
              )}
              disabled={pending}
              onChange={(k, v) => setValues((old) => ({ ...old, [k]: v }))}
              onJson={setJson}
            />
          </CardContent>
        </Card>
      ) : null}
      <Card>
        <CardHeader>
          <CardTitle>Data to read</CardTitle>
          <CardDescription>You can change this later in the source&apos;s settings.</CardDescription>
        </CardHeader>
        <CardContent>
          <StreamPicker streams={connector.streams} chosen={streams} error={errors.streams} disabled={pending} onChange={setStreams} />
        </CardContent>
      </Card>
      {failure ? <Notice tone="danger">{failure}</Notice> : null}
      <div>
        <Button type="submit" disabled={pending || waiting}>
          {pending ? "Connecting…" : oauth ? `Connect and sign in with ${provider}` : "Connect and test"}
        </Button>
      </div>
    </form>
  );
}
