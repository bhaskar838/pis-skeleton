"use client";

import { Field, Input } from "@dcs/ui";
import { useActionState } from "react";

import { changeConnector, triageCandidate } from "@/app/actions";
import { FormMessage, SubmitButton } from "@/components/form-bits";
import { type Candidate, type RegistryEntry, TRIAGE_LABEL, type TriageAction } from "@/lib/registry";

/** M-04: the operator's values on one entry, the only ones staff change (plan D11); the API audits each change. */
export function OperatorForm({ entry }: { entry: RegistryEntry }) {
  const [state, action] = useActionState(changeConnector, null);
  const rateHint =
    entry.spec_rate_per_second !== null
      ? `Lower than the connector's ${entry.spec_rate_per_second} a second, for every source of it. Empty: the connector's own.`
      : "Only an entry whose connector ships has a rate to lower.";
  return (
    <form action={action} className="flex flex-col gap-3">
      <input type="hidden" name="catalog_id" value={entry.id} />
      <input type="hidden" name="spec_rate" value={entry.spec_rate_per_second ?? ""} />
      <Field label="Offered to organisations" htmlFor="op-enabled" hint="Disabled: the catalog's search and the onboarding plan leave it out.">
        <select id="op-enabled" name="enabled" defaultValue={entry.enabled ? "yes" : "no"} className="h-9 rounded-md border border-border bg-background px-2 text-sm">
          <option value="yes">Enabled</option>
          <option value="no">Disabled</option>
        </select>
      </Field>
      <Field label="Aliases" htmlFor="op-aliases" hint="Other names owners know it by, one a line. The seed's own names need no alias.">
        <textarea
          id="op-aliases"
          name="aliases"
          rows={3}
          maxLength={3000}
          defaultValue={entry.operator_aliases.join("\n")}
          className="rounded-md border border-border bg-background p-2 text-sm"
        />
      </Field>
      <Field label="Notes" htmlFor="op-notes" hint="For staff only.">
        <textarea
          id="op-notes"
          name="notes"
          rows={3}
          maxLength={2000}
          defaultValue={entry.operator_notes ?? ""}
          className="rounded-md border border-border bg-background p-2 text-sm"
        />
      </Field>
      <Field label="Rate override (requests a second)" htmlFor="op-rate" hint={rateHint}>
        <Input
          id="op-rate"
          name="rate"
          inputMode="decimal"
          defaultValue={entry.rate_per_second ?? ""}
          disabled={entry.spec_rate_per_second === null}
          autoComplete="off"
        />
      </Field>
      <FormMessage state={state} />
      <SubmitButton>Save</SubmitButton>
    </form>
  );
}

/** M-04: one name's triage, for every organisation that typed it. Merging needs the entry's ID. */
export function TriageForm({ candidate, actions }: { candidate: Candidate; actions: TriageAction[] }) {
  const [state, action] = useActionState(triageCandidate, null);
  if (!actions.length) return <span className="text-sm text-muted-foreground">Done</span>;
  const id = `triage-${candidate.name_key.replace(/[^a-z0-9]/g, "-")}`;
  return (
    <form action={action} className="flex flex-col gap-2">
      <input type="hidden" name="name_key" value={candidate.name_key} />
      {actions.includes("merge") ? (
        <label htmlFor={`${id}-entry`} className="flex items-center gap-2 text-sm">
          <span className="sr-only">Catalog entry ID</span>
          <Input
            id={`${id}-entry`}
            name="catalog_id"
            placeholder="Entry ID, to merge"
            defaultValue={candidate.guess ?? ""}
            pattern="[a-z][a-z0-9_]{1,47}"
            className="h-8 w-44 font-mono"
            autoComplete="off"
            spellCheck={false}
          />
        </label>
      ) : null}
      <div className="flex flex-wrap gap-1">
        {actions.map((a) => (
          <SubmitButton key={a} name="action" value={a} size="sm" variant={a === "merge" ? "default" : "outline"}>
            {TRIAGE_LABEL[a]}
          </SubmitButton>
        ))}
      </div>
      <FormMessage state={state} />
    </form>
  );
}
