"use client";

/**
 * S-05 e-mail-in card (P1-T9a, ADR-0036): the organisation's address for sending files by e-mail, who may send to it,
 * and what happened to the last message. Attachments go through the same checks and parsers as uploaded files.
 */
import type { InboundAddress } from "@dcs/api-client";
import { Badge, Button, Card, CardContent, CardDescription, CardHeader, CardTitle, Input, Notice, relativeTime } from "@dcs/ui";
import { useState, useTransition } from "react";

import { mailRefusal } from "@/lib/ingest";

import type { InboundResult } from "@/app/(app)/sources/upload/actions";

export interface EmailInProps {
  address: InboundAddress | null;
  canWrite: boolean;
  create: () => Promise<InboundResult>;
  rotate: () => Promise<InboundResult>;
  saveSenders: (senders: string[]) => Promise<InboundResult>;
  setStatus: (status: "active" | "disabled") => Promise<InboundResult>;
}

const MAILBOX = /^[^@\s]+@[^@\s]+\.[^@\s]+$/;
const DOMAIN = /^@[^@\s]+\.[^@\s]+$/;

/** A quick check before asking the server, which has the final word. */
export function senderEntryError(value: string, existing: string[]): string | undefined {
  const entry = value.trim().toLowerCase();
  if (!entry) return "Enter an e-mail address or a domain.";
  if (!MAILBOX.test(entry) && !DOMAIN.test(entry)) return "Write an address (ap@vendor.com) or a whole domain (@vendor.com).";
  if (existing.includes(entry)) return "Already on the list.";
  return undefined;
}

export function EmailIn({ address, canWrite, create, rotate, saveSenders, setStatus }: EmailInProps) {
  const [current, setCurrent] = useState(address);
  const [error, setError] = useState<string>();
  const [entry, setEntry] = useState("");
  const [copied, setCopied] = useState(false);
  const [confirmRotate, setConfirmRotate] = useState(false);
  const [pending, startTransition] = useTransition();

  function run(action: () => Promise<InboundResult>, after?: () => void) {
    setError(undefined);
    startTransition(async () => {
      const result = await action();
      if (!result.ok) {
        setError(result.error);
        return;
      }
      setCurrent(result.address);
      after?.();
    });
  }

  async function copy(value: string) {
    try {
      await navigator.clipboard.writeText(value);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      setError("Could not copy. Select the address and copy it yourself.");
    }
  }

  if (!current) {
    return (
      <Card>
        <CardHeader>
          <CardTitle>Send files by e-mail</CardTitle>
          <CardDescription>
            Get an address for your organisation. Files attached to messages sent to it are checked and read just like
            the files you upload here.
          </CardDescription>
        </CardHeader>
        <CardContent className="flex flex-col gap-3">
          {canWrite ? (
            <div>
              <Button type="button" disabled={pending} onClick={() => run(create)}>
                {pending ? "Creating…" : "Create an address"}
              </Button>
            </div>
          ) : (
            <p className="text-sm text-muted-foreground">An owner, admin or data manager can create the address.</p>
          )}
          {error ? <Notice tone="danger">{error}</Notice> : null}
        </CardContent>
      </Card>
    );
  }

  const active = current.status === "active";
  const senders = current.allowed_senders;
  const refusal = mailRefusal(current.last_refused_reason);

  function addSender() {
    const problem = senderEntryError(entry, senders);
    if (problem) {
      setError(problem);
      return;
    }
    const value = entry.trim().toLowerCase();
    run(
      () => saveSenders([...senders, value]),
      () => setEntry(""),
    );
  }

  return (
    <Card>
      <CardHeader>
        <div className="flex items-center gap-2">
          <CardTitle>Send files by e-mail</CardTitle>
          <Badge tone={active ? "success" : "neutral"}>{active ? "On" : "Turned off"}</Badge>
        </div>
        <CardDescription>
          Forward invoices, statements and exports to this address. We keep each message as it arrived and read its
          attachments like uploaded files.
        </CardDescription>
      </CardHeader>
      <CardContent className="flex flex-col gap-5">
        <div className="flex flex-wrap items-center gap-2">
          <code className="rounded-md bg-muted px-3 py-1.5 text-sm" data-testid="inbound-address">
            {current.address}
          </code>
          <Button type="button" size="sm" variant="outline" onClick={() => void copy(current.address)}>
            {copied ? "Copied" : "Copy"}
          </Button>
        </div>

        <section className="flex flex-col gap-2" aria-labelledby="senders-heading">
          <h4 id="senders-heading" className="text-sm font-medium">
            Who can send
          </h4>
          <p className="text-sm text-muted-foreground">
            Members of your organisation, from the address they sign in with, plus the addresses and domains below.
            Messages from anyone else are refused.
          </p>
          {senders.length > 0 ? (
            <ul className="flex flex-wrap gap-2" aria-label="Allowed senders">
              {senders.map((s) => (
                <li key={s} className="flex items-center gap-1 rounded-full bg-muted py-0.5 pl-3 pr-1 text-sm">
                  <span>{s}</span>
                  {canWrite ? (
                    <Button
                      type="button"
                      size="sm"
                      variant="ghost"
                      className="h-6 px-2"
                      aria-label={`Remove ${s}`}
                      disabled={pending}
                      onClick={() => run(() => saveSenders(senders.filter((x) => x !== s)))}
                    >
                      ×
                    </Button>
                  ) : null}
                </li>
              ))}
            </ul>
          ) : (
            <p className="text-sm text-muted-foreground">No other senders yet.</p>
          )}
          {canWrite ? (
            <form
              className="flex max-w-md gap-2"
              onSubmit={(e) => {
                e.preventDefault();
                addSender();
              }}
            >
              <Input
                aria-label="Address or domain to allow"
                placeholder="ap@vendor.com or @vendor.com"
                value={entry}
                onChange={(e) => setEntry(e.target.value)}
              />
              <Button type="submit" variant="outline" disabled={pending}>
                Allow
              </Button>
            </form>
          ) : null}
        </section>

        <section className="flex flex-col gap-1 text-sm" aria-label="Recent activity">
          <p>
            {current.last_received_at
              ? `Last message received ${relativeTime(current.last_received_at)}.`
              : "No messages received yet."}
          </p>
          {current.last_refused_at && refusal ? (
            <p className="text-muted-foreground">
              Last refused {relativeTime(current.last_refused_at)}: {refusal}{" "}
              {current.refused_count > 1 ? `${current.refused_count} refused in total.` : null}
            </p>
          ) : null}
        </section>

        {error ? <Notice tone="danger">{error}</Notice> : null}

        {canWrite ? (
          <div className="flex flex-wrap items-center gap-2">
            {confirmRotate ? (
              <>
                <span className="text-sm">The current address stops working at once. Get a new one?</span>
                <Button
                  type="button"
                  size="sm"
                  variant="destructive"
                  disabled={pending}
                  onClick={() => run(rotate, () => setConfirmRotate(false))}
                >
                  Get a new address
                </Button>
                <Button type="button" size="sm" variant="ghost" onClick={() => setConfirmRotate(false)}>
                  Keep this one
                </Button>
              </>
            ) : (
              <>
                <Button type="button" size="sm" variant="outline" disabled={pending} onClick={() => setConfirmRotate(true)}>
                  New address
                </Button>
                <Button
                  type="button"
                  size="sm"
                  variant="outline"
                  disabled={pending}
                  onClick={() => run(() => setStatus(active ? "disabled" : "active"))}
                >
                  {active ? "Turn off" : "Turn on"}
                </Button>
              </>
            )}
          </div>
        ) : null}
      </CardContent>
    </Card>
  );
}
