/**
 * M-08 concierge queue (ADR-0078): how cases read. A case's facts are IDs, counts, formats, CBM names and reason
 * codes written by DCS code; never values or file names.
 */
import type { Schemas } from "@dcs/api-client";

type Row = Schemas["CaseRow"];
type Event = Schemas["CaseEvent"];
type Tone = "neutral" | "primary" | "success" | "warning" | "danger";

export const OPEN_STATUSES = ["open", "in_progress", "waiting_tenant"] as const;
export const STATUSES = [...OPEN_STATUSES, "resolved", "closed"] as const;

export const STATUS_LABEL: Record<string, string> = {
  open: "Open",
  in_progress: "In progress",
  waiting_tenant: "Waiting for the customer",
  resolved: "Resolved",
  closed: "Closed",
};

export const STATUS_TONE: Record<string, Tone> = {
  open: "warning",
  in_progress: "primary",
  waiting_tenant: "neutral",
  resolved: "success",
  closed: "neutral",
};

export const KIND_LABEL: Record<string, string> = {
  mapping_help: "Mapping help",
  unsupported_format: "Unsupported format",
  database_too_large: "Database too large",
};

export const REASON_LABEL: Record<string, string> = {
  wrong_entity: "Wrong kind of record",
  fields: "Fields missing or wrong",
  dry_run: "Dry run fails",
  other: "Something else",
};

const REVIEW_LABEL: Record<string, string> = {
  not_auto_acceptable: "below the auto-accept threshold",
  edited: "edited by a person",
  dry_run_failed: "dry run failed",
  dry_run_missing: "dry run did not finish",
  live_version: "another version is live",
  dataset_unmapped: "nothing could be proposed",
};

/** The list's tabs: the active cases, each status, and every case. */
export const TABS: [string, string][] = [["active", "Active"], ...STATUSES.map((s): [string, string] => [s, STATUS_LABEL[s] ?? s]), ["all", "All"]];

export function tabOf(param: string | undefined): string {
  return TABS.some(([t]) => t === param) ? (param as string) : "active";
}

export function tabCount(byStatus: Record<string, number>, tab: string): number {
  const of = (statuses: readonly string[]) => statuses.reduce((n, s) => n + (byStatus[s] ?? 0), 0);
  if (tab === "active") return of(OPEN_STATUSES);
  if (tab === "all") return of(STATUSES);
  return byStatus[tab] ?? 0;
}

export function isFinal(status: string): boolean {
  return !(OPEN_STATUSES as readonly string[]).includes(status);
}

export function kindLabel(kind: string): string {
  return KIND_LABEL[kind] ?? kind.replaceAll("_", " ");
}

const num = (v: unknown): number | null => (typeof v === "number" && Number.isFinite(v) ? v : null);
const str = (v: unknown): string | null => (typeof v === "string" && v ? v : null);
const list = (v: unknown): string[] => (Array.isArray(v) ? v.filter((x): x is string => typeof x === "string") : []);

/** One line about a case, from its facts. */
export function summary(row: Pick<Row, "kind" | "facts">): string {
  const f = row.facts;
  if (row.kind === "mapping_help") {
    const reason = REASON_LABEL[str(f.reason) ?? ""] ?? "Help";
    const version = num(f.version);
    const mapping = version ? `v${version} → ${str(f.target) ?? "?"}` : "no mapping yet";
    return `${reason}: ${mapping}, ${num(f.rows) ?? 0} rows × ${num(f.columns) ?? 0} columns`;
  }
  if (str(f.format)) {
    const files = num(f.files) ?? 0;
    const uploads = num(f.uploads) ?? 0;
    return `${str(f.format)}: ${files} ${files === 1 ? "file" : "files"} in ${uploads} ${uploads === 1 ? "upload" : "uploads"}`;
  }
  return "—";
}

/** A case's facts as label and text, for its page. */
export function factRows(kind: string, f: Record<string, unknown>): [string, string][] {
  if (kind === "mapping_help") {
    const version = num(f.version);
    const confidence = num(f.confidence);
    const reasons = list(f.review_reasons).map((r) => REVIEW_LABEL[r] ?? r);
    return [
      ["Reason", REASON_LABEL[str(f.reason) ?? ""] ?? "—"],
      ["Dataset", str(f.dataset_id) ?? "—"],
      ["Size", `${num(f.rows) ?? 0} rows × ${num(f.columns) ?? 0} columns`],
      ["Newest mapping", version ? `v${version} (${str(f.version_status) ?? "?"}) → ${str(f.target) ?? "?"}` : "none yet"],
      ["Confidence", version && confidence !== null ? `${Math.round(confidence * 100)}%` : "—"],
      ["Why it waits", reasons.length ? reasons.join("; ") : "—"],
    ];
  }
  return Object.entries(f)
    .filter(([, v]) => typeof v === "string" || typeof v === "number")
    .map(([k, v]) => [k.replaceAll("_", " "), String(v)]);
}

/** What one audit event about a case says. */
export function eventText(e: Pick<Event, "action" | "details">): string {
  const d = e.details;
  if (e.action === "concierge.case_opened") return "Opened";
  if (e.action !== "concierge.case_updated") return e.action;
  const parts: string[] = [];
  if (str(d.status)) parts.push(`${STATUS_LABEL[str(d.previous) ?? ""] ?? str(d.previous) ?? "?"} → ${STATUS_LABEL[str(d.status) ?? ""] ?? str(d.status)}`);
  if (d.assignee === "assigned") parts.push("taken");
  if (d.assignee === "unassigned") parts.push("released");
  return parts.length ? parts.join(", ") : "Updated";
}

/** The list's URL with its filters. */
export function queueHref(tab: string, kind?: string | null, cursor?: string | null): string {
  const q = new URLSearchParams();
  if (tab !== "active") q.set("status", tab);
  if (kind) q.set("kind", kind);
  if (cursor) q.set("cursor", cursor);
  const s = q.toString();
  return s ? `/concierge?${s}` : "/concierge";
}
