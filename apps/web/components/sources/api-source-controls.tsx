"use client";

/**
 * S-08 for an API source (P4-T9a, ADR-0118): sync now and the sign-in test (Overview), the streams it reads (Streams),
 * and its settings and credential (Settings). The API decides each one and its words are shown; a credential is sent
 * once, cleared from the form, and never shown again. An OAuth source (P4-T5b2, ADR-0122) signs in again at its
 * provider's page instead (`SignInControl`). Its schedule (P4-T6a, ADR-0125): the default, its own interval, or off.
 * Its webhooks (P4-T6c, ADR-0127): the address its app sends them to and a signing secret, shown once.
 * A database source (P5-T8a, ADR-0156) uses the same controls, but for its tables (`database-tables.tsx`) and where it is
 * (`database-connection.tsx`).
 */
import type {
  ApiWebhook,
  Connector,
  ConnectorAuthField,
  ConnectorWebhooks,
  DiscoveredStream,
  Source,
  SourceSchedule,
  SourceScheduleIn,
  WebhookSecret,
} from "@dcs/api-client";
import { Button, Card, CardContent, CardDescription, CardHeader, CardTitle, Notice, relativeTime } from "@dcs/ui";
import { useRouter } from "next/navigation";
import { type FormEvent, useState, useTransition } from "react";

import type { CheckResult, SignInResult, SourceResult, SyncResult, WebhookSecretResult } from "@/app/(app)/sources/actions";
import { credentialErrors, credentialValues, hostChanged, oauthAuth, providerLabel, readSettings, settingsForm } from "@/lib/connectors";
import { intervalChoices, intervalText, listText, runReason, scheduleText } from "@/lib/sources";
import type { Values } from "@/lib/mytools";

import { CredentialFields, SettingsFields, StreamPicker } from "./connection-fields";

type Patch = { streams?: string[]; settings?: Record<string, unknown>; credentials?: Record<string, string> };

function leave(url: string) {
  window.location.assign(url);
}

/** "Sign in with <provider>": control-api starts the sign-in and the browser goes to the provider's page. */
export function SignInControl({
  sourceId,
  provider,
  start,
  label,
  navigate = leave,
}: {
  sourceId: string;
  provider: string;
  start: (sourceId: string, provider: string) => Promise<SignInResult>;
  label?: string;
  /** Sends the browser to the provider's page; tests watch it instead. */
  navigate?: (url: string) => void;
}) {
  const [error, setError] = useState<string>();
  const [pending, startTransition] = useTransition();

  function signIn() {
    setError(undefined);
    startTransition(async () => {
      const result = await start(sourceId, provider);
      if (result.ok) navigate(result.url);
      else setError(result.error);
    });
  }

  return (
    <div className="flex flex-col gap-2">
      <Button size="sm" className="w-fit" disabled={pending} onClick={signIn}>
        {label ?? `Sign in with ${providerLabel(provider)}`}
      </Button>
      {error ? <Notice tone="danger">{error}</Notice> : null}
    </div>
  );
}

export function SyncControls({
  sourceId,
  channel = "api",
  connector,
  ready,
  sync,
  check,
}: {
  sourceId: string;
  channel?: string;
  /** A database's connector: a warehouse's reasons have words of their own. */
  connector?: string;
  /** Active, with a credential (and a database's tables): anything else and the API refuses a sync. */
  ready: boolean;
  sync: (sourceId: string) => Promise<SyncResult>;
  /** None for a paired computer: DCS holds no sign-in for it to test. */
  check?: (sourceId: string) => Promise<CheckResult>;
}) {
  const router = useRouter();
  const [message, setMessage] = useState<{ tone: "success" | "danger"; title: string; help?: string }>();
  const [pending, startTransition] = useTransition();

  function syncNow() {
    setMessage(undefined);
    startTransition(async () => {
      const result = await sync(sourceId);
      if (result.ok || result.runId) router.push(`/sources/${sourceId}/runs/${result.ok ? result.runId : result.runId}`);
      else setMessage({ tone: "danger", title: result.error });
    });
  }

  function test(check: (sourceId: string) => Promise<CheckResult>) {
    setMessage(undefined);
    startTransition(async () => {
      const result = await check(sourceId);
      if (!result.ok) setMessage({ tone: "danger", title: result.error });
      else if (result.check.ok) setMessage({ tone: "success", title: "Signed in: DCS can read your data." });
      else {
        const reason = runReason(result.check.reason, channel, connector);
        setMessage({ tone: "danger", title: reason?.title ?? "Sign-in refused", help: reason?.help });
      }
    });
  }

  return (
    <div className="flex flex-col gap-3">
      <div className="flex flex-wrap gap-2">
        <Button size="sm" disabled={pending || !ready} onClick={syncNow}>
          Sync now
        </Button>
        {check ? (
          <Button size="sm" variant="outline" disabled={pending} onClick={() => test(check)}>
            Test sign-in
          </Button>
        ) : null}
      </div>
      {message ? (
        <Notice tone={message.tone}>
          <p className="font-medium">{message.title}</p>
          {message.help ? <p className="mt-1">{message.help}</p> : null}
        </Notice>
      ) : null}
    </div>
  );
}

export function StreamSettings({
  sourceId,
  streams,
  canWrite,
  save,
}: {
  sourceId: string;
  streams: DiscoveredStream[];
  canWrite: boolean;
  save: (sourceId: string, patch: Patch) => Promise<SourceResult>;
}) {
  const initial = streams.filter((s) => s.chosen).map((s) => s.name);
  const [saved, setSaved] = useState(initial);
  const [chosen, setChosen] = useState(initial);
  const [error, setError] = useState<string>();
  const [done, setDone] = useState(false);
  const [pending, startTransition] = useTransition();
  const changed = [...chosen].sort().join() !== [...saved].sort().join();

  function submit(e: FormEvent) {
    e.preventDefault();
    setDone(false);
    if (chosen.length === 0) {
      setError("Choose at least one kind of data to read.");
      return;
    }
    setError(undefined);
    startTransition(async () => {
      const result = await save(sourceId, { streams: [...chosen].sort() });
      if (!result.ok) setError(result.error);
      else {
        setSaved(result.source.api?.streams ?? chosen);
        setDone(true);
      }
    });
  }

  return (
    <form onSubmit={submit} className="flex flex-col gap-3" aria-label="Streams" noValidate>
      {!canWrite ? <Notice>You can see what this source reads. Owners, admins and data managers can change it.</Notice> : null}
      <StreamPicker streams={streams} chosen={chosen} disabled={!canWrite || pending} onChange={setChosen} />
      {error ? <Notice tone="danger">{error}</Notice> : null}
      {done ? <Notice tone="success">Saved. The next sync reads these.</Notice> : null}
      {canWrite ? (
        <div>
          <Button type="submit" disabled={pending || !changed}>
            {pending ? "Saving…" : "Save"}
          </Button>
        </div>
      ) : null}
    </form>
  );
}

/** A credential typed in place of the one DCS holds: sent once, and cleared from the form. */
export function ReplaceCredential({
  sourceId,
  fields,
  help,
  save,
}: {
  sourceId: string;
  fields: ConnectorAuthField[];
  help?: string | null;
  save: (sourceId: string, patch: { credentials: Record<string, string> }) => Promise<SourceResult>;
}) {
  const [credentials, setCredentials] = useState<Record<string, string>>({});
  const [errors, setErrors] = useState<Record<string, string>>({});
  const [message, setMessage] = useState<{ tone: "success" | "danger"; text: string }>();
  const [pending, startTransition] = useTransition();

  function submit(e: FormEvent) {
    e.preventDefault();
    const typed = credentialValues(fields, credentials);
    const found = credentialErrors(fields, typed);
    setErrors(found);
    if (Object.keys(found).length > 0) return;
    setMessage(undefined);
    startTransition(async () => {
      const result = await save(sourceId, { credentials: typed });
      if (!result.ok) setMessage({ tone: "danger", text: result.error });
      else {
        setCredentials({});
        setMessage({ tone: "success", text: "Credential replaced. Test the sign-in on the Overview tab." });
      }
    });
  }

  return (
    <Card>
      <CardHeader>
        <CardTitle>Replace the credential</CardTitle>
        <CardDescription>
          {help ?? "Make a new credential in the app, then save it here."} It replaces the one DCS holds; if saving fails, the old
          one stays.
        </CardDescription>
      </CardHeader>
      <CardContent>
        <form onSubmit={submit} className="flex flex-col gap-3" aria-label="Replace the credential" noValidate>
          <CredentialFields
            idPrefix="credential"
            fields={fields}
            values={credentials}
            errors={errors}
            disabled={pending}
            onChange={(k, v) => setCredentials((old) => ({ ...old, [k]: v }))}
          />
          <div>
            <Button type="submit" disabled={pending}>
              Save credential
            </Button>
          </div>
          {message ? <Notice tone={message.tone}>{message.text}</Notice> : null}
        </form>
      </CardContent>
    </Card>
  );
}

/** An OAuth source's new sign-in, at its provider's page. */
export function SignInAgain({
  sourceId,
  provider,
  start,
}: {
  sourceId: string;
  provider: string;
  start: (sourceId: string, provider: string) => Promise<SignInResult>;
}) {
  const name = providerLabel(provider);
  return (
    <Card>
      <CardHeader>
        <CardTitle>Sign in again</CardTitle>
        <CardDescription>
          Sign in at {name} again, with this account or another. DCS replaces the sign-in it holds once {name} sends you back;
          if the sign-in does not finish, the old one stays.
        </CardDescription>
      </CardHeader>
      <CardContent>
        <SignInControl sourceId={sourceId} provider={provider} start={start} />
      </CardContent>
    </Card>
  );
}

/** An API source's settings and credential. A database's are `DatabaseConnection`'s. */
export function ConnectionSettings({
  source,
  connector,
  canWrite,
  save,
  startSignIn,
}: {
  source: Source;
  connector: Connector;
  canWrite: boolean;
  save: (sourceId: string, patch: Patch) => Promise<SourceResult>;
  startSignIn?: (sourceId: string, provider: string) => Promise<SignInResult>;
}) {
  const api = source.api;
  const oauth = api?.auth_type === "oauth2" ? oauthAuth(connector) : undefined;
  const [form] = useState(() => settingsForm(connector.config_schema, api?.settings ?? {}));
  const [values, setValues] = useState<Values>(form.values);
  const [json, setJson] = useState(form.json);
  const [settingErrors, setSettingErrors] = useState<Record<string, string>>({});
  const auth = connector.auth.find((a) => a.type === api?.auth_type);
  const fields = auth?.type === "oauth2" ? [] : (auth?.fields ?? []);
  const [credentials, setCredentials] = useState<Record<string, string>>({});
  const [credentialErrorsShown, setCredentialErrors] = useState<Record<string, string>>({});
  const [saved, setSaved] = useState<Record<string, unknown>>(api?.settings ?? {});
  const typing = readSettings(form, values, json);
  const moved = fields.length > 0 && "settings" in typing && hostChanged(connector, saved, typing.settings);
  const [message, setMessage] = useState<{ tone: "success" | "danger"; text: string }>();
  const [pending, startTransition] = useTransition();

  function saveSettings(e: FormEvent) {
    e.preventDefault();
    const read = readSettings(form, values, json);
    setSettingErrors("errors" in read ? read.errors : {});
    if ("errors" in read) return;
    const typed = credentialValues(fields, credentials);
    const wrong = moved ? credentialErrors(fields, typed) : {};
    setCredentialErrors(wrong);
    if (Object.keys(wrong).length > 0) return;
    setMessage(undefined);
    startTransition(async () => {
      const result = await save(source.id, { settings: read.settings, ...(moved ? { credentials: typed } : {}) });
      if (!result.ok) {
        setMessage({ tone: "danger", text: result.error });
        return;
      }
      setSaved(read.settings);
      if (moved) setCredentials({});
      setMessage({ tone: "success", text: "Settings saved. The next sync uses them." });
    });
  }

  return (
    <div className="flex flex-col gap-4">
      {message ? <Notice tone={message.tone}>{message.text}</Notice> : null}
      {form.fields.length > 0 || !form.simple ? (
        <Card>
          <CardHeader>
            <CardTitle>Connection settings</CardTitle>
          </CardHeader>
          <CardContent>
            <form onSubmit={saveSettings} className="flex flex-col gap-3" aria-label="Connection settings" noValidate>
              <SettingsFields
                idPrefix="setting"
                fields={form.fields}
                simple={form.simple}
                values={values}
                json={json}
                errors={settingErrors}
                disabled={!canWrite || pending}
                onChange={(k, v) => setValues((old) => ({ ...old, [k]: v }))}
                onJson={setJson}
              />
              {canWrite && moved ? (
                <>
                  <p className="text-sm">
                    This is another host. DCS sends the credential it holds to no other host, so type it again here.
                  </p>
                  <CredentialFields
                    idPrefix="moved"
                    fields={fields}
                    values={credentials}
                    errors={credentialErrorsShown}
                    disabled={pending}
                    onChange={(k, v) => setCredentials((old) => ({ ...old, [k]: v }))}
                  />
                </>
              ) : null}
              {canWrite ? (
                <div>
                  <Button type="submit" disabled={pending}>
                    Save settings
                  </Button>
                </div>
              ) : null}
            </form>
          </CardContent>
        </Card>
      ) : null}
      {oauth?.provider && canWrite && startSignIn ? (
        <SignInAgain sourceId={source.id} provider={oauth.provider} start={startSignIn} />
      ) : null}
      {fields.length > 0 && canWrite && !moved ? (
        <ReplaceCredential sourceId={source.id} fields={fields} help={auth?.help} save={save} />
      ) : null}
    </div>
  );
}

type ScheduleKind = SourceScheduleIn["kind"];

/** How often an API or database source syncs (P4-T6a, ADR-0125): the panel's default, an interval of its own, or off. */
export function ScheduleSettings({
  sourceId,
  schedule,
  canWrite,
  save,
}: {
  sourceId: string;
  schedule: SourceSchedule;
  canWrite: boolean;
  save: (sourceId: string, schedule: SourceScheduleIn) => Promise<SourceResult>;
}) {
  const [current, setCurrent] = useState(schedule);
  const [kind, setKind] = useState<ScheduleKind>(schedule.kind);
  const choices = intervalChoices(schedule.min_minutes, schedule.kind === "custom" ? schedule.every_minutes : null);
  const [every, setEvery] = useState<number>(
    schedule.kind === "custom" && schedule.every_minutes ? schedule.every_minutes : (choices.find((m) => m > schedule.default_minutes) ?? choices[0] ?? 60),
  );
  const [error, setError] = useState<string>();
  const [done, setDone] = useState(false);
  const [pending, startTransition] = useTransition();
  const changed = kind !== current.kind || (kind === "custom" && every !== current.every_minutes);

  function submit(e: FormEvent) {
    e.preventDefault();
    setDone(false);
    setError(undefined);
    const wanted: SourceScheduleIn = kind === "custom" ? { kind, every_minutes: every } : { kind };
    startTransition(async () => {
      const result = await save(sourceId, wanted);
      if (!result.ok) setError(result.error);
      else {
        if (result.source.schedule) setCurrent(result.source.schedule);
        setDone(true);
      }
    });
  }

  const disabled = !canWrite || pending;
  return (
    <form onSubmit={submit} className="flex max-w-2xl flex-col gap-3" aria-label="Schedule" noValidate>
      <p className="text-sm">
        Now: <span className="font-medium">{scheduleText(current)}</span>.
      </p>
      {!canWrite ? <Notice>You can see how often this source syncs. Owners, admins and data managers can change it.</Notice> : null}
      <fieldset className="flex flex-col gap-2 text-sm" disabled={disabled}>
        <legend className="sr-only">How often it syncs</legend>
        <label className="flex items-center gap-2">
          <input type="radio" name="kind" value="default" checked={kind === "default"} onChange={() => setKind("default")} />
          Every {intervalText(Math.max(schedule.default_minutes, schedule.min_minutes))} (the default)
        </label>
        <label className="flex items-center gap-2">
          <input type="radio" name="kind" value="custom" checked={kind === "custom"} onChange={() => setKind("custom")} />
          Its own interval
        </label>
        {kind === "custom" ? (
          <label className="ml-6 flex items-center gap-2">
            Every
            <select
              aria-label="Interval"
              className="rounded-md border border-border bg-background px-2 py-1"
              value={every}
              onChange={(e) => setEvery(Number(e.target.value))}
            >
              {choices.map((m) => (
                <option key={m} value={m}>
                  {intervalText(m)}
                </option>
              ))}
            </select>
          </label>
        ) : null}
        <label className="flex items-center gap-2">
          <input type="radio" name="kind" value="off" checked={kind === "off"} onChange={() => setKind("off")} />
          Only when someone syncs it
        </label>
      </fieldset>
      <p className="text-xs text-muted-foreground">
        No source syncs more often than every {intervalText(schedule.min_minutes)}. Each starts at its own minute within its interval.
      </p>
      {error ? <Notice tone="danger">{error}</Notice> : null}
      {done ? <Notice tone="success">Saved. The schedule follows within a minute.</Notice> : null}
      {canWrite ? (
        <div>
          <Button type="submit" disabled={pending || !changed}>
            {pending ? "Saving…" : "Save"}
          </Button>
        </div>
      ) : null}
    </form>
  );
}

/**
 * An API source's webhooks (P4-T6c, ADR-0127): its app tells DCS when records change, and DCS reads them within a
 * minute or so; the schedule still runs. DCS makes the signing secret and shows it here once, to the person who made
 * it; the page keeps it in memory only until they are done. A new secret replaces the old one at once.
 */
export function WebhookSettings({
  sourceId,
  app,
  hooks,
  webhook,
  canWrite,
  create,
}: {
  sourceId: string;
  /** The app's name, as people know it. */
  app: string;
  hooks: ConnectorWebhooks;
  webhook: ApiWebhook | null | undefined;
  canWrite: boolean;
  create: (sourceId: string) => Promise<WebhookSecretResult>;
}) {
  const [made, setMade] = useState<WebhookSecret>();
  const [confirming, setConfirming] = useState(false);
  const [copied, setCopied] = useState<"url" | "secret">();
  const [error, setError] = useState<string>();
  const [pending, startTransition] = useTransition();
  const url = made?.url ?? webhook?.url;
  const held = Boolean(webhook) || Boolean(made);

  function make() {
    setError(undefined);
    setConfirming(false);
    startTransition(async () => {
      const result = await create(sourceId);
      if (result.ok) setMade(result.webhook);
      else setError(result.error);
    });
  }

  async function copy(what: "url" | "secret", value: string) {
    try {
      await navigator.clipboard.writeText(value);
      setCopied(what);
      setTimeout(() => setCopied(undefined), 2000);
    } catch {
      setError("Could not copy. Select it and copy it yourself.");
    }
  }

  return (
    <section className="flex max-w-2xl flex-col gap-3" aria-labelledby="webhooks-heading">
      <h3 id="webhooks-heading" className="text-base font-medium">
        Webhooks
      </h3>
      <p className="text-sm text-muted-foreground">
        {app} can tell DCS as soon as {listText(hooks.streams)} change, and DCS reads them within a minute or so. The
        schedule still runs and keeps everything complete.
      </p>
      {url ? (
        <div className="flex flex-wrap items-center gap-2">
          <code className="break-all rounded-md bg-muted px-3 py-1.5 text-sm" data-testid="webhook-url">
            {url}
          </code>
          <Button size="sm" variant="outline" onClick={() => void copy("url", url)}>
            {copied === "url" ? "Copied" : "Copy address"}
          </Button>
        </div>
      ) : null}
      {made ? (
        <Notice tone="warning">
          <p className="font-medium">Copy the signing secret now: DCS will not show it again.</p>
          <p className="mt-1">
            In {app}&apos;s webhook settings, add the address above with this secret. {app} signs each webhook with it
            (the {made.header} header); DCS leaves out any it cannot match.
          </p>
          <div className="mt-2 flex flex-wrap items-center gap-2">
            <code className="break-all rounded-md bg-background px-3 py-1.5" data-testid="webhook-secret">
              {made.secret}
            </code>
            <Button size="sm" variant="outline" onClick={() => void copy("secret", made.secret)}>
              {copied === "secret" ? "Copied" : "Copy secret"}
            </Button>
            <Button size="sm" variant="ghost" onClick={() => setMade(undefined)}>
              Done
            </Button>
          </div>
        </Notice>
      ) : webhook ? (
        <p className="text-sm">Signing secret made {relativeTime(webhook.secret_at)}.</p>
      ) : (
        <p className="text-sm">Not set up yet. Make a signing secret to get this source&apos;s webhook address.</p>
      )}
      {!canWrite ? <Notice>Owners, admins and data managers can set up webhooks.</Notice> : null}
      {error ? <Notice tone="danger">{error}</Notice> : null}
      {canWrite && !made && confirming ? (
        <Notice tone="warning">
          <p>
            A new secret replaces the one {app} has now: its webhooks are left out until you paste the new one there.
          </p>
          <div className="mt-2 flex flex-wrap gap-2">
            <Button size="sm" disabled={pending} onClick={make}>
              Make a new secret
            </Button>
            <Button size="sm" variant="outline" onClick={() => setConfirming(false)}>
              Keep the current one
            </Button>
          </div>
        </Notice>
      ) : null}
      {canWrite && !made && !confirming ? (
        <Button size="sm" className="w-fit" disabled={pending} onClick={held ? () => setConfirming(true) : make}>
          {held ? "Replace the signing secret" : "Make a signing secret"}
        </Button>
      ) : null}
    </section>
  );
}
