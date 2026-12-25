"use client";

/**
 * The small parts S-04 and S-08 share for a database (P5-T8a, P5-T8c, ADR-0156, ADR-0176): a copy button, a choice
 * between ways, a reason in words, the addresses a firewall lets in, and the lines that let DCS in as a user that can
 * only read. Everything an owner or a server named is text.
 */
import type { Connector } from "@dcs/api-client";
import { Button, Field, Input, Label, Notice } from "@dcs/ui";
import { useState } from "react";

import { databaseReason, defaultNamespace, isWarehouse, snippetText } from "@/lib/databases";

/** The errors of one part of a form, by field. */
export function under(errors: Record<string, string>, part: string): Record<string, string> {
  return Object.fromEntries(
    Object.entries(errors)
      .filter(([k]) => k.startsWith(`${part}.`))
      .map(([k, v]) => [k.slice(part.length + 1), v]),
  );
}

/** `failed`: what to do instead where the browser lets no page copy. */
export function CopyButton({ text, label, failed }: { text: string; label: string; failed: string }) {
  const [copied, setCopied] = useState(false);
  const [refused, setRefused] = useState(false);

  async function copy() {
    setRefused(false);
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      setRefused(true);
    }
  }

  return (
    <>
      <Button type="button" size="sm" variant="outline" className="w-fit" onClick={() => void copy()}>
        {copied ? "Copied" : label}
      </Button>
      {refused ? <p className="text-xs text-destructive">Could not copy. {failed}</p> : null}
    </>
  );
}

export function Choices<T extends string>({
  legend,
  name,
  value,
  options,
  disabled,
  onChange,
}: {
  legend: string;
  name: string;
  value: T;
  options: { value: T; label: string; help: string }[];
  disabled?: boolean;
  onChange: (value: T) => void;
}) {
  return (
    <fieldset disabled={disabled} className="flex flex-col gap-2">
      <legend className="mb-1 text-sm font-medium">{legend}</legend>
      {options.map((o) => {
        const id = `${name}-${o.value}`;
        return (
          <div key={o.value} className="flex items-start gap-3">
            <input
              id={id}
              type="radio"
              name={name}
              className="mt-1"
              checked={value === o.value}
              aria-describedby={`${id}-help`}
              onChange={() => onChange(o.value)}
            />
            <div className="text-sm">
              <Label htmlFor={id}>{o.label}</Label>
              <p id={`${id}-help`} className="text-xs text-muted-foreground">
                {o.help}
              </p>
            </div>
          </div>
        );
      })}
    </fieldset>
  );
}

/** Why DCS could not, by the worker's reason code: never the server's own words. */
export function ReasonNotice({ code, connector }: { code: string | null | undefined; connector?: string }) {
  const reason = databaseReason(code, connector);
  if (!reason) return null;
  return (
    <Notice tone="danger">
      <p className="font-medium">{reason.title}</p>
      <p className="mt-1">{reason.help}</p>
    </Notice>
  );
}

/** What DCS connects to first, whose firewall has to let it in. */
export type Door = "database" | "ssh" | "warehouse";

const DOORS: Record<Door, { ask: string; none: string }> = {
  database: {
    ask: "If a firewall says who may connect to your database, let these addresses in, and no others for DCS:",
    none: "DCS has no fixed address in your region yet, so a firewall cannot let it in by address. Do not open your database to the whole internet for DCS.",
  },
  ssh: {
    ask: "Let these addresses in to your SSH server, and no others for DCS. The database itself stays closed to the internet:",
    none: "DCS has no fixed address in your region yet, so a firewall cannot let it in by address. Your SSH server then has to accept connections from anywhere: let it take keys alone, never passwords.",
  },
  warehouse: {
    ask: "If your account has a network policy that says who may sign in, let these addresses in:",
    none: "DCS has no fixed address in your region yet, so a network policy of your account cannot let it in by address.",
  },
};

/** The addresses an owner's firewall lets in (ADR-0166): DCS's fixed ones in the organisation's region, or that it has
 * none there, which is no reason to open a database to everyone. */
export function LetDcsIn({ addresses, door }: { addresses: string[]; door: Door }) {
  if (addresses.length === 0) return <p className="text-xs text-muted-foreground">{DOORS[door].none}</p>;
  return (
    <section aria-label="Let DCS in" className="flex flex-col gap-2 text-sm">
      <p>{DOORS[door].ask}</p>
      <ul className="flex flex-wrap gap-2">
        {addresses.map((a) => (
          <li key={a} className="rounded-md bg-muted px-2 py-1 font-mono text-xs">
            {a}
          </li>
        ))}
      </ul>
      <CopyButton text={addresses.join("\n")} label="Copy the addresses" failed="Select the addresses and copy them yourself." />
    </section>
  );
}

/** A line or lines to run or paste elsewhere. */
export function Lines({ label, children }: { label: string; children: string }) {
  return (
    <pre className="overflow-x-auto rounded-md bg-muted p-3 text-xs" tabIndex={0} aria-label={label}>
      {children}
    </pre>
  );
}

/** The snippet that lets DCS in, filled in as the owner types. A password stays hidden on the page; copying the snippet
 * copies it. */
export function UserSnippet({ database, values }: { database: NonNullable<Connector["database"]>; values: Record<string, string> }) {
  const [namespace, setNamespace] = useState(() => defaultNamespace(database.engine));
  const [shown, setShown] = useState(false);
  const hidden = Boolean(values.password) && !shown;
  const typed = { ...values, namespace };
  return (
    <div className="flex flex-col gap-2" data-testid="snippet">
      {database.snippet.text.includes("{{namespace}}") ? (
        <Field
          label={`${database.namespace.charAt(0).toUpperCase()}${database.namespace.slice(1)} to read`}
          htmlFor="snippet-namespace"
          hint="Used in the lines below only."
        >
          <Input id="snippet-namespace" value={namespace} maxLength={300} spellCheck={false} onChange={(e) => setNamespace(e.target.value)} />
        </Field>
      ) : null}
      <Lines label={isWarehouse(database.engine) ? "Lines that let DCS in" : "Lines that make the user"}>
        {snippetText(database.engine, database.snippet.text, hidden ? { ...typed, password: "••••••••" } : typed)}
      </Lines>
      <div className="flex flex-wrap items-center gap-2">
        <CopyButton
          text={snippetText(database.engine, database.snippet.text, typed)}
          label="Copy these lines"
          failed={`${values.password ? "Show the password, then select" : "Select"} the text and copy it yourself.`}
        />
        {values.password ? (
          <Button type="button" size="sm" variant="ghost" aria-pressed={shown} onClick={() => setShown(!shown)}>
            {shown ? "Hide the password" : "Show the password"}
          </Button>
        ) : null}
      </div>
      {database.snippet.help ? <p className="text-xs text-muted-foreground">{database.snippet.help}</p> : null}
    </div>
  );
}

/** A new key in place of the one DCS holds: asked twice, for the old one stops working at once. */
export function NewKey({ where, disabled, make }: { where: string; disabled: boolean; make: () => void }) {
  const [asked, setAsked] = useState(false);
  if (!asked) {
    return (
      <Button type="button" size="sm" variant="ghost" className="w-fit" disabled={disabled} onClick={() => setAsked(true)}>
        Make a new key
      </Button>
    );
  }
  return (
    <Notice tone="warning">
      <p>The key DCS has now stops working at once. DCS signs in again when the new one is {where}.</p>
      <div className="mt-2 flex gap-2">
        <Button
          type="button"
          size="sm"
          disabled={disabled}
          onClick={() => {
            setAsked(false);
            make();
          }}
        >
          Make the new key
        </Button>
        <Button type="button" size="sm" variant="ghost" onClick={() => setAsked(false)}>
          Keep the old one
        </Button>
      </div>
    </Notice>
  );
}
