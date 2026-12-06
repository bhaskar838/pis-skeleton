"use client";

/**
 * O-04 consent (ADR-0038): the data processing agreement, the AI mode and how long originals are kept. Owners accept;
 * everyone else sees what was agreed. Saving the same choices again changes nothing.
 */
import type { Consent, LlmMode } from "@dcs/api-client";
import { Badge, Card, CardContent, CardDescription, CardHeader, CardTitle, Notice, formatDateTime } from "@dcs/ui";
import { useActionState } from "react";

import type { ActionState } from "@/app/actions";
import { FormMessage, SubmitButton } from "@/components/submit-button";

export const LLM_MODES: { value: LlmMode; title: string; help: string }[] = [
  {
    value: "masked",
    title: "Masked samples (recommended)",
    help: "AI may help map your data, but only sees a few sample values with names, numbers and IDs replaced. It never sees whole files.",
  },
  {
    value: "self_hosted_only",
    title: "Only AI that DCS runs itself",
    help: "No outside AI provider sees anything. Some AI help may be unavailable until DCS runs those models itself.",
  },
  {
    value: "off",
    title: "No AI",
    help: "Mapping uses rules and your team's decisions only. Everything still works; setting up takes longer.",
  },
];

export const RETENTION: { value: "keep" | "90" | "365"; title: string }[] = [
  { value: "keep", title: "Until we delete them" },
  { value: "90", title: "90 days after they are processed" },
  { value: "365", title: "1 year after they are processed" },
];

export function retentionValue(days: number | null | undefined): "keep" | "90" | "365" {
  return days === 90 ? "90" : days === 365 ? "365" : "keep";
}

export function llmTitle(mode: LlmMode): string {
  return LLM_MODES.find((m) => m.value === mode)?.title ?? mode;
}

export interface ConsentFormProps {
  consent: Consent;
  orgName: string;
  canEdit: boolean;
  action: (state: ActionState | null, form: FormData) => Promise<ActionState>;
  /** Onboarding: where to go after accepting. */
  next?: string;
}

export function ConsentForm({ consent, orgName, canEdit, action, next }: ConsentFormProps) {
  const [state, formAction] = useActionState(action, null);
  const { dpa } = consent;
  const accepted = consent.records.find((r) => r.purpose === "data_processing");
  const newVersion = consent.accepted && consent.needs_review;

  return (
    <form action={formAction} className="flex flex-col gap-4">
      <input type="hidden" name="dpa_version" value={dpa.version} />
      {next ? <input type="hidden" name="next" value={next} /> : null}

      <Card>
        <CardHeader>
          <div className="flex flex-wrap items-center gap-2">
            <CardTitle>Data processing agreement</CardTitle>
            <Badge tone={consent.accepted && !newVersion ? "success" : "warning"}>
              {consent.accepted ? (newVersion ? "New version to review" : "Accepted") : "Not accepted yet"}
            </Badge>
          </div>
          <CardDescription>
            How DCS processes the data you send on your behalf: what it is used for, where it is stored, who else
            handles it (sub-processors) and what happens when you leave. Version {dpa.version}.
          </CardDescription>
        </CardHeader>
        <CardContent className="flex flex-col gap-3 text-sm">
          {dpa.url ? (
            <a href={dpa.url} target="_blank" rel="noreferrer" className="w-fit text-primary hover:underline">
              Read the agreement (opens in a new tab)
            </a>
          ) : (
            <p className="text-muted-foreground">The agreement&apos;s text is not published yet; ask DCS for a copy.</p>
          )}
          {accepted ? (
            <p className="text-muted-foreground" data-testid="accepted-by">
              Version {accepted.version} accepted {accepted.granted_by_email ? `by ${accepted.granted_by_email} ` : ""}on{" "}
              {formatDateTime(accepted.granted_at)}.
            </p>
          ) : null}
          {newVersion ? (
            <Notice tone="warning">
              Version {dpa.version} replaces the version {consent.accepted_version} you accepted. Files keep flowing under
              the version you accepted until an owner accepts the new one.
            </Notice>
          ) : null}
          {!consent.accepted ? (
            <Notice tone="warning">No files can be sent until an owner accepts the agreement.</Notice>
          ) : null}
        </CardContent>
      </Card>

      <fieldset disabled={!canEdit} className="contents">
        <Card>
          <CardHeader>
            <CardTitle>AI processing</CardTitle>
            <CardDescription>When DCS maps your data to its business model, may AI help?</CardDescription>
          </CardHeader>
          <CardContent className="flex flex-col gap-3">
            {LLM_MODES.map((m) => (
              <label key={m.value} className="flex items-start gap-3 text-sm">
                <input type="radio" name="llm_mode" value={m.value} defaultChecked={consent.llm_mode === m.value} className="mt-1" />
                <span>
                  <span className="font-medium">{m.title}</span>
                  <span className="block text-muted-foreground">{m.help}</span>
                </span>
              </label>
            ))}
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle>Keeping your original files</CardTitle>
            <CardDescription>How long should we keep the files you send after we have read them?</CardDescription>
          </CardHeader>
          <CardContent className="flex flex-col gap-3">
            {RETENTION.map((r) => (
              <label key={r.value} className="flex items-center gap-3 text-sm">
                <input
                  type="radio"
                  name="retention"
                  value={r.value}
                  defaultChecked={retentionValue(consent.retention_landing_days) === r.value}
                />
                {r.title}
              </label>
            ))}
            <p className="text-xs text-muted-foreground">
              Nothing is deleted automatically yet: clean-up arrives in a later release and will follow this choice.
              Originals are always kept for at least {consent.raw_lock_days} days, locked so that nobody, including
              DCS, can change or delete them.
            </p>
          </CardContent>
        </Card>

        {canEdit ? (
          <Card>
            <CardContent className="flex flex-col gap-4 pt-5">
              <label className="flex items-start gap-3 text-sm">
                <input type="checkbox" name="accept_dpa" required defaultChecked={consent.accepted && !newVersion} className="mt-1" />
                <span>
                  I accept the data processing agreement (version {dpa.version}) on behalf of <strong>{orgName}</strong>.
                </span>
              </label>
              <div className="flex items-center justify-end gap-3">
                <FormMessage state={state} />
                <SubmitButton>{next ? "Accept and continue" : "Save"}</SubmitButton>
              </div>
            </CardContent>
          </Card>
        ) : (
          <Notice>Only an owner of {orgName} can accept the agreement or change these choices.</Notice>
        )}
      </fieldset>
    </form>
  );
}
