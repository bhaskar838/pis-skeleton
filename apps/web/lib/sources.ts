/**
 * Sources (S-01, S-08, S-09; ADR-0039): what each channel is, the states of a source and of a run, and the steps a
 * received file went through, read from the run's counts and verdicts (never the file's content). An API source's
 * sync (P4-T9a) has its own steps and a line per stream, read from the run's counts and reason codes; a database's
 * (P5-T8a) is the same, with tables for streams. A paired computer's (P5-T8b, ADR-0164) asks the computer and hands
 * its answer over as files, as a drive's sync does; each file is then read in a run of its own. A database read there
 * (P5-T5b, ADR-0178) hands none over: its tables are read and recorded as those of a database DCS signs in to.
 */
import type { Source, SourceRun, SourceRunDetail, SourceRunStream, SourceSchedule, TableChoice } from "@dcs/api-client";

import { adapterLabel, bridgeReason, isDatabase, isFolder } from "./bridge";
import { checkReason, connectorLabel } from "./connectors";
import { databaseReason } from "./databases";
import { formatBytes, parserLabel, REASONS, type ReasonText, reasonText, type Tone } from "./ingest";

export const CHANNELS: Record<string, { label: string; how: string }> = {
  upload: { label: "Browser upload", how: "Files your team uploads in the upload centre." },
  email: { label: "E-mail", how: "Attachments sent to your e-mail-in address." },
  sftp: { label: "SFTP", how: "Files dropped on the SFTP server with a registered key." },
  concierge: { label: "Concierge", how: "Files DCS staff added on your behalf." },
  api: { label: "App connection", how: "Data read from another app's API." },
  database: { label: "Database", how: "Tables read from one of your databases." },
  bridge: { label: "DCS Bridge", how: "Data read on one of your computers, through the DCS Bridge installed there." },
  browser: { label: "Assisted browser", how: "Reports downloaded in an assisted browser session." },
};

/** Channels a source can be listed by in S-01: the file channels (Phase 1), app connections (P4-T9a), databases (P5-T8a),
 * paired computers (P5-T8b). */
export const FILE_CHANNELS = ["upload", "email", "sftp"] as const;
export const LISTED_CHANNELS = [...FILE_CHANNELS, "api", "database", "bridge"] as const;

/** Whether DCS reads this channel itself, on a schedule or when asked: an app's API, a database or a paired computer.
 * Files are sent to it. */
export function isSynced(channel: string): boolean {
  return channel === "api" || channel === "database" || channel === "bridge";
}

/** The tables chosen of a source that is a database, whether DCS signs in to it or a paired computer reads it;
 * undefined for any other. */
export function chosenTables(source: Pick<Source, "database" | "bridge">): TableChoice[] | undefined {
  return source.database?.tables ?? source.bridge?.tables ?? undefined;
}

/** A source's line under its name in S-01: its channel, then its files, its connector, or its software and computer. */
export function sourceSummary(source: Pick<Source, "channel" | "files" | "api" | "database" | "bridge">): string {
  const channel = sourceChannel(source.channel).label;
  if (source.bridge) {
    const { adapter, engine, machine } = source.bridge;
    return `${channel} · ${engine ? connectorLabel(engine) : adapterLabel(adapter)}${machine ? ` on ${machine.hostname}` : ", computer no longer paired"}`;
  }
  const connector = (source.api ?? source.database)?.connector;
  if (isSynced(source.channel)) return connector ? `${channel} · ${connectorLabel(connector)}` : channel;
  return `${channel} · ${source.files.toLocaleString("en-IN")} ${source.files === 1 ? "file" : "files"}`;
}

/** An interval in words: "15 minutes", "hour", "2 hours", "day" (after "every"). */
export function intervalText(minutes: number): string {
  if (minutes % 1440 === 0) return minutes === 1440 ? "day" : `${minutes / 1440} days`;
  if (minutes % 60 === 0) return minutes === 60 ? "hour" : `${minutes / 60} hours`;
  return `${minutes} minutes`;
}

/** A span in words: "15 minutes", "an hour", "2 hours", "a day". */
export function spanText(minutes: number): string {
  const every = intervalText(minutes);
  return every === "hour" ? "an hour" : every === "day" ? "a day" : every;
}

/** The intervals S-08 offers, as the API checks them: none shorter than the panel's shortest. */
export const SYNC_INTERVALS = [15, 30, 60, 120, 180, 360, 720, 1440] as const;

export function intervalChoices(minMinutes: number, current?: number | null): number[] {
  const offered: number[] = SYNC_INTERVALS.filter((m) => m >= minMinutes);
  if (current && !offered.includes(current)) offered.push(current);
  return offered.sort((a, b) => a - b);
}

/** The streams a connector's webhooks bring, in a sentence: "payments, refunds and orders". */
export function listText(names: string[]): string {
  const words = names.map((n) => n.replaceAll("_", " "));
  if (words.length <= 1) return words[0] ?? "";
  return `${words.slice(0, -1).join(", ")} and ${words[words.length - 1]}`;
}

/** A source's schedule in words: how often it syncs, and whether that is the default or its own. */
export function scheduleText(schedule: Pick<SourceSchedule, "kind" | "every_minutes" | "paused">): string {
  if (schedule.kind === "off" || !schedule.every_minutes) return "Only when someone syncs it";
  const every = `Every ${intervalText(schedule.every_minutes)}`;
  const which = schedule.kind === "default" ? " (the default)" : "";
  return schedule.paused ? `${every}${which}, paused` : `${every}${which}`;
}

export type FreshnessView = { label: string; tone: Tone; detail?: string };

/**
 * Whether a source's data is as fresh as its schedule promises (P4-T6a, ADR-0125): files are new when they arrive; an
 * app's or a database's is stale once its last sync that landed data is older than the SLO the API says.
 */
export function freshnessView(source: Pick<Source, "channel" | "freshness" | "schedule">): FreshnessView {
  if (!isSynced(source.channel)) return { label: "When files arrive", tone: "neutral" };
  const f = source.freshness;
  if (!f) return { label: "When synced", tone: "neutral" };
  const slo = f.slo_minutes ? `Stale after ${spanText(f.slo_minutes)} without a sync` : undefined;
  switch (f.state) {
    case "fresh":
      return { label: "Fresh", tone: "success", detail: slo };
    case "stale":
      return { label: "Stale", tone: "danger", detail: slo };
    case "unknown":
      return { label: "Not synced yet", tone: "neutral", detail: slo };
    default:
      return { label: source.schedule?.paused ? "Paused" : "Not scheduled", tone: "neutral" };
  }
}

export function sourceChannel(channel: string): { label: string; how: string } {
  return CHANNELS[channel] ?? { label: channel, how: "" };
}

export const SOURCE_STATUS: Record<string, { label: string; tone: Tone }> = {
  active: { label: "Active", tone: "success" },
  paused: { label: "Paused", tone: "warning" },
  error: { label: "Error", tone: "danger" },
  needs_reauth: { label: "Sign in again", tone: "danger" },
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

/** Whether a run of a synced source read a file its sync handed over (a drive's or a paired computer's), and so has a
 * file's steps, not a sync's. */
export function readsFile(run: Partial<Pick<SourceRun, "upload_id">>, channel: string): boolean {
  return !isSynced(channel) || Boolean(run.upload_id);
}

/** How the run started. A file's manual run is a retry, or a duplicate processed anyway; a synced source's, a sync now;
 * a webhook's, the records its app said changed (ADR-0127); a drive's or a paired computer's, a file its sync brought. */
export function triggerLabel(
  run: Pick<SourceRun, "trigger" | "retry_of"> & Partial<Pick<SourceRun, "upload_id">>,
  channel?: string,
): string {
  if (run.trigger === "manual" && channel && !readsFile(run, channel)) return "Synced now";
  if (run.trigger === "manual") return run.retry_of ? "Run again" : "Processed anyway";
  return (
    {
      upload: "Uploaded",
      email: "Sent by e-mail",
      sftp: "Sent by SFTP",
      concierge: "Added by DCS",
      schedule: "Scheduled",
      webhook: "Webhook",
      drive: "Fetched from the drive",
      bridge: "Read on your computer",
    }[run.trigger] ?? run.trigger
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

// ---------------------------------------------------------------- API sources (P4-T9a) and databases (P5-T8a)

/** Why a run stopped, in words: a synced source's reasons are the connector's codes, a file's (in capitals) the
 * parser's. A synced source has both when its syncs hand files over. `kind`: a paired computer's adapter, or a
 * database's connector, where it is known. */
export function runReason(code: string | null | undefined, channel: string, kind?: string | null): ReasonText | undefined {
  if (channel === "bridge") return bridgeReason(code, kind);
  if (!isSynced(channel) || (code && Object.prototype.hasOwnProperty.call(REASONS, code))) return reasonText(code);
  return channel === "database" ? databaseReason(code, kind) : checkReason(code);
}

export const STREAM_STATUS: Record<SourceRunStream["status"], { label: string; tone: Tone }> = {
  read: { label: "Read", tone: "success" },
  empty: { label: "Nothing new", tone: "neutral" },
  failed: { label: "Failed", tone: "danger" },
};

export function streamStatus(status: string): { label: string; tone: Tone } {
  return STREAM_STATUS[status as SourceRunStream["status"]] ?? { label: status, tone: "neutral" };
}

/** A stream's log lines by level, in words ("2 warnings · 1 error"); empty when it logged nothing worth a look. */
export function logText(logs: Record<string, number>): string {
  const words: [string, string, string][] = [
    ["error", "error", "errors"],
    ["warning", "warning", "warnings"],
  ];
  return words
    .filter(([level]) => (logs[level] ?? 0) > 0)
    .map(([level, one, many]) => plural(logs[level] ?? 0, one, many))
    .join(" · ");
}

export interface SyncTotals {
  streams: number;
  read: number;
  failed: number;
  records: number;
}

export function syncTotals(streams: SourceRunStream[]): SyncTotals {
  return {
    streams: streams.length,
    read: streams.filter((s) => s.status !== "failed").length,
    failed: streams.filter((s) => s.status === "failed").length,
    records: streams.reduce((n, s) => n + s.records, 0),
  };
}

export interface SyncStep {
  key: "queued" | "signed_in" | "answered" | "read" | "recorded" | "handed_over";
  label: string;
  state: StepState;
  note?: string;
}

const SYNC_LABELS: Record<SyncStep["key"], string> = {
  queued: "Sync asked for",
  signed_in: "Signed in to the app",
  answered: "Asked the computer",
  read: "Data read and stored",
  recorded: "Datasets recorded",
  handed_over: "Handed over to be read",
};

/** The steps of each way to sync: a drive's and a paired computer's end by handing files over (ADR-0147, ADR-0160),
 * but for a database's there (ADR-0178). */
const SYNC_STEPS = {
  data: ["queued", "signed_in", "read", "recorded"],
  files: ["queued", "signed_in", "read", "handed_over"],
  bridge: ["queued", "answered", "read", "handed_over"],
  office: ["queued", "answered", "read", "recorded"],
} as const satisfies Record<string, readonly SyncStep["key"][]>;

/** Whether a run read a database's tables, and so speaks of tables and rows: DCS's own sync of one, or a paired
 * computer's. */
export function readTables(d: Pick<SourceRunDetail, "channel" | "bridge">): boolean {
  return d.channel === "database" || isDatabase(d.bridge?.adapter);
}

/** What a sync reads one by one: an app's streams, a database's tables. */
export function partWords(d: Pick<SourceRunDetail, "channel" | "bridge">): { one: string; many: string } {
  return readTables(d) ? { one: "table", many: "tables" } : { one: "stream", many: "streams" };
}

/** What a folder's sync left where it is, and why, in the order people ask (S-09, ADR-0168). Only what is so. */
export function leftInFolder(said: SourceRunDetail["bridge"]): string[] {
  const { seen_before: known, still_changing: open, too_large: large } = said ?? {};
  return [
    known ? `${plural(known, "file", "files")} DCS had already` : "",
    open ? `${plural(open, "file", "files")} still being written: the next sync takes ${open === 1 ? "it" : "them"}` : "",
    large ? `${plural(large, "file", "files")} larger than DCS takes` : "",
  ].filter(Boolean);
}

/** What a sync read, for its step: a computer's answer in bytes, a drive's files, an app's or a database's records. */
function readNote(d: SourceRunDetail, totals: SyncTotals): string | undefined {
  const tables = readTables(d);
  if (d.channel === "bridge" && !tables) return d.size ? `${formatBytes(d.size)} received` : undefined;
  if (totals.streams === 0) return undefined;
  if (d.files !== null) return `${plural(d.files, "changed file", "changed files")} fetched`;
  const part = partWords(d);
  const count = tables ? plural(totals.records, "row", "rows") : plural(totals.records, "record", "records");
  return `${plural(totals.read, part.one, part.many)} of ${totals.streams} · ${count}`;
}

/**
 * S-09's timeline for a sync. One that got no stream read stopped at signing in, or at asking the computer (the check
 * failed, or it never began); one with streams read and no batch stopped before recording. A partial sync recorded
 * what it read. A sync that hands files over ends there: what is in them is read in runs of their own.
 */
export function syncSteps(d: SourceRunDetail, connector?: string): SyncStep[] {
  const streams = d.streams ?? [];
  const totals = syncTotals(streams);
  const finished = isRunFinished(d.status);
  const database = readTables(d);
  const bridge = d.channel === "bridge";
  const adapter = d.bridge?.adapter;
  const files = d.files ?? 0;
  const done: Record<SyncStep["key"], boolean> = {
    queued: true,
    signed_in: streams.length > 0 || Boolean(d.batch_id),
    answered: streams.length > 0 || Boolean(d.size),
    read: totals.read > 0 || Boolean(d.batch_id),
    recorded: Boolean(d.batch_id),
    handed_over: files > 0,
  };
  const notes: Partial<Record<SyncStep["key"], string>> = {
    signed_in: done.signed_in ? undefined : runReason(d.reason, d.channel, adapter ?? connector)?.title,
    answered: done.answered
      ? undefined
      : finished
        ? runReason(d.reason, d.channel, adapter)?.title
        : isFolder(adapter) || isDatabase(adapter)
          ? "It answers once it is on and connected"
          : "A scheduled sync waits for a computer that is off, or for Tally to be opened, until the next night",
    handed_over: files > 0 ? `${plural(files, "file", "files")}, each read in a run of its own` : undefined,
    read: readNote(d, totals),
    recorded: d.batch_id
      ? `${database ? plural(d.datasets ?? 0, "dataset", "datasets") : plural(d.datasets ?? 0, "table", "tables")} · ready in Data Studio`
      : undefined,
  };
  const keys: readonly SyncStep["key"][] = SYNC_STEPS[bridge ? (database ? "office" : "bridge") : d.files !== null ? "files" : "data"];
  let reached = false;
  return keys.map((key) => {
    const label = database && key === "signed_in" ? "Signed in to the database" : SYNC_LABELS[key];
    const step: SyncStep = { key, label, state: "done", note: notes[key] };
    if (done[key] && !reached) return step;
    if (reached) {
      step.state = finished ? "skipped" : "pending";
      return step;
    }
    reached = true;
    if (!finished) step.state = "current";
    else if (d.status === "cancelled") step.state = "skipped";
    else if (d.status === "succeeded" || d.status === "partial") {
      step.state = "skipped"; // finished well without this step: nothing new came, so nothing was recorded
      step.note = keys.includes("handed_over") ? "Nothing changed since the last sync" : "Nothing new to record";
    } else step.state = "failed";
    return step;
  });
}

