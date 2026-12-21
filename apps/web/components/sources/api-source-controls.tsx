"use client";

/**
 * S-08 for an API source (P4-T9a, ADR-0118): sync now and the sign-in test (Overview), the streams it reads (Streams),
 * and its settings and credential (Settings). The API decides each one and its words are shown; a credential is sent
 * once, cleared from the form, and never shown again. An OAuth source (P4-T5b2, ADR-0122) signs in again at its
 * provider's page instead (`SignInControl`). Its schedule (P4-T6a, ADR-0125): the default, its own interval, or off.
 */
import type { Connector, DiscoveredStream, Source, SourceSchedule, SourceScheduleIn } from "@dcs/api-client";
import { Button, Card, CardContent, CardDescription, CardHeader, CardTitle, Notice } from "@dcs/ui";
import { useRouter } from "next/navigation";
import { type FormEvent, useState, useTransition } from "react";

import type { CheckResult, SignInResult, SourceResult, SyncResult } from "@/app/(app)/sources/actions";
import { checkReason, credentialErrors, credentialValues, oauthAuth, providerLabel, readSettings, settingsForm } from "@/lib/connectors";
import { intervalChoices, intervalText, scheduleText } from "@/lib/sources";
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
  ready,
  sync,
  check,
}: {
  sourceId: string;
  /** Active, with a credential: anything else and the API refuses a sync. */
  ready: boolean;
  sync: (sourceId: string) => Promise<SyncResult>;
  check: (sourceId: string) => Promise<CheckResult>;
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

  function test() {
    setMessage(undefined);
    startTransition(async () => {
      const result = await check(sourceId);
      if (!result.ok) setMessage({ tone: "danger", title: result.error });
      else if (result.check.ok) setMessage({ tone: "success", title: "Signed in: DCS can read your data." });
      else {
        const reason = checkReason(result.check.reason);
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
        <Button size="sm" variant="outline" disabled={pending} onClick={test}>
          Test sign-in
        </Button>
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
  const [message, setMessage] = useState<{ tone: "success" | "danger"; text: string }>();
  const [pending, startTransition] = useTransition();

  function run(patch: Patch, done: string, after?: () => void) {
    setMessage(undefined);
    startTransition(async () => {
      const result = await save(source.id, patch);
      if (!result.ok) setMessage({ tone: "danger", text: result.error });
      else {
        after?.();
        setMessage({ tone: "success", text: done });
      }
    });
  }

  function saveSettings(e: FormEvent) {
    e.preventDefault();
    const read = readSettings(form, values, json);
    setSettingErrors("errors" in read ? read.errors : {});
    if ("settings" in read) run({ settings: read.settings }, "Settings saved. The next sync uses them.");
  }

  function saveCredential(e: FormEvent) {
    e.preventDefault();
    const typed = credentialValues(fields, credentials);
    const found = credentialErrors(fields, typed);
    setCredentialErrors(found);
    if (Object.keys(found).length === 0) {
      run({ credentials: typed }, "Credential replaced. Test the sign-in on the Overview tab.", () => setCredentials({}));
    }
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
        <Card>
          <CardHeader>
            <CardTitle>Sign in again</CardTitle>
            <CardDescription>
              Sign in at {providerLabel(oauth.provider)} again, with this account or another. DCS replaces the sign-in it holds
              once {providerLabel(oauth.provider)} sends you back; if the sign-in does not finish, the old one stays.
            </CardDescription>
          </CardHeader>
          <CardContent>
            <SignInControl sourceId={source.id} provider={oauth.provider} start={startSignIn} />
          </CardContent>
        </Card>
      ) : null}
      {fields.length > 0 && canWrite ? (
        <Card>
          <CardHeader>
            <CardTitle>Replace the credential</CardTitle>
            <CardDescription>
              {auth?.help ?? "Make a new credential in the app, then save it here."} It replaces the one DCS holds; if
              saving fails, the old one stays.
            </CardDescription>
          </CardHeader>
          <CardContent>
            <form onSubmit={saveCredential} className="flex flex-col gap-3" aria-label="Replace the credential" noValidate>
              <CredentialFields
                idPrefix="credential"
                fields={fields}
                values={credentials}
                errors={credentialErrorsShown}
                disabled={pending}
                onChange={(k, v) => setCredentials((old) => ({ ...old, [k]: v }))}
              />
              <div>
                <Button type="submit" disabled={pending}>
                  Save credential
                </Button>
              </div>
            </form>
          </CardContent>
        </Card>
      ) : null}
    </div>
  );
}

type ScheduleKind = SourceScheduleIn["kind"];

/** How often an API source syncs (P4-T6a, ADR-0125): the panel's default, an interval of its own, or off. */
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
