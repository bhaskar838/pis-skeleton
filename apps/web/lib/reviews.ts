/**
 * D-04 review queue (SPEC §9 D-04, ADR-0063): what each review item is about, how urgent it is and what a person may
 * do with several at once. Items come from data-api `GET /v1/reviews`; their payloads hold versions, entities,
 * reasons and failed checks, never a cell value. Decisions go through control-api, one version at a time.
 */
import type { ReviewItem } from "@dcs/api-client";
import type { Tone } from "./mapping";
import { workbenchHref } from "./mapping";

export type Priority = "high" | "medium" | "low";
export type ReviewStatus = "open" | "resolved" | "dismissed";

export const REVIEW_STATUSES: readonly ReviewStatus[] = ["open", "resolved", "dismissed"];
/** At most this many versions are decided in one bulk action (each is its own request to control-api). */
export const BULK_LIMIT = 50;

const KIND_LABEL: Record<string, string> = {
  mapping_spec: "Mapping to check",
  dataset_unmapped: "Dataset not mapped",
};

/** The mapping worker's reasons (ADR-0063 §1), most decisive first. */
const REASON_TEXT: Record<string, string> = {
  not_auto_acceptable: "Not confident enough to accept on its own",
  edited: "Edited by a person: someone who may accept it decides",
  dry_run_failed: "The dry run did not pass",
  dry_run_missing: "The dry run did not finish",
  live_version: "Another version is live",
};

export const PRIORITY_LABEL: Record<Priority, string> = { high: "High", medium: "Medium", low: "Low" };
export const PRIORITY_TONE: Record<Priority, Tone> = { high: "danger", medium: "warning", low: "neutral" };
const RANK: Record<Priority, number> = { high: 0, medium: 1, low: 2 };

function strings(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((v): v is string => typeof v === "string") : [];
}

export function reasons(item: Pick<ReviewItem, "payload">): string[] {
  return strings(item.payload.reasons);
}

export function failedChecks(item: Pick<ReviewItem, "payload">): string[] {
  return strings(item.payload.failed_checks);
}

export function kindLabel(kind: string): string {
  return KIND_LABEL[kind] ?? kind.replaceAll("_", " ");
}

/** A known reason in plain words; a dataset's mapping notes (free text without values) as they are. */
export function reasonText(reason: string): string {
  return REASON_TEXT[reason] ?? reason;
}

/**
 * How urgent an item is: nothing reaches the business model from an unmapped dataset or a mapping whose dry run
 * failed (high); a mapping that only waits for a person, or for its dry run, is medium; a new version of a dataset
 * whose live mapping keeps loading is low. Kinds from later phases are medium until they say otherwise.
 */
export function priority(item: Pick<ReviewItem, "kind" | "payload">): Priority {
  if (item.kind === "dataset_unmapped") return "high";
  if (item.kind !== "mapping_spec") return "medium";
  const why = reasons(item);
  if (why.includes("dry_run_failed")) return why.includes("live_version") ? "medium" : "high";
  if (why.includes("live_version")) return "low";
  return "medium";
}

/** Most urgent first, then newest first (the API lists newest first; the sort is stable). */
export function byPriority<T extends Pick<ReviewItem, "kind" | "payload" | "created_at">>(items: readonly T[]): T[] {
  return [...items].sort((a, b) => RANK[priority(a)] - RANK[priority(b)] || b.created_at.localeCompare(a.created_at));
}

/** The version an item asks about, if it is one a person decides. */
export function specOf(item: Pick<ReviewItem, "kind" | "status" | "payload" | "dataset_id">): { specId: string; datasetId: string } | null {
  if (item.kind !== "mapping_spec" || item.status !== "open" || !item.dataset_id) return null;
  const specId = item.payload.spec_id;
  return typeof specId === "string" ? { specId, datasetId: item.dataset_id } : null;
}

/** Any open mapping version may be rejected with others. */
export function bulkRejectable(item: Pick<ReviewItem, "kind" | "status" | "payload" | "dataset_id">): boolean {
  return specOf(item) !== null;
}

/**
 * Only a version whose dry run passed, and that replaces nothing live, may be accepted with others: anything else
 * is decided in the Workbench, where the person sees what failed or what accepting it rebuilds (ADR-0072).
 */
export function bulkAcceptable(item: Pick<ReviewItem, "kind" | "status" | "payload" | "dataset_id">): boolean {
  if (specOf(item) === null) return false;
  const why = reasons(item);
  return !why.some((r) => r === "dry_run_failed" || r === "dry_run_missing" || r === "live_version");
}

/** Where a person deals with the item. */
export function itemHref(item: Pick<ReviewItem, "kind" | "payload" | "dataset_id">): string | null {
  if (!item.dataset_id) return null;
  if (item.kind === "mapping_spec") {
    const version = item.payload.version;
    return workbenchHref(item.dataset_id, typeof version === "number" ? version : undefined);
  }
  if (item.kind === "dataset_unmapped") return workbenchHref(item.dataset_id);
  return `/studio/datasets/${item.dataset_id}`;
}

/** The queue's URL for a status, a kind and a cursor (the server page reads them back). */
export function queueHref(status: ReviewStatus, kind?: string | null, cursor?: string | null): string {
  const query = new URLSearchParams();
  if (status !== "open") query.set("status", status);
  if (kind) query.set("kind", kind);
  if (cursor) query.set("cursor", cursor);
  const text = query.toString();
  return `/studio/reviews${text ? `?${text}` : ""}`;
}

export interface BulkOutcome {
  specId: string;
  ok: boolean;
  error?: string;
}

/** One line a person reads after a bulk action. */
export function bulkSummary(decision: "accept" | "reject", outcomes: readonly BulkOutcome[]): string {
  const done = outcomes.filter((o) => o.ok).length;
  const failed = outcomes.length - done;
  const verb = decision === "accept" ? "accepted" : "rejected";
  const head = `${done} ${done === 1 ? "version" : "versions"} ${verb}`;
  return failed ? `${head}; ${failed} could not be.` : `${head}.`;
}
