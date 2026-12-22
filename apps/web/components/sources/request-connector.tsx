"use client";

/** S-02: ask the DCS team for a system the catalog lacks (P4-T9c). The name goes to control-api and is then cleared. */
import { Button, Field, Input, Notice } from "@dcs/ui";
import { useState, useTransition } from "react";

import type { RequestResult } from "@/app/(app)/sources/catalog/actions";
import { NAME_MAX, requestName } from "@/lib/catalog";

export interface RequestConnectorProps {
  initial?: string;
  request: (name: string) => Promise<RequestResult>;
}

export function RequestConnector({ initial = "", request }: RequestConnectorProps) {
  const [name, setName] = useState(initial);
  const [error, setError] = useState<string>();
  const [sent, setSent] = useState(false);
  const [pending, startTransition] = useTransition();
  return (
    <form
      className="flex flex-col gap-3"
      aria-label="Request a connector"
      onSubmit={(e) => {
        e.preventDefault();
        setError(undefined);
        setSent(false);
        const checked = requestName(name);
        if (!checked.ok) {
          setError(checked.error);
          return;
        }
        startTransition(async () => {
          const result = await request(checked.name);
          if (!result.ok) setError(result.error);
          else {
            setSent(true);
            setName("");
          }
        });
      }}
    >
      <Field
        label="The system you use"
        htmlFor="request-name"
        hint="The DCS team reads these names to decide which connectors to build next."
      >
        <Input
          id="request-name"
          value={name}
          maxLength={NAME_MAX}
          onChange={(e) => setName(e.target.value)}
          disabled={pending}
        />
      </Field>
      <div>
        <Button type="submit" disabled={pending}>
          {pending ? "Sending…" : "Request a connector"}
        </Button>
      </div>
      {error ? <Notice tone="danger">{error}</Notice> : null}
      {sent ? (
        <Notice tone="success">Thanks. The DCS team will look at it; meanwhile, upload its exports.</Notice>
      ) : null}
    </form>
  );
}
