"use client";

import { Field, Input } from "@dcs/ui";
import { useActionState } from "react";

import { changeToolVersion, importToolVersion, retireToolForGood } from "@/app/actions";
import { FormMessage, SubmitButton } from "@/components/form-bits";
import type { VersionAction } from "@/lib/tools";

/** M-09: import a version by repository and digest, never a tag (ADR-0085). */
export function ImportForm() {
  const [state, action] = useActionState(importToolVersion, null);
  return (
    <form action={action} className="flex flex-col gap-3">
      <Field label="Repository" htmlFor="import-repository" hint="In this deployment's registry, e.g. tools/ref.echo.">
        <Input id="import-repository" name="repository" required maxLength={255} autoComplete="off" spellCheck={false} />
      </Field>
      <Field label="Digest" htmlFor="import-digest" hint="sha256: and 64 hex digits, as make tools prints it. A tag can move, so it is not accepted.">
        <Input id="import-digest" name="digest" required pattern="sha256:[0-9a-f]{64}" autoComplete="off" spellCheck={false} className="font-mono" />
      </Field>
      <FormMessage state={state} />
      <SubmitButton>Import</SubmitButton>
    </form>
  );
}

const LABEL: Record<VersionAction, string> = { publish: "Publish", test: "Test again", retire: "Retire" };
const HINT: Record<VersionAction, string> = {
  publish: "Every organisation it suits is offered it, activates it and runs it.",
  test: "Runs the contract test in the sandbox again; the new report replaces this one.",
  retire: "It never runs again and is never offered. This cannot be undone.",
};

function VersionActionForm({ toolId, version, kind }: { toolId: string; version: string; kind: VersionAction }) {
  const [state, action] = useActionState(changeToolVersion, null);
  const id = `${kind}-${version}`;
  return (
    <form action={action} className="flex flex-col gap-2 rounded-md border border-border p-3">
      <input type="hidden" name="tool_id" value={toolId} />
      <input type="hidden" name="version" value={version} />
      <input type="hidden" name="action" value={kind} />
      <p className="text-sm text-muted-foreground">{HINT[kind]}</p>
      {kind === "retire" ? (
        <label htmlFor={id} className="flex items-center gap-2 text-sm">
          <input id={id} type="checkbox" name="confirm" value="yes" required />
          Retire {version} for good
        </label>
      ) : null}
      <FormMessage state={state} />
      <SubmitButton variant={kind === "retire" ? "destructive" : kind === "publish" ? "default" : "outline"} size="sm">
        {LABEL[kind]}
      </SubmitButton>
    </form>
  );
}

/** M-09: what staff may do with one version, as `versionActions` says; the API decides again. */
export function VersionActions({ toolId, version, actions }: { toolId: string; version: string; actions: VersionAction[] }) {
  if (!actions.length) return null;
  return (
    <div className="flex flex-col gap-3">
      {actions.map((kind) => (
        <VersionActionForm key={kind} toolId={toolId} version={version} kind={kind} />
      ))}
    </div>
  );
}

/** M-09: retire a whole tool and every version that could run (ADR-0110 §4): its ID typed to confirm. */
export function RetireToolForm({ toolId }: { toolId: string }) {
  const [state, action] = useActionState(retireToolForGood, null);
  return (
    <form action={action} className="flex flex-col gap-3">
      <input type="hidden" name="tool_id" value={toolId} />
      <Field label="Type the tool's ID to confirm" htmlFor="retire-tool-confirm" hint="Every imported and published version is retired too, and the tool takes no new versions. This cannot be undone.">
        <Input id="retire-tool-confirm" name="confirm" required autoComplete="off" spellCheck={false} className="font-mono" />
      </Field>
      <FormMessage state={state} />
      <SubmitButton variant="destructive">Retire the tool</SubmitButton>
    </form>
  );
}
