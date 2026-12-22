/**
 * M-04 connector registry (SPEC §9.3, ADR-0132): what the pages show of the catalog and how the operator's values are
 * read from a form. The API decides every change again: these helpers only shape what staff see and send.
 */
import type { Schemas } from "@dcs/api-client";

export type RegistryEntry = Schemas["CatalogAdminEntryOut"];
export type Health = Schemas["ConnectorHealthOut"];
export type Candidate = Schemas["CatalogCandidateOut"];
export type Tone = "neutral" | "primary" | "success" | "warning" | "danger";

export const CATALOG_ID = /^[a-z][a-z0-9_]{1,47}$/;
export const MAX_ALIASES = 20;
export const CANDIDATE_STATUSES = ["new", "researching", "merged", "rejected"] as const;
export type CandidateStatus = (typeof CANDIDATE_STATUSES)[number];
export type TriageAction = "merge" | "research" | "reject";

export function entryHref(id: string): string {
  return `/connectors/${encodeURIComponent(id)}`;
}

export const COVERAGE_TONE: Record<string, Tone> = {
  FULL: "success",
  PARTIAL: "primary",
  EVENTS_ONLY: "warning",
  EXPORT_ONLY: "warning",
  NONE: "neutral",
};

/** How a connector's last week looks: no connector or no runs is neutral; a fifth failing is danger. */
export function healthTone(health: Health | null | undefined): Tone {
  if (!health || health.runs === 0) return "neutral";
  if (health.error_rate >= 0.2) return "danger";
  if (health.error_rate > 0.05) return "warning";
  return "success";
}

export function healthLabel(health: Health | null | undefined): string {
  if (!health) return "No connector";
  if (health.runs === 0) return "No syncs this week";
  const pct = Math.round(health.error_rate * 100);
  return `${pct}% of ${health.runs} ${health.runs === 1 ? "sync" : "syncs"} failed or partial`;
}

/** The registry's list filters, read from the address (a GET form). */
export interface RegistryFilter {
  q: string;
  view: "all" | "shipped" | "disabled" | "hypotheses" | "dropped";
}

const VIEWS: RegistryFilter["view"][] = ["all", "shipped", "disabled", "hypotheses", "dropped"];

export function filterFrom(params: Record<string, string | string[] | undefined>): RegistryFilter {
  const one = (v: string | string[] | undefined) => (Array.isArray(v) ? v[0] : v) ?? "";
  const view = one(params.view) as RegistryFilter["view"];
  return { q: one(params.q).trim().slice(0, 80), view: VIEWS.includes(view) ? view : "all" };
}

export function filtered(entries: RegistryEntry[], filter: RegistryFilter): RegistryEntry[] {
  const q = filter.q.toLowerCase();
  return entries.filter((e) => {
    if (filter.view === "shipped" && !e.versions.some((v) => v.status === "active")) return false;
    if (filter.view === "disabled" && e.enabled) return false;
    if (filter.view === "hypotheses" && e.verified_source !== null) return false;
    if (filter.view === "dropped" && e.in_release) return false;
    if (!q) return true;
    return [e.id, e.display_name, ...e.operator_aliases, ...e.categories].some((s) => s.toLowerCase().includes(q));
  });
}

/** Aliases as staff type them: one a line or comma-separated, trimmed, once each. */
export function aliasesFrom(text: string): string[] {
  const seen = new Set<string>();
  for (const part of text.split(/[\n,]/)) {
    const name = part.trim().replace(/\s+/g, " ");
    if (name && !seen.has(name.toLowerCase())) seen.add(name.toLowerCase());
  }
  return [...seen];
}

/** A rate override as typed: empty clears it; else a number above 0 and below the connector's own rate. */
export function rateProblem(text: string, specRate: number | null | undefined): string | null {
  const value = text.trim();
  if (!value) return null;
  const n = Number(value);
  if (!Number.isFinite(n) || n <= 0) return "Give a number of requests a second above 0.";
  if (specRate === null || specRate === undefined) return "Only a connector that ships has a rate to lower.";
  if (n >= specRate) return `Lower than the connector's ${specRate} a second.`;
  return null;
}

export const TRIAGE_LABEL: Record<TriageAction, string> = {
  merge: "Merge as an alias",
  research: "Mark for research",
  reject: "Reject",
};

export const CANDIDATE_TONE: Record<CandidateStatus, Tone> = {
  new: "primary",
  researching: "warning",
  merged: "success",
  rejected: "neutral",
};

/** Which triage actions a candidate offers in its state: a merged name stays merged. */
export function triageActions(status: string): TriageAction[] {
  if (status === "merged") return [];
  if (status === "rejected") return ["merge", "research"];
  if (status === "researching") return ["merge", "reject"];
  return ["merge", "research", "reject"];
}
