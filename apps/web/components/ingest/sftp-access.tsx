"use client";

/**
 * S-05 SFTP card (P1-T9b, ADR-0037): how to connect to the organisation's SFTP drop and which public keys may log in.
 * The folder is write-only: each file is checked and read like an uploaded one once it is closed (or renamed from a
 * temporary .filepart/.partial name).
 */
import type { SftpAccess, SftpKey } from "@dcs/api-client";
import { Badge, Button, Card, CardContent, CardDescription, CardHeader, CardTitle, Field, Input, Notice, relativeTime } from "@dcs/ui";
import { useState, useTransition } from "react";

import type { SftpResult } from "@/app/(app)/sources/upload/actions";

export interface SftpAccessProps {
  access: SftpAccess;
  canWrite: boolean;
  addKey: (input: { name: string; publicKey: string }) => Promise<SftpResult>;
  revokeKey: (keyId: string) => Promise<SftpResult>;
}

const KEY_TYPES = ["ssh-ed25519", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521", "ssh-rsa"];

/** The command line to connect; -P only when the port is not SSH's own. */
export function sftpCommand(access: Pick<SftpAccess, "host" | "port" | "username">): string {
  const port = access.port === 22 ? "" : `-P ${access.port} `;
  return `sftp ${port}${access.username}@${access.host}`;
}

/** A quick check before asking the server, which has the final word (key type, size, duplicates). */
export function publicKeyError(value: string): string | undefined {
  const line = value.trim();
  if (!line) return "Paste a public key.";
  if (/PRIVATE KEY/.test(line)) return "That is a private key. Paste the public key (the .pub file) instead.";
  if (line.includes("\n")) return "Paste one key, on one line.";
  const type = line.split(/\s+/)[0] ?? "";
  if (!KEY_TYPES.includes(type)) return "Paste an OpenSSH public key: it starts with ssh-ed25519, ecdsa-sha2-… or ssh-rsa.";
  return undefined;
}

export function SftpAccessCard({ access, canWrite, addKey, revokeKey }: SftpAccessProps) {
  const [current, setCurrent] = useState(access);
  const [error, setError] = useState<string>();
  const [name, setName] = useState("");
  const [publicKey, setPublicKey] = useState("");
  const [copied, setCopied] = useState(false);
  const [confirmRevoke, setConfirmRevoke] = useState<string>();
  const [pending, startTransition] = useTransition();

  function run(action: () => Promise<SftpResult>, after?: () => void) {
    setError(undefined);
    startTransition(async () => {
      const result = await action();
      if (!result.ok) {
        setError(result.error);
        return;
      }
      setCurrent(result.access);
      after?.();
    });
  }

  async function copy(value: string) {
    try {
      await navigator.clipboard.writeText(value);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      setError("Could not copy. Select the command and copy it yourself.");
    }
  }

  function submit() {
    if (!name.trim()) {
      setError("Give the key a name.");
      return;
    }
    const problem = publicKeyError(publicKey);
    if (problem) {
      setError(problem);
      return;
    }
    run(
      () => addKey({ name: name.trim(), publicKey: publicKey.trim() }),
      () => {
        setName("");
        setPublicKey("");
      },
    );
  }

  const keys = current.keys;
  const command = sftpCommand(current);

  return (
    <Card>
      <CardHeader>
        <div className="flex items-center gap-2">
          <CardTitle>Send files by SFTP</CardTitle>
          <Badge tone={keys.length > 0 ? "success" : "neutral"}>{keys.length > 0 ? "On" : "No keys yet"}</Badge>
        </div>
        <CardDescription>
          For servers and scheduled exports. Log in with an SSH key and put files in the folder; each one is checked and
          read like an uploaded file. The folder is write-only: files can't be listed or downloaded from it.
        </CardDescription>
      </CardHeader>
      <CardContent className="flex flex-col gap-5">
        <section className="flex flex-col gap-2" aria-labelledby="sftp-connect-heading">
          <h4 id="sftp-connect-heading" className="text-sm font-medium">
            Connect
          </h4>
          <dl className="grid max-w-md grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-sm">
            <dt className="text-muted-foreground">Host</dt>
            <dd>{current.host}</dd>
            <dt className="text-muted-foreground">Port</dt>
            <dd>{current.port}</dd>
            <dt className="text-muted-foreground">Username</dt>
            <dd>{current.username}</dd>
          </dl>
          <div className="flex flex-wrap items-center gap-2">
            <code className="rounded-md bg-muted px-3 py-1.5 text-sm" data-testid="sftp-command">
              {command}
            </code>
            <Button type="button" size="sm" variant="outline" onClick={() => void copy(command)}>
              {copied ? "Copied" : "Copy"}
            </Button>
          </div>
          {current.host_key ? (
            <p className="text-sm text-muted-foreground">
              The first time you connect, check that the server&apos;s key fingerprint is{" "}
              <code className="break-all" data-testid="sftp-host-key">
                {current.host_key}
              </code>
              .
            </p>
          ) : null}
          <p className="text-sm text-muted-foreground">
            Programs that send under a temporary name (.filepart, .partial) and rename at the end are fine: we wait for
            the rename.
          </p>
        </section>

        <section className="flex flex-col gap-2" aria-labelledby="sftp-keys-heading">
          <h4 id="sftp-keys-heading" className="text-sm font-medium">
            Keys that can log in
          </h4>
          {keys.length > 0 ? (
            <ul className="flex flex-col divide-y rounded-md border" aria-label="SFTP keys">
              {keys.map((k) => (
                <KeyRow
                  key={k.id}
                  sftpKey={k}
                  canWrite={canWrite}
                  pending={pending}
                  confirming={confirmRevoke === k.id}
                  onAsk={() => setConfirmRevoke(k.id)}
                  onCancel={() => setConfirmRevoke(undefined)}
                  onRevoke={() => run(() => revokeKey(k.id), () => setConfirmRevoke(undefined))}
                />
              ))}
            </ul>
          ) : (
            <p className="text-sm text-muted-foreground">
              No keys yet. {canWrite ? "Add one below to turn SFTP on." : "An owner, admin or data manager can add one."}
            </p>
          )}
        </section>

        {canWrite ? (
          <form
            className="flex max-w-xl flex-col gap-3"
            aria-label="Add an SFTP key"
            onSubmit={(e) => {
              e.preventDefault();
              submit();
            }}
          >
            <Field label="Name" htmlFor="sftp-key-name" hint="Where the key lives, such as the server's name.">
              <Input id="sftp-key-name" maxLength={80} value={name} onChange={(e) => setName(e.target.value)} placeholder="Accounts server" />
            </Field>
            <Field
              label="Public key"
              htmlFor="sftp-key-public"
              hint="The contents of the .pub file, such as ~/.ssh/id_ed25519.pub. Ed25519, ECDSA or RSA (2048 bits or more)."
            >
              <textarea
                id="sftp-key-public"
                rows={3}
                spellCheck={false}
                autoComplete="off"
                className="w-full rounded-md border border-input bg-background px-3 py-2 font-mono text-xs placeholder:text-muted-foreground"
                value={publicKey}
                onChange={(e) => setPublicKey(e.target.value)}
                placeholder="ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAA… user@host"
              />
            </Field>
            <div>
              <Button type="submit" variant="outline" disabled={pending}>
                {pending ? "Saving…" : "Add key"}
              </Button>
            </div>
          </form>
        ) : null}

        {error ? <Notice tone="danger">{error}</Notice> : null}
      </CardContent>
    </Card>
  );
}

interface KeyRowProps {
  sftpKey: SftpKey;
  canWrite: boolean;
  pending: boolean;
  confirming: boolean;
  onAsk: () => void;
  onCancel: () => void;
  onRevoke: () => void;
}

function KeyRow({ sftpKey, canWrite, pending, confirming, onAsk, onCancel, onRevoke }: KeyRowProps) {
  return (
    <li className="flex flex-wrap items-center justify-between gap-2 px-3 py-2 text-sm">
      <div className="flex min-w-0 flex-col">
        <span className="font-medium">{sftpKey.name}</span>
        <code className="break-all text-xs text-muted-foreground">
          {sftpKey.algorithm} {sftpKey.fingerprint}
        </code>
        <span className="text-xs text-muted-foreground">
          Added {relativeTime(sftpKey.created_at)} ·{" "}
          {sftpKey.last_used_at ? `last sent a file ${relativeTime(sftpKey.last_used_at)}` : "not used yet"}
        </span>
      </div>
      {canWrite ? (
        confirming ? (
          <div className="flex items-center gap-2">
            <span className="text-xs">It stops working at once.</span>
            <Button type="button" size="sm" variant="destructive" disabled={pending} onClick={onRevoke}>
              Remove
            </Button>
            <Button type="button" size="sm" variant="ghost" onClick={onCancel}>
              Keep
            </Button>
          </div>
        ) : (
          <Button type="button" size="sm" variant="outline" disabled={pending} aria-label={`Remove ${sftpKey.name}`} onClick={onAsk}>
            Remove
          </Button>
        )
      ) : null}
    </li>
  );
}
