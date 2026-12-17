/**
 * Tool runs as T-05 shows them (P3-T8a2, ADR-0090): a run's status and reason code in words, and what can be done.
 * The reason codes are the tool runner's (ADR-0088, `tool_runner/plan.py`); a tool's own words (its progress and
 * result messages) are shown as text beside them, never instead of them.
 */
import type { Tone } from "./mapping";

export const TOOL_ID = /^[a-z][a-z0-9_]{0,31}(\.[a-z][a-z0-9_]{0,31}){1,3}$/;
export const RUN_ID = /^run_[0-9a-f]{32}$/;
/** A kept file's key: an ID inside an InsightResult, as data-api's route takes it. */
export const ARTIFACT_KEY = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/;

export type RunStatus = "queued" | "running" | "succeeded" | "needs_data" | "invalid_params" | "failed" | "timed_out";

const STATUS: Record<RunStatus, { label: string; tone: Tone }> = {
  queued: { label: "Queued", tone: "neutral" },
  running: { label: "Running", tone: "warning" },
  succeeded: { label: "Succeeded", tone: "success" },
  needs_data: { label: "Needs more data", tone: "warning" },
  invalid_params: { label: "Invalid parameters", tone: "danger" },
  failed: { label: "Failed", tone: "danger" },
  timed_out: { label: "Timed out", tone: "danger" },
};

export function statusView(status: string): { label: string; tone: Tone } {
  return STATUS[status as RunStatus] ?? { label: status, tone: "neutral" };
}

/** A run that is not over yet: the page follows it. */
export function isActive(status: string): boolean {
  return status === "queued" || status === "running";
}

const REASONS: Record<string, string> = {
  tool_error: "The tool stopped with an error of its own. It was tried again where that might help.",
  timeout: "The tool ran longer than its time limit and was stopped.",
  out_of_memory: "The tool needed more memory than it may use and was stopped.",
  invalid_params: "The parameters do not fit what the tool accepts.",
  invalid_manifest: "This tool version describes itself in a way the platform cannot run.",
  compute_above_cap: "This tool version asks for more computing than the platform allows one run.",
  no_result: "The tool ended without writing a result.",
  invalid_result: "The tool's result does not keep to the insight format, so nothing of it was kept.",
  output_unreadable: "The tool's output could not be read.",
  sandbox_error: "The run's sandbox failed. It was tried again.",
  sandbox_lost: "The run's sandbox was lost while the tool ran. It was tried again.",
  sandbox_refused: "The sandbox refused to start this run.",
  sandbox_unavailable: "No sandbox was available to run the tool, after several tries.",
  entitlement_not_activated: "The tool is not in your organisation's toolkit, so it did not run.",
  entitlement_paused: "The tool is paused in your organisation's toolkit, so it did not run.",
  entitlement_outside_pin: "Your toolkit runs another version of this tool, so this one did not run.",
  entitlement_minutes_spent: "Your organisation's tools have used this month's sandbox minutes, so this run did not start.",
};

/** What a reason code means, for a person; an unknown code is shown as it is. */
export function reasonText(code: string | null | undefined): string | null {
  if (!code) return null;
  return REASONS[code] ?? `The run ended with the reason “${code}”.`;
}

const TRIGGERS: Record<string, string> = {
  manual: "started by hand",
  schedule: "on its schedule",
  event: "by an event",
  contract_test: "as a contract test",
};

export function triggerText(trigger: string): string {
  return TRIGGERS[trigger] ?? trigger;
}

export function durationText(seconds: number | null | undefined): string | null {
  if (seconds === null || seconds === undefined) return null;
  if (seconds < 60) return `${seconds < 10 ? seconds.toFixed(1) : Math.round(seconds)} s`;
  const minutes = Math.floor(seconds / 60);
  return `${minutes} min ${Math.round(seconds - minutes * 60)} s`;
}

/** A run's parameters as label and text pairs, in the order the tool's caller gave them. */
export function paramRows(params: Record<string, unknown>): [string, string][] {
  return Object.entries(params).map(([key, value]) => [key, typeof value === "string" ? value : JSON.stringify(value)]);
}

/** The page of one run. */
export function runHref(toolId: string, runId: string): string {
  return `/toolkit/tools/${toolId}/runs/${runId}`;
}

/** How long T-05 waits for a run it was sent to: the tool runner records a run moments after the API accepts it. */
export const STARTING_MS = 2 * 60_000;

/** T-05 for a run just asked for: `requested` (when, in ms) lets the page wait for the runner to record it. */
export function requestedRunHref(toolId: string, runId: string, at: number = Date.now()): string {
  return `${runHref(toolId, runId)}?requested=${at}`;
}

/** Whether a run asked for at `requested` (the query's value) may still be on its way to the runner. */
export function stillStarting(requested: unknown, now: number = Date.now()): boolean {
  if (typeof requested !== "string" || !/^\d{1,15}$/.test(requested)) return false;
  const at = Number(requested);
  return at <= now + 5_000 && now - at < STARTING_MS;
}

/** Where the browser downloads one of a run's stored files: this app's route, which streams it from data-api. */
export function downloadHref(runId: string, key: string): string {
  return `/api/tool-runs/${runId}/files/${encodeURIComponent(key)}`;
}

export type LogLevel = "debug" | "info" | "warning" | "error";

const LEVELS: Record<LogLevel, Tone> = { debug: "neutral", info: "neutral", warning: "warning", error: "danger" };

/** A log line's level as a badge's tone; a level this release does not know is shown as it is, neutral. */
export function levelTone(level: string): Tone {
  return LEVELS[level as LogLevel] ?? "neutral";
}

const CLOCK = new Intl.DateTimeFormat("en-GB", {
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hourCycle: "h23",
  timeZone: "UTC",
});

/** When a log line was written, to the second, in UTC (the column says so). */
export function logTime(iso: string): string {
  const at = new Date(iso);
  return Number.isNaN(at.getTime()) ? "—" : CLOCK.format(at);
}
