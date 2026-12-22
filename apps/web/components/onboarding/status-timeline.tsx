/** O-05's timeline (P4-T9d, ADR-0146): each stage with its state in words and a link to where it is done. */
import { Badge } from "@dcs/ui";
import Link from "next/link";

import type { Stage, StageState } from "@/lib/onboarding";

const STATE: Record<StageState, { label: string; tone: "success" | "primary" | "warning" | "neutral" }> = {
  done: { label: "Done", tone: "success" },
  active: { label: "In progress", tone: "primary" },
  needs_you: { label: "Needs you", tone: "warning" },
  waiting: { label: "Not yet", tone: "neutral" },
  hidden: { label: "Hidden", tone: "neutral" },
};

export function StatusTimeline({ stages }: { stages: Stage[] }) {
  return (
    <ol aria-label="Onboarding progress" className="flex flex-col">
      {stages.map((stage, i) => {
        const state = STATE[stage.state];
        return (
          <li key={stage.key} aria-label={stage.label} className="relative flex gap-4 pb-6 last:pb-0">
            {i < stages.length - 1 ? (
              <span aria-hidden className="absolute left-3 top-7 h-[calc(100%-1.75rem)] w-px bg-border" />
            ) : null}
            <span
              aria-hidden
              className={
                "relative flex h-6 w-6 shrink-0 items-center justify-center rounded-full text-xs " +
                (stage.state === "done"
                  ? "bg-primary text-primary-foreground"
                  : stage.state === "needs_you"
                    ? "bg-muted text-warning"
                    : "border text-muted-foreground")
              }
            >
              {i + 1}
            </span>
            <div className="flex min-w-0 flex-1 flex-col gap-1">
              <div className="flex flex-wrap items-center gap-2">
                <span className="font-medium">{stage.label}</span>
                <Badge tone={state.tone}>{state.label}</Badge>
              </div>
              <p className="text-sm text-muted-foreground">
                {stage.href && stage.state !== "hidden" ? (
                  <Link href={stage.href} className="text-primary underline-offset-4 hover:underline">
                    {stage.detail}
                  </Link>
                ) : (
                  stage.detail
                )}
              </p>
            </div>
          </li>
        );
      })}
    </ol>
  );
}
