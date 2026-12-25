"use client";

/**
 * What an owner does once at their own server so DCS can sign in there (P5-T8c, ADR-0176), on S-04 and S-08:
 *
 * * `SshServer`: the line that lets DCS's key through to the database and nowhere else, and the server's host key,
 *   which DCS shows as the server showed it and the owner confirms by comparing its fingerprint (ADR-0175);
 * * `ServerTrust`: what the database's certificate is trusted by: a public authority, the owner's own, or the server's
 *   one certificate, looked at now and compared the same way (ADR-0166);
 * * `KeyPair`: the lines that give a warehouse the public half of the key DCS made (ADR-0174).
 *
 * Public keys, fingerprints and certificates are no secrets; the private halves never leave DCS.
 */
import type { Certificate, Connector, DatabaseSshIn, DatabaseTlsIn, ServerCertificate, ShownHostKey, Source } from "@dcs/api-client";
import { Button, Card, CardContent, CardDescription, CardHeader, CardTitle, formatDateTime, Label, Notice } from "@dcs/ui";
import { type ChangeEvent, type FormEvent, useState, useTransition } from "react";

import type { CertificateResult, HostKeyResult, SourceResult } from "@/app/(app)/sources/actions";
import { fingerprintText, hostKeyCommand, readTrust, snippetValues, trustText, type TrustForm } from "@/lib/databases";

import { Choices, CopyButton, Lines, NewKey, ReasonNotice, UserSnippet } from "./database-parts";

export type SaveServer = (sourceId: string, patch: { ssh?: DatabaseSshIn; tls?: DatabaseTlsIn }) => Promise<SourceResult>;

interface CardProps {
  source: Source;
  canWrite: boolean;
  /** The source as the API has it after a change. */
  onSaved: (source: Source) => void;
}

export function SshServer({
  source,
  canWrite,
  save,
  look,
  newKey,
  onSaved,
}: CardProps & {
  save: SaveServer;
  look: (sourceId: string) => Promise<HostKeyResult>;
  newKey: (sourceId: string) => Promise<SourceResult>;
}) {
  const [shown, setShown] = useState<ShownHostKey>();
  const [message, setMessage] = useState<{ tone: "success" | "danger"; text: string }>();
  const [pending, startTransition] = useTransition();
  const ssh = source.database?.ssh;
  if (!ssh) return null;
  const confirmed = ssh.host_key;
  const seen = shown?.ok ? shown.host_key : undefined;
  const same = Boolean(seen && confirmed && seen.key === confirmed.key);

  function ask() {
    setMessage(undefined);
    startTransition(async () => {
      const result = await look(source.id);
      if (result.ok) setShown(result.shown);
      else setMessage({ tone: "danger", text: result.error });
    });
  }

  function change(what: () => Promise<SourceResult>, done: string) {
    setMessage(undefined);
    startTransition(async () => {
      const result = await what();
      if (!result.ok) {
        setMessage({ tone: "danger", text: result.error });
        return;
      }
      setShown(undefined);
      setMessage({ tone: "success", text: done });
      onSaved(result.source);
    });
  }

  return (
    <Card>
      <CardHeader>
        <CardTitle>Your SSH server</CardTitle>
        <CardDescription>
          DCS signs in to {ssh.host} as {ssh.user} with a key of its own, and goes through it to the database and nowhere else.
        </CardDescription>
      </CardHeader>
      <CardContent className="flex flex-col gap-5 text-sm">
        <section aria-label="Let DCS's key in" className="flex flex-col gap-2">
          <h3 className="font-medium">1. Let DCS&apos;s key in</h3>
          {ssh.authorized_key ? (
            <>
              <p>
                On the server, put this line in the file <code>~/.ssh/authorized_keys</code> of the user {ssh.user}. Make that
                user for DCS alone, without a password, if it is not there yet.
              </p>
              <Lines label="Line for authorized_keys">{ssh.authorized_key}</Lines>
              <CopyButton text={ssh.authorized_key} label="Copy the line" failed="Select the line and copy it yourself." />
              <p className="text-xs text-muted-foreground">
                The key can open a way to this database, at the host and port in the line. It cannot run a command, copy a file
                or reach anything else. The line changes when the database&apos;s host or port does.
              </p>
            </>
          ) : (
            <Notice tone="warning">DCS cannot say which key it holds for this server. Make a new one.</Notice>
          )}
          {canWrite ? (
            <NewKey
              where="in authorized_keys"
              disabled={pending}
              make={() => change(() => newKey(source.id), "DCS made a new key. Put the new line in place of the old one.")}
            />
          ) : null}
        </section>
        <section aria-label="Confirm it is your server" className="flex flex-col gap-2">
          <h3 className="font-medium">2. Confirm it is your server</h3>
          {confirmed ? (
            <p>
              You confirmed its host key: <code className="break-all">{confirmed.fingerprint}</code>. DCS signs in to no server
              that shows another.
            </p>
          ) : (
            <p>DCS signs in to no server until you have confirmed it is yours, by its host key.</p>
          )}
          {shown && !shown.ok ? <ReasonNotice code={shown.reason ?? "ssh_unreachable"} /> : null}
          {seen && same ? <Notice tone="success">It shows the key you confirmed.</Notice> : null}
          {seen && !same ? (
            <Notice tone="warning">
              {confirmed ? <p className="font-medium">This is not the key you confirmed before.</p> : null}
              <p>
                The server shows this host key ({seen.algorithm}): <code className="break-all">{seen.fingerprint}</code>
              </p>
              <p className="mt-2">Run this on the server itself. If it prints the same fingerprint, the server is yours:</p>
              <Lines label="Command that prints the fingerprint">{hostKeyCommand(seen.algorithm)}</Lines>
              {canWrite ? (
                <Button
                  size="sm"
                  className="mt-2"
                  disabled={pending}
                  onClick={() =>
                    change(
                      () => save(source.id, { ssh: { mode: "tunnel", host: ssh.host, port: ssh.port, user: ssh.user, host_key: seen.key } }),
                      "Confirmed. DCS signs in to this server and no other.",
                    )
                  }
                >
                  It is the same: confirm
                </Button>
              ) : null}
            </Notice>
          ) : null}
          {canWrite ? (
            <Button size="sm" variant="outline" className="w-fit" disabled={pending} onClick={ask}>
              {pending ? "One moment…" : confirmed ? "Look at its host key again" : "Show the server's host key"}
            </Button>
          ) : null}
        </section>
        {message ? <Notice tone={message.tone}>{message.text}</Notice> : null}
      </CardContent>
    </Card>
  );
}

/** What a certificate says, for its owner to compare. */
function CertificateFacts({ certificate }: { certificate: Certificate }) {
  const facts: [string, string][] = [
    ["For", certificate.names.join(", ") || certificate.subject],
    ["Signed by", certificate.self_signed ? "Itself" : certificate.issuer],
    ["Valid until", formatDateTime(certificate.not_after)],
    ["SHA-256 fingerprint", fingerprintText(certificate.sha256)],
  ];
  return (
    <dl className="grid gap-x-4 gap-y-1 text-xs sm:grid-cols-[auto_1fr]">
      {facts.map(([label, text]) => (
        <div key={label} className="contents">
          <dt className="text-muted-foreground">{label}</dt>
          <dd className="break-all">{text}</dd>
        </div>
      ))}
    </dl>
  );
}

const NO_CERTIFICATE: TrustForm = { mode: "ca", certificate: "", checkName: true };

/** The certificate of the owner's own authority, pasted or read from its file, in the browser. */
export function AuthorityFields({
  form,
  error,
  disabled,
  onChange,
}: {
  form: TrustForm;
  error?: string;
  disabled?: boolean;
  onChange: (form: TrustForm) => void;
}) {
  async function read(e: ChangeEvent<HTMLInputElement>) {
    const file = e.target.files?.[0];
    if (file) onChange({ ...form, certificate: await file.slice(0, 1024 * 1024).text() });
  }

  return (
    <div className="flex flex-col gap-3">
      <div className="flex flex-col gap-1.5">
        <Label htmlFor="ca-certificate">Your authority&apos;s certificate (PEM)</Label>
        <textarea
          id="ca-certificate"
          className="min-h-28 w-full rounded-md border border-input bg-background p-2 font-mono text-xs disabled:opacity-50"
          spellCheck={false}
          placeholder="-----BEGIN CERTIFICATE-----"
          value={form.certificate}
          disabled={disabled}
          aria-invalid={error ? true : undefined}
          aria-describedby={error ? "ca-certificate-error ca-certificate-help" : "ca-certificate-help"}
          onChange={(e) => onChange({ ...form, certificate: e.target.value })}
        />
        <p id="ca-certificate-help" className="text-xs text-muted-foreground">
          The certificate that signed the server&apos;s, as your hosting provider or administrator gives it. Never a private key.
        </p>
        {error ? (
          <p id="ca-certificate-error" className="text-xs text-destructive">
            {error}
          </p>
        ) : null}
        <Label htmlFor="ca-file" className="text-xs">
          Or choose its file
        </Label>
        <input id="ca-file" type="file" accept=".pem,.crt,.cer,.ca-bundle" className="text-xs" disabled={disabled} onChange={(e) => void read(e)} />
      </div>
      <div className="flex items-start gap-3">
        <input
          id="ca-name"
          type="checkbox"
          className="mt-1"
          checked={!form.checkName}
          disabled={disabled}
          onChange={(e) => onChange({ ...form, checkName: !e.target.checked })}
        />
        <div className="text-sm">
          <Label htmlFor="ca-name">The server&apos;s certificate does not name its host</Label>
          <p className="text-xs text-muted-foreground">
            Only for an authority that signs this one server and no other, as Google Cloud SQL&apos;s does.
          </p>
        </div>
      </div>
    </div>
  );
}

export function ServerTrust({
  source,
  canWrite,
  save,
  look,
  onSaved,
}: CardProps & { save: SaveServer; look: (sourceId: string) => Promise<CertificateResult> }) {
  const tls = source.database?.tls;
  const tunnelled = Boolean(source.database?.ssh);
  const [mode, setMode] = useState<DatabaseTlsIn["mode"]>(tls?.mode ?? "public");
  const [form, setForm] = useState<TrustForm>(NO_CERTIFICATE);
  const [error, setError] = useState<string>();
  const [shown, setShown] = useState<ServerCertificate>();
  const [message, setMessage] = useState<{ tone: "success" | "danger"; text: string }>();
  const [pending, startTransition] = useTransition();
  if (!tls) return null;

  function store(next: DatabaseTlsIn) {
    setMessage(undefined);
    startTransition(async () => {
      const result = await save(source.id, { tls: next });
      if (!result.ok) {
        setMessage({ tone: "danger", text: result.error });
        return;
      }
      setForm(NO_CERTIFICATE);
      setShown(undefined);
      setMessage({ tone: "success", text: "Saved. DCS checks the server's certificate so from now on." });
      onSaved(result.source);
    });
  }

  function submit(e: FormEvent) {
    e.preventDefault();
    const read = readTrust({ ...form, mode: mode === "public" ? "public" : "ca" });
    setError("error" in read ? read.error : undefined);
    if ("tls" in read) store(read.tls);
  }

  function ask() {
    setMessage(undefined);
    startTransition(async () => {
      const result = await look(source.id);
      if (result.ok) setShown(result.shown);
      else setMessage({ tone: "danger", text: result.error });
    });
  }

  return (
    <Card>
      <CardHeader>
        <CardTitle>The server&apos;s certificate</CardTitle>
        <CardDescription>
          DCS reads a database only over a connection it can trust. It trusts this one by: {trustText(tls, tunnelled)}.
        </CardDescription>
      </CardHeader>
      <CardContent className="flex flex-col gap-4 text-sm">
        {tls.certificates.map((c) => (
          <CertificateFacts key={c.sha256} certificate={c} />
        ))}
        {canWrite ? (
          <form onSubmit={submit} className="flex flex-col gap-3" aria-label="What to trust the server by" noValidate>
            <Choices
              legend="Trust it by"
              name="trust"
              value={mode}
              disabled={pending}
              onChange={(m) => {
                setMode(m);
                setError(undefined);
              }}
              options={[
                tunnelled
                  ? {
                      value: "public",
                      label: "The SSH connection",
                      help: "It protects the way to your server. Behind it, DCS uses TLS where the database offers it, and checks no certificate.",
                    }
                  : {
                      value: "public",
                      label: "A public authority",
                      help: "The certificate is signed by one that browsers trust too, and names the host. Most hosted databases have one.",
                    },
                {
                  value: "ca",
                  label: "An authority of my own, or my provider's",
                  help: "Amazon RDS, Google Cloud SQL and Azure, and companies with their own, publish the authority's certificate.",
                },
                {
                  value: "pinned",
                  label: "This one certificate",
                  help: "For a server that signed its own. DCS shows it to you, and trusts it and no other. When it is renewed, confirm the new one here.",
                },
              ]}
            />
            {mode === "ca" ? <AuthorityFields form={form} error={error} disabled={pending} onChange={setForm} /> : null}
            {mode === "pinned" ? (
              <Button type="button" size="sm" variant="outline" className="w-fit" disabled={pending} onClick={ask}>
                {pending ? "One moment…" : "Look at the server's certificate"}
              </Button>
            ) : (
              <Button type="submit" size="sm" className="w-fit" disabled={pending || (mode === "public" && tls.mode === "public")}>
                {pending ? "Saving…" : "Save"}
              </Button>
            )}
          </form>
        ) : null}
        {mode === "pinned" && shown && !shown.ok ? <ReasonNotice code={shown.reason ?? "tls_failed"} /> : null}
        {mode === "pinned" && shown?.ok && shown.certificate ? (
          <Notice tone="warning">
            <p className="font-medium">The server shows this certificate:</p>
            <div className="my-2">
              <CertificateFacts certificate={shown.certificate} />
            </div>
            <p>Compare the fingerprint with the server&apos;s own. On the server, this prints it (use its certificate&apos;s file):</p>
            <Lines label="Command that prints the certificate's fingerprint">openssl x509 -noout -fingerprint -sha256 -in server.crt</Lines>
            {shown.can_pin && shown.pem ? (
              <Button
                size="sm"
                className="mt-2"
                disabled={pending}
                onClick={() => store({ mode: "pinned", certificate: shown.pem, check_name: true })}
              >
                It is the same: trust it
              </Button>
            ) : (
              <p className="mt-2">
                DCS cannot trust this one alone: it has expired, or another authority signed it. Renew it, or give DCS that
                authority&apos;s certificate.
              </p>
            )}
          </Notice>
        ) : null}
        {message ? <Notice tone={message.tone}>{message.text}</Notice> : null}
      </CardContent>
    </Card>
  );
}

export function KeyPair({
  source,
  connector,
  label,
  canWrite,
  newKey,
  onSaved,
}: CardProps & { connector: Connector; label: string; newKey: (sourceId: string) => Promise<SourceResult> }) {
  const [message, setMessage] = useState<{ tone: "success" | "danger"; text: string }>();
  const [pending, startTransition] = useTransition();
  const held = source.database;
  if (!held || !connector.database) return null;

  function make() {
    setMessage(undefined);
    startTransition(async () => {
      const result = await newKey(source.id);
      if (!result.ok) {
        setMessage({ tone: "danger", text: result.error });
        return;
      }
      setMessage({ tone: "success", text: "DCS made a new key. Run the lines again: they hold it." });
      onSaved(result.source);
    });
  }

  return (
    <Card>
      <CardHeader>
        <CardTitle>Give {label} DCS&apos;s key</CardTitle>
        <CardDescription>
          DCS made a key for this source and keeps its private half sealed: nobody types or sees it. These lines make a user that
          can only read, and that can sign in only with this key.
        </CardDescription>
      </CardHeader>
      <CardContent className="flex flex-col gap-3 text-sm">
        {held.public_key ? (
          <UserSnippet database={connector.database} values={snippetValues(held.settings, { public_key: held.public_key })} />
        ) : (
          <Notice tone="warning">DCS cannot say which key it holds for this source. Make a new one.</Notice>
        )}
        {canWrite ? <NewKey where={`known to ${label}`} disabled={pending} make={make} /> : null}
        {message ? <Notice tone={message.tone}>{message.text}</Notice> : null}
      </CardContent>
    </Card>
  );
}
