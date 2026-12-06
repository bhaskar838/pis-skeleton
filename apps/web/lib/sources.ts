/**
 * Sources (S-01, S-08, S-09; ADR-0039): what each channel is, the states of a source and of a run, and the steps a
 * received file went through, read from the run's counts and verdicts (never the file's content).
 */
import type { SourceRun, SourceRunDetail } from "@dcs/api-client";

import { formatBytes, parserLabel, reasonText, type Tone } from "./ingest";

export const CHANNELS: Record<string, { label: string; how: string }> = {
  upload: { label: "Browser upload", how: "Files your team uploads in the upload centre." },
  email: { label: "E-mail", how: "Attachments sent to your e-mail-in address." },
  sftp: { label: "SFTP", how: "Files dropped on the SFTP server with a registered key." },
  concierge: { label: "Concierge", how: "Files DCS staff added on your behalf." },
  api: { label: "App connection", how: "Data read from another app's API." },
  database: { label: "Database", how: "Tables read from one of your databases." },
  bridge: { label: "Bridge agent", how: "Data the bridge agent reads on your computers." },
  browser: { label: "Assisted browser", how: "Reports downloaded in an assisted browser session." },
};

/** Channels a source can be listed by in S-01 (Phase 1 sources are file channels). */
export const FILE_CHANNELS = ["upload", "email", "sftp"] as const;

export function sourceChannel(channel: string): { label: string; how: string } {
  return CHANNELS[channel] ?? { label: channel, how: "" };
}

export const SOURCE_STATUS: Record<string, { label: string; tone: Tone }> = {
  active: { label: "Active", tone: "success" },
  paused: { label: "Paused", tone: "warning" },
  error: { label: "Error", tone: "danger" },
};

export function sourceStatus(status: string): { label: string; tone: Tone } {
  return SOURCE_STATUS[status] ?? { label: status, tone: "neutral" };
}

export const RUN_STATUS: Record<string, { label: string; tone: Tone }> = {
  queued: { label: "Waiting", tone: "neutral" },
  running: { label: "Processing", tone: "primary" },
  succeeded: { label: "Done", tone: "success" },
  partial: { label: "Partly done", tone: "warning" },
  failed: { label: "Failed", tone: "danger" },
  quarantined: { label: "Needs attention", tone: "warning" },
  cancelled: { label: "Cancelled", tone: "neutral" },
};

export function runStatus(run: Pick<SourceRun, "status" | "outcome">): { label: string; tone: Tone } {
  if (run.status === "succeeded" && run.outcome === "duplicate") return { label: "Already received", tone: "neutral" };
  return RUN_STATUS[run.status] ?? { label: run.status, tone: "neutral" };
}

export function isRunFinished(status: string): boolean {
  return status !== "queued" && status !== "running";
}

/** How the run started. A manual run is a retry, or a duplicate processed anyway. */
export function triggerLabel(run: Pick<SourceRun, "trigger" | "retry_of">): string {
  if (run.trigger === "manual") return run.retry_of ? "Run again" : "Processed anyway";
  return (
    { upload: "Uploaded", email: "Sent by e-mail", sftp: "Sent by SFTP", concierge: "Added by DCS", schedule: "Scheduled" }[
      run.trigger
    ] ?? run.trigger
  );
}

export type StepState = "done" | "failed" | "current" | "pending" | "skipped";

export interface RunStep {
  key: "received" | "stored" | "scanned" | "recognised" | "read" | "recorded";
  label: string;
  state: StepState;
  note?: string;
}

const STEP_LABELS: Record<RunStep["key"], string> = {
  received: "Received",
  stored: "Original stored and locked",
  scanned: "Checked for viruses",
  recognised: "Format recognised",
  read: "Tables read",
  recorded: "Datasets recorded",
};

function plural(n: number, one: string, many: string): string {
  return `${n.toLocaleString("en-IN")} ${n === 1 ? one : many}`;
}

/**
 * S-09 timeline. A finished run's steps are done up to where it stopped; that step failed and the rest were skipped.
 * A running one is at its first step without a result.
 */
export function runSteps(d: SourceRunDetail): RunStep[] {
  const duplicate = d.outcome === "duplicate";
  const done: Record<RunStep["key"], boolean> = {
    received: true,
    stored: Boolean(d.sha256) || duplicate,
    scanned: d.scan_verdict === "clean",
    recognised: Boolean(d.format),
    read: Boolean(d.parser) && (Boolean(d.batch_id) || d.status === "succeeded"),
    recorded: Boolean(d.batch_id),
  };
  const notes: Partial<Record<RunStep["key"], string>> = {
    received: d.filename ? `${d.filename}${d.size !== null ? ` · ${formatBytes(d.size)}` : ""}` : undefined,
    stored: duplicate ? "Same content as a file received before: not read again" : undefined,
    scanned: d.malware ? `Found: ${d.malware}` : d.scan_verdict === "clean" ? "No viruses found" : undefined,
    recognised: d.format ? [d.format, ...d.flags].join(" · ") : undefined,
    read:
      d.parser && d.datasets !== null
        ? `${parserLabel(d.parser)} · ${plural(d.datasets, "table", "tables")} · ${plural(d.rows ?? 0, "row", "rows")}`
        : d.parser
          ? parserLabel(d.parser)
          : undefined,
    recorded: d.batch_id ? "Ready in Data Studio" : undefined,
  };
  const keys = Object.keys(STEP_LABELS) as RunStep["key"][];
  if (d.status === "succeeded" && !duplicate) {
    return keys.map((key) => ({ key, label: STEP_LABELS[key], state: "done", note: notes[key] }));
  }
  const finished = isRunFinished(d.status);
  const stopped = d.status === "failed" || d.status === "quarantined" || d.status === "cancelled";
  let reached = false; // past the step where the run stopped (or is now)
  return keys.map((key) => {
    const step: RunStep = { key, label: STEP_LABELS[key], state: "done", note: notes[key] };
    if (duplicate) {
      if (key !== "received" && key !== "stored") step.state = "skipped";
      return step;
    }
    if (done[key] && !reached) return step;
    if (reached) {
      step.state = finished ? "skipped" : "pending";
      return step;
    }
    reached = true;
    if (!finished) step.state = "current";
    else if (stopped) {
      step.state = "failed";
      step.note = [reasonText(d.reason)?.title, notes[key]].filter(Boolean).join(" · ") || undefined;
    } else step.state = "done";
    return step;
  });
}
