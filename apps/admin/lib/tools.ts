/**
 * M-09 tool registry (SPEC §7.2; ADR-0085, ADR-0110, ADR-0111, ADR-0112): how tools, versions and contract-test
 * reports read, and which actions a version offers. The API decides every action again. A tool's words (its manifest,
 * a report's notes) are data, shown as text.
 */
import type { Schemas } from "@dcs/api-client";

export type ToolRow = Schemas["ToolRow"];
export type ToolDetail = Schemas["ToolDetail"];
export type VersionRow = Schemas["VersionRow"];
export type Version = Schemas["VersionOut"];
export type Setting = Schemas["SettingOut"];
type Tone = "neutral" | "primary" | "success" | "warning" | "danger";

export const TOOL_ID = /^[a-z][a-z0-9_]{0,31}(\.[a-z][a-z0-9_]{0,31}){1,3}$/;
export const VERSION = /^[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?$/;
export const DIGEST = /^sha256:[0-9a-f]{64}$/;
// The Distribution API's repository names, as the API checks them (oci.REPOSITORY): lower-case path components.
export const REPOSITORY = /^[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*(?:\/[a-z0-9]+(?:(?:[._]|__|-+)[a-z0-9]+)*){0,4}$/;

export const STATUS_LABEL: Record<string, string> = {
  imported: "Imported",
  published: "Published",
  rejected: "Rejected",
  retired: "Retired",
  active: "Active",
};

export const STATUS_TONE: Record<string, Tone> = {
  imported: "warning",
  published: "success",
  rejected: "danger",
  retired: "neutral",
  active: "success",
};

/** What each status means for organisations (ADR-0112). */
export const STATUS_HINT: Record<string, string> = {
  imported: "Offered to no one until it is published.",
  published: "Offered, activated and run by every organisation it suits.",
  rejected: "Failed its contract test: never published, never run.",
  retired: "Retired for good: never runs again.",
};

export function statusLabel(status: string): string {
  return STATUS_LABEL[status] ?? status;
}

export function statusTone(status: string): Tone {
  return STATUS_TONE[status] ?? "neutral";
}

// ---------------------------------------------------------------- the contract-test report (ADR-0111)

export interface CaseReport {
  case: string;
  passed: boolean;
  outcome: string;
  errors: string[];
  notes: string[];
  seconds: number | null;
}

export interface ContractReport {
  suite_version: string;
  eri_version: string;
  passed: boolean;
  cases: CaseReport[];
}

const strings = (v: unknown): string[] => (Array.isArray(v) ? v.filter((s): s is string => typeof s === "string") : []);

/** The report the API keeps with a version, read defensively (it is a JSON object to the API's schema). */
export function reportOf(raw: unknown): ContractReport | null {
  if (!raw || typeof raw !== "object") return null;
  const r = raw as Record<string, unknown>;
  if (typeof r.passed !== "boolean" || !Array.isArray(r.cases)) return null;
  const cases = r.cases
    .filter((c): c is Record<string, unknown> => !!c && typeof c === "object")
    .map((c) => ({
      case: String(c.case ?? ""),
      passed: c.passed === true,
      outcome: String(c.outcome ?? ""),
      errors: strings(c.errors),
      notes: strings(c.notes),
      seconds: typeof c.seconds === "number" ? c.seconds : null,
    }));
  return { suite_version: String(r.suite_version ?? ""), eri_version: String(r.eri_version ?? ""), passed: r.passed, cases };
}

export const CASE_LABEL: Record<string, string> = {
  manifest: "Manifest",
  empty: "Empty tenant",
  tenant_a: "Northwind Fitness (tenant_a)",
  params: "Parameters outside the schema",
};

export function caseLabel(name: string): string {
  return CASE_LABEL[name] ?? name;
}

export const OUTCOME_LABEL: Record<string, string> = {
  checked: "Checked",
  broken: "Broken",
  skipped: "Skipped",
  succeeded: "Succeeded",
  needs_data: "Needs more data",
  invalid_params: "Refused the parameters",
  failed: "Failed",
  timed_out: "Stopped at its timeout",
};

export function outcomeLabel(outcome: string): string {
  return OUTCOME_LABEL[outcome] ?? outcome;
}

export type ReportState = "none" | "passed" | "failed";

export function reportState(contractTest: unknown): ReportState {
  const report = reportOf(contractTest);
  if (!report) return "none";
  return report.passed ? "passed" : "failed";
}

export const REPORT_LABEL: Record<ReportState, string> = { none: "Not reported yet", passed: "Passed", failed: "Failed" };
export const REPORT_TONE: Record<ReportState, Tone> = { none: "warning", passed: "success", failed: "danger" };

// ---------------------------------------------------------------- what staff may do

export type VersionAction = "publish" | "test" | "retire";

/** What a version offers staff who may change the registry: publish an imported version that passed (ADR-0112),
 * test an imported or published one again, retire either (ADR-0110 §4). A retired tool offers nothing. */
export function versionActions(v: Pick<Version, "status" | "contract_test">, toolStatus: string, canWrite: boolean): VersionAction[] {
  if (!canWrite || toolStatus === "retired") return [];
  if (v.status === "imported") return reportState(v.contract_test) === "passed" ? ["publish", "test", "retire"] : ["test", "retire"];
  if (v.status === "published") return ["test", "retire"];
  return [];
}

/** One line on what the version waits for, or null when nothing. */
export function nextStep(v: Pick<Version, "status" | "contract_test">): string | null {
  if (v.status !== "imported") return null;
  const state = reportState(v.contract_test);
  if (state === "passed") return "It passed its contract test: publish it to offer it to every organisation.";
  if (state === "failed") return "It failed its contract test and was rejected.";
  return "Its contract test has not reported yet. It runs in the sandbox after the import; test it again if it never reports.";
}

// ---------------------------------------------------------------- the image (oci.Image.facts, ADR-0110)

function list(v: unknown): string {
  const items = strings(v);
  return items.length ? items.join(" ") : "none";
}

export function formatBytes(n: number): string {
  if (n < 1024) return `${n} B`;
  const units = ["KiB", "MiB", "GiB"];
  let value = n / 1024;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${value.toFixed(1)} ${units[unit]}`;
}

/** The image's facts as label and text: no environment values were ever kept, only their names. */
export function imageFacts(image: Record<string, unknown>): [string, string][] {
  const layers = Array.isArray(image.layers) ? image.layers.length : 0;
  return [
    ["Platform", String(image.platform ?? "unknown")],
    ["User", String(image.user ?? "unknown")],
    ["Entrypoint", list(image.entrypoint)],
    ["Command", list(image.cmd)],
    ["Environment variables", list(image.env_names)],
    ["Layers", String(layers)],
    ["Size", typeof image.size === "number" ? formatBytes(image.size) : "unknown"],
    ["Signed by", String(image.signed_by ?? "unknown")],
  ];
}

// ---------------------------------------------------------------- the assessment thresholds (Engine bay)

export const THRESHOLD_KEYS = ["engine_bay.relevant_percent", "engine_bay.primary_percent"] as const;

/** The Engine bay's assessment thresholds as the panel holds them, by key; missing ones left out. */
export function thresholds(sections: readonly { settings: readonly Setting[] }[]): Setting[] {
  const all = sections.flatMap((s) => s.settings);
  return THRESHOLD_KEYS.map((k) => all.find((s) => s.key === k)).filter((s): s is Setting => s !== undefined);
}

export function toolHref(toolId: string): string {
  return `/tools/${encodeURIComponent(toolId)}`;
}

export function versionHref(toolId: string, version: string): string {
  return `${toolHref(toolId)}/${encodeURIComponent(version)}`;
}
