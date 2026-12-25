"use client";

/**
 * Where a database is and how DCS gets there (P5-T8c, ADR-0176): `useWhere` and `WhereFields`, the form S-04 and S-08
 * share (the connector's settings, and directly or through an SSH server), and `DatabaseConnection`, S-08's settings for
 * a database. The credential DCS holds goes to the host it was typed for and to no other, so it is typed again when the
 * host, or the SSH server that says what the host's name means, changes (ADR-0166 §4).
 */
import type { Connector, DatabaseSource, DatabaseSshIn, DatabaseTlsIn, Source, TableChoice } from "@dcs/api-client";
import { Button, Card, CardContent, CardDescription, CardHeader, CardTitle, Field, Input, Notice } from "@dcs/ui";
import { type FormEvent, useState, useTransition } from "react";

import type { CertificateResult, HostKeyResult, SignInResult, SourceResult } from "@/app/(app)/sources/actions";
import { connectorLabel, credentialErrors, credentialValues, readSettings, settingsForm } from "@/lib/connectors";
import { elsewhere, GENERATED, isWarehouse, type Place, readSsh, type SshForm, sshForm, takesSsh } from "@/lib/databases";
import type { Values } from "@/lib/mytools";

import { ReplaceCredential, SignInAgain } from "./api-source-controls";
import { CredentialFields, SettingsFields } from "./connection-fields";
import { Choices, LetDcsIn, under } from "./database-parts";
import { KeyPair, ServerTrust, SshServer } from "./database-server";

export interface DatabasePatch {
  tables?: TableChoice[];
  settings?: Record<string, unknown>;
  credentials?: Record<string, string>;
  ssh?: DatabaseSshIn;
  tls?: DatabaseTlsIn;
}

export interface Where {
  settings: Record<string, unknown>;
  ssh: DatabaseSshIn;
}

/** The form's state, from what is saved or the connector's defaults. */
export function useWhere(connector: Connector, saved?: DatabaseSource) {
  const [form] = useState(() => settingsForm(connector.config_schema, saved?.settings ?? {}));
  const [values, setValues] = useState<Values>(form.values);
  const [json, setJson] = useState(form.json);
  const [ssh, setSsh] = useState<SshForm>(() => sshForm(saved?.ssh));
  const [errors, setErrors] = useState<Record<string, string>>({});

  /** What is typed now, or what is wrong with it, by `settings.<field>` and `ssh.<field>`. */
  function read(): { where: Where } | { errors: Record<string, string> } {
    const settings = readSettings(form, values, json);
    const server = readSsh(ssh);
    if ("settings" in settings && "ssh" in server) return { where: { settings: settings.settings, ssh: server.ssh } };
    const named = (part: string, found: Record<string, string>) => Object.fromEntries(Object.entries(found).map(([k, v]) => [`${part}.${k}`, v]));
    return {
      errors: {
        ...("errors" in settings ? named("settings", settings.errors) : {}),
        ...("errors" in server ? named("ssh", server.errors) : {}),
      },
    };
  }

  /** The same as it stands, right or not yet: which host it means is asked while it is typed. */
  function now(): Place {
    if (form.simple) return { settings: values, ssh };
    const typed = readSettings(form, values, json);
    return { settings: "settings" in typed ? typed.settings : (saved?.settings ?? {}), ssh };
  }

  return { form, values, setValues, json, setJson, ssh, setSsh, errors, setErrors, read, now };
}

/** What a patch says of the way there: only what the owner changed. */
export function changedWhere(saved: DatabaseSource, now: Where): Pick<DatabasePatch, "settings" | "ssh"> {
  const before = readSsh(sshForm(saved.ssh));
  const same = "ssh" in before && JSON.stringify(before.ssh) === JSON.stringify(now.ssh);
  return { settings: now.settings, ...(same ? {} : { ssh: now.ssh }) };
}

export function WhereFields({ where, connector, disabled }: { where: ReturnType<typeof useWhere>; connector: Connector; disabled?: boolean }) {
  const ssh = where.ssh;
  const errors = under(where.errors, "ssh");
  const tunnel = ssh.mode === "tunnel";
  const change = (part: Partial<SshForm>) => where.setSsh((old) => ({ ...old, ...part }));
  const inputs: { name: "host" | "port" | "user"; label: string; hint: string }[] = [
    { name: "host", label: "SSH server", hint: "Its public name or address, as you type it after ssh." },
    { name: "port", label: "SSH port", hint: "22, unless your administrator says otherwise." },
    { name: "user", label: "SSH user", hint: "A user for DCS alone. It needs no password." },
  ];
  return (
    <div className="flex flex-col gap-4">
      {takesSsh(connector) ? (
        <Choices
          legend="How DCS reaches it"
          name="way"
          value={ssh.mode}
          disabled={disabled}
          onChange={(mode) => change({ mode })}
          options={[
            { value: "direct", label: "Directly", help: "The database accepts connections from the internet, at best from DCS's addresses alone." },
            {
              value: "tunnel",
              label: "Through an SSH server of mine",
              help: "The database is open inside your network only. DCS signs in to a server there with a key of its own, and goes through it to the database and nowhere else.",
            },
          ]}
        />
      ) : null}
      {tunnel ? (
        <div className="flex flex-col gap-3 border-l-2 border-border pl-4">
          {inputs.map((f) => (
            <Field key={f.name} label={f.label} htmlFor={`ssh-${f.name}`} hint={f.hint}>
              <Input
                id={`ssh-${f.name}`}
                value={ssh[f.name]}
                inputMode={f.name === "port" ? "numeric" : undefined}
                maxLength={f.name === "host" ? 253 : 64}
                spellCheck={false}
                autoCapitalize="none"
                disabled={disabled}
                aria-invalid={errors[f.name] ? true : undefined}
                aria-describedby={errors[f.name] ? `ssh-${f.name}-error` : undefined}
                onChange={(e) => change({ [f.name]: e.target.value })}
              />
              {errors[f.name] ? (
                <p id={`ssh-${f.name}-error`} className="text-xs text-destructive">
                  {errors[f.name]}
                </p>
              ) : null}
            </Field>
          ))}
          <p className="text-xs text-muted-foreground">
            The host and port below are then the database&apos;s own, as the SSH server itself reaches it: a name inside your
            network, or 127.0.0.1 when it runs there too.
          </p>
        </div>
      ) : null}
      <SettingsFields
        idPrefix="setting"
        fields={where.form.fields}
        simple={where.form.simple}
        values={where.values}
        json={where.json}
        errors={under(where.errors, "settings")}
        disabled={disabled}
        onChange={(k, v) => where.setValues((old) => ({ ...old, [k]: v }))}
        onJson={where.setJson}
      />
    </div>
  );
}

export interface DatabaseConnectionProps {
  source: Source;
  connector: Connector;
  canWrite: boolean;
  save: (sourceId: string, patch: DatabasePatch) => Promise<SourceResult>;
  certificate: (sourceId: string) => Promise<CertificateResult>;
  hostKey: (sourceId: string) => Promise<HostKeyResult>;
  newKey: (sourceId: string) => Promise<SourceResult>;
  startSignIn: (sourceId: string, provider: string) => Promise<SignInResult>;
}

/** S-08's settings of a database source: where it is, its owner's servers, and how DCS signs in. */
export function DatabaseConnection({ source, connector, canWrite, save, certificate, hostKey, newKey, startSignIn }: DatabaseConnectionProps) {
  const [current, setCurrent] = useState(source);
  const held = current.database;
  const where = useWhere(connector, held ?? undefined);
  const [credentials, setCredentials] = useState<Record<string, string>>({});
  const [message, setMessage] = useState<{ tone: "success" | "danger" | "warning"; text: string }>();
  const [pending, startTransition] = useTransition();
  if (!held || !connector.database) return null;
  const label = connectorLabel(connector.connector);
  const warehouse = isWarehouse(connector.connector);
  const auth = connector.auth.find((a) => a.type === held.auth_type);
  const fields = auth?.type === "oauth2" ? [] : (auth?.fields ?? []);
  const moved = fields.length > 0 && elsewhere(connector, held, where.now());
  const tunnel = where.ssh.mode === "tunnel";

  function submit(e: FormEvent) {
    e.preventDefault();
    if (!held) return;
    const read = where.read();
    const typed = credentialValues(fields, credentials);
    const wrong = moved ? credentialErrors(fields, typed) : {};
    where.setErrors({
      ...("errors" in read ? read.errors : {}),
      ...Object.fromEntries(Object.entries(wrong).map(([k, v]) => [`credentials.${k}`, v])),
    });
    if ("errors" in read || Object.keys(wrong).length > 0) return;
    setMessage(undefined);
    startTransition(async () => {
      const result = await save(current.id, { ...changedWhere(held, read.where), ...(moved ? { credentials: typed } : {}) });
      if (!result.ok) {
        setMessage({ tone: "danger", text: result.error });
        return;
      }
      setCredentials({});
      setCurrent(result.source);
      const line = result.source.database?.ssh?.authorized_key;
      const again = "They may name another database: let DCS find its tables again on the Tables tab. The next sync reads each chosen table whole.";
      setMessage(
        line && line !== held.ssh?.authorized_key
          ? { tone: "warning", text: `Settings saved. The line for your SSH server is a new one: put it in authorized_keys, below, or DCS cannot get through. ${again}` }
          : { tone: "success", text: `Settings saved. ${again}` },
      );
    });
  }

  return (
    <div className="flex flex-col gap-4">
      <Card>
        <CardHeader>
          <CardTitle>Where it is</CardTitle>
          <CardDescription>{warehouse ? `The account DCS reads at ${label}.` : "The database, and how DCS gets to it."}</CardDescription>
        </CardHeader>
        <CardContent>
          <form onSubmit={submit} className="flex flex-col gap-4" aria-label="Connection settings" noValidate>
            <WhereFields where={where} connector={connector} disabled={!canWrite || pending} />
            {canWrite && moved ? (
              <>
                <p className="text-sm">
                  This is another host. DCS sends the credential it holds to no other host, so type it again here.
                </p>
                <CredentialFields
                  idPrefix="moved"
                  fields={fields}
                  values={credentials}
                  errors={under(where.errors, "credentials")}
                  disabled={pending}
                  onChange={(k, v) => setCredentials((old) => ({ ...old, [k]: v }))}
                />
              </>
            ) : null}
            {canWrite ? <LetDcsIn addresses={connector.database.addresses} door={warehouse ? "warehouse" : tunnel ? "ssh" : "database"} /> : null}
            {canWrite ? (
              <div>
                <Button type="submit" disabled={pending}>
                  {pending ? "Saving…" : "Save settings"}
                </Button>
              </div>
            ) : null}
            {message ? <Notice tone={message.tone}>{message.text}</Notice> : null}
          </form>
        </CardContent>
      </Card>
      {held.ssh ? <SshServer source={current} canWrite={canWrite} save={save} look={hostKey} newKey={newKey} onSaved={setCurrent} /> : null}
      {connector.database.transport === "tls" ? (
        <ServerTrust source={current} canWrite={canWrite} save={save} look={certificate} onSaved={setCurrent} />
      ) : null}
      {held.auth_type === GENERATED ? (
        <KeyPair source={current} connector={connector} label={label} canWrite={canWrite} newKey={newKey} onSaved={setCurrent} />
      ) : null}
      {auth?.type === "oauth2" && auth.provider && canWrite ? (
        <SignInAgain sourceId={current.id} provider={auth.provider} start={startSignIn} />
      ) : null}
      {fields.length > 0 && canWrite && !moved ? <ReplaceCredential sourceId={current.id} fields={fields} help={auth?.help} save={save} /> : null}
    </div>
  );
}
