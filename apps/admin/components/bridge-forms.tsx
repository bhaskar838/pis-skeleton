"use client";

import { Field, Input } from "@dcs/ui";
import { useActionState, useId } from "react";

import { changeRollout, importRelease, revokeComputer } from "@/app/actions";
import { FormMessage, SubmitButton } from "@/components/form-bits";
import { REASONS, type Release, ROLLOUT, type RolloutAction, rolloutActions } from "@/lib/bridge";

/** M-06: take a release that `scripts/bridge_release.py` made and signed (ADR-0169). It is offered to no one yet. */
export function ImportReleaseForm() {
  const [state, action] = useActionState(importRelease, null);
  return (
    <form action={action} className="flex flex-col gap-3">
      <Field label="release.json" htmlFor="release-file" hint="As scripts/bridge_release.py writes it. Its programs are uploaded to the downloads address apart.">
        <Input id="release-file" name="file" type="file" accept=".json,application/json" required className="py-1.5" />
      </Field>
      <FormMessage state={state} />
      <SubmitButton>Take the release</SubmitButton>
    </form>
  );
}

function StatusForm({ version, kind }: { version: string; kind: RolloutAction }) {
  const [state, action] = useActionState(changeRollout, null);
  const id = useId();
  const withdraw = kind === "withdraw";
  return (
    <form action={action} className="flex flex-col gap-2" aria-label={`${ROLLOUT[kind].label} ${version}`}>
      <input type="hidden" name="version" value={version} />
      <input type="hidden" name="action" value={kind} />
      <p className="text-sm text-muted-foreground">{ROLLOUT[kind].hint}</p>
      {withdraw ? (
        <label htmlFor={id} className="flex items-center gap-2 text-sm">
          <input id={id} type="checkbox" name="confirm" value="yes" required />
          Withdraw {version} for good
        </label>
      ) : null}
      <FormMessage state={state} />
      <SubmitButton size="sm" variant={withdraw ? "destructive" : "outline"} className="self-start">
        {ROLLOUT[kind].label}
      </SubmitButton>
    </form>
  );
}

/** M-06: how far a release is rolled out. A withdrawn one offers nothing more. */
export function RolloutForms({ release }: { release: Release }) {
  const [state, action] = useActionState(changeRollout, null);
  const id = useId();
  const actions = rolloutActions(release.status);
  if (!actions.length) return null;
  return (
    <div className="mt-3 grid gap-4 border-t border-border pt-3 md:grid-cols-3">
      <form action={action} className="flex flex-col gap-2" aria-label={`Roll out ${release.version}`}>
        <input type="hidden" name="version" value={release.version} />
        <input type="hidden" name="action" value="percent" />
        <Field label="Offered to (%)" htmlFor={id} hint="Of all paired computers. A higher figure adds computers; the first ones stay.">
          <Input key={release.rollout_percent} id={id} name="percent" type="number" min={0} max={100} step={1} required defaultValue={release.rollout_percent} className="w-24" />
        </Field>
        <FormMessage state={state} />
        <SubmitButton size="sm" className="self-start">
          Save
        </SubmitButton>
      </form>
      {actions.map((kind) => (
        <StatusForm key={kind} version={release.version} kind={kind} />
      ))}
    </div>
  );
}

/** M-06: end a computer's pairing, for a reason its organisation is told (ADR-0170). */
export function RevokeForm({ agentId, orgName, back }: { agentId: string; orgName: string; back: string }) {
  const [state, action] = useActionState(revokeComputer, null);
  const id = useId();
  return (
    <details className="max-w-64">
      <summary className="cursor-pointer text-sm text-primary hover:underline">End pairing</summary>
      <form action={action} className="mt-2 flex flex-col gap-2" aria-label={`End a pairing of ${orgName}`}>
        <input type="hidden" name="agent_id" value={agentId} />
        <input type="hidden" name="back" value={back} />
        <p className="text-sm text-muted-foreground">It is disconnected at once and its sources stop. {orgName} is told why, and pairs it again with a new code.</p>
        <label htmlFor={`${id}-reason`} className="text-sm">
          Reason
        </label>
        <select id={`${id}-reason`} name="reason" required defaultValue="" className="h-9 rounded-md border border-border bg-background px-2 text-sm">
          <option value="" disabled>
            Choose one
          </option>
          {Object.entries(REASONS).map(([value, label]) => (
            <option key={value} value={value}>
              {label}
            </option>
          ))}
        </select>
        <FormMessage state={state} />
        <SubmitButton size="sm" variant="destructive" className="self-start">
          End pairing
        </SubmitButton>
      </form>
    </details>
  );
}
