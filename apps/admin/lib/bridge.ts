/**
 * M-06 Bridge fleet (SPEC §9.3; ADR-0169, ADR-0170): how paired computers and the agent's releases read, what a release
 * offers next, and the fleet's filters in the address. The API decides every change again.
 */
import type { Schemas } from "@dcs/api-client";

export type Fleet = Schemas["FleetOut"];
export type FleetAgent = Schemas["FleetAgent"];
export type Release = Schemas["ReleaseOut"];
type Tone = "neutral" | "primary" | "success" | "warning" | "danger";

export const FLEET = "/bridge";
// as dcs_contracts.bridge.releases reads one
export const RELEASE_VERSION = /^[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,4}(-[0-9A-Za-z.]{1,32})?$/;

// ------------------------------------------------------------------------------------------------ computers
export const STATES = ["online", "paused", "offline", "overdue"] as const;
export type FleetState = (typeof STATES)[number];
export const STATE: Record<FleetState, { label: string; tone: Tone; hint: string }> = {
  online: { label: "Online", tone: "success", hint: "Heard in the last minutes." },
  paused: { label: "Paused", tone: "neutral", hint: "Its owner paused it: it takes no work until resumed there." },
  offline: { label: "Offline", tone: "neutral", hint: "Not heard for some minutes; an office's computers are off at night." },
  overdue: { label: "Overdue", tone: "warning", hint: "Not heard for longer than a night: its owners have been told." },
};

export const PHASES = ["waiting", "installed", "rolled_back", "download_failed", "refused_signature", "refused_hash", "refused_downgrade"] as const;
export type Phase = (typeof PHASES)[number];
export const PHASE: Record<Phase, { label: string; tone: Tone }> = {
  waiting: { label: "Waiting for its hours", tone: "primary" },
  installed: { label: "Installed", tone: "success" },
  rolled_back: { label: "Went back", tone: "danger" },
  download_failed: { label: "Download failed", tone: "warning" },
  refused_signature: { label: "Refused: signature", tone: "danger" },
  refused_hash: { label: "Refused: other file", tone: "danger" },
  refused_downgrade: { label: "Refused: too old", tone: "warning" },
};

export function phaseOf(phase: string): { label: string; tone: Tone } {
  return PHASE[phase as Phase] ?? { label: phase, tone: "neutral" };
}

const ADAPTER: Record<string, string> = {
  tally: "Tally",
  files: "Folder",
  report_spool: "Printed reports",
  sql: "Database",
  odbc: "ODBC",
};

/** What a computer reads, as counts: `Tally, 2 × Folder`. Its owner's names for them never reach staff. */
export function reads(adapters: Record<string, number>): string {
  const parts = Object.entries(adapters)
    .filter(([, n]) => n > 0)
    .map(([adapter, n]) => `${n > 1 ? `${n} × ` : ""}${ADAPTER[adapter] ?? adapter}`);
  return parts.join(", ") || "Nothing yet";
}

export const SYSTEM: Record<string, string> = { windows: "Windows", linux: "Linux" };

export function sizeOf(bytes: number): string {
  if (bytes < 1024) return `${bytes} B`;
  const units = ["KB", "MB", "GB", "TB"];
  let value = bytes / 1024;
  let unit = 0;
  while (value >= 1024 && unit < units.length - 1) {
    value /= 1024;
    unit += 1;
  }
  return `${value < 10 ? value.toFixed(1) : Math.round(value)} ${units[unit]}`;
}

export const REASONS = {
  requested: "The organisation asked for it",
  lost: "The computer was lost or stolen",
  unsafe: "Its connection may no longer be safe",
  faulty: "Its Bridge is not working properly",
} as const;
export type Reason = keyof typeof REASONS;

// ------------------------------------------------------------------------------------------------ the filters
export interface FleetFilter {
  q: string;
  state: FleetState | "";
  version: string;
  offered: string;
  phase: Phase | "";
  cursor: string;
}

const UUID = /^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i;

export function filterFrom(params: Record<string, string | string[] | undefined>): FleetFilter {
  const one = (name: string, most: number) => {
    const v = params[name];
    return ((Array.isArray(v) ? v[0] : v) ?? "").trim().slice(0, most);
  };
  const state = one("state", 20);
  const phase = one("phase", 20);
  const cursor = one("cursor", 36);
  return {
    q: one("q", 80),
    state: STATES.find((s) => s === state) ?? "",
    version: one("version", 64),
    offered: one("offered", 64),
    phase: PHASES.find((p) => p === phase) ?? "",
    cursor: UUID.test(cursor) ? cursor : "",
  };
}

/** The filters as a query, for the API and for the page alike: they use the same names. */
export function queryOf(filter: Partial<FleetFilter>): string {
  const query = new URLSearchParams();
  for (const name of ["q", "state", "version", "offered", "phase", "cursor"] as const) {
    if (filter[name]) query.set(name, filter[name]);
  }
  return query.toString();
}

export function fleetHref(filter: Partial<FleetFilter>): string {
  const query = queryOf(filter);
  return query ? `${FLEET}?${query}` : FLEET;
}

export function isFiltered(filter: FleetFilter): boolean {
  return Boolean(filter.q || filter.state || filter.version || filter.offered || filter.phase);
}

// ------------------------------------------------------------------------------------------------ releases
export type RolloutAction = "pause" | "resume" | "withdraw";
export const ROLLOUT: Record<RolloutAction, { label: string; hint: string; status: Release["status"] }> = {
  pause: { label: "Pause", hint: "Offered to no more computers. Those that run it keep it.", status: "paused" },
  resume: { label: "Resume", hint: "Offered again, to the same computers as before.", status: "active" },
  withdraw: {
    label: "Withdraw",
    hint: "Offered to no one again, for good. Computers that run it keep it until a newer release.",
    status: "withdrawn",
  },
};

export function rolloutActions(status: string): RolloutAction[] {
  if (status === "active") return ["pause", "withdraw"];
  if (status === "paused") return ["resume", "withdraw"];
  return [];
}

export function rolloutOf(release: Pick<Release, "status" | "rollout_percent">): { label: string; tone: Tone } {
  if (release.status === "withdrawn") return { label: "Withdrawn", tone: "neutral" };
  if (release.status === "paused") return { label: `Paused at ${release.rollout_percent}%`, tone: "warning" };
  if (release.rollout_percent === 0) return { label: "Offered to no one yet", tone: "neutral" };
  if (release.rollout_percent === 100) return { label: "Offered to everyone", tone: "success" };
  return { label: `Offered to ${release.rollout_percent}%`, tone: "primary" };
}

/** A percentage as typed: a whole number from 0 to 100, or null. */
export function percentFrom(text: string): number | null {
  const value = text.trim();
  if (!/^[0-9]{1,3}$/.test(value)) return null;
  const n = Number(value);
  return n <= 100 ? n : null;
}

/** How computers on other versions stand with a release, those that need a look first. */
export function standingOf(standing: Record<string, number>): { phase: string; count: number }[] {
  const rank = (phase: string) => ["danger", "warning"].indexOf(phaseOf(phase).tone) + 1 || 9;
  return Object.entries(standing)
    .filter(([, count]) => count > 0)
    .map(([phase, count]) => ({ phase, count }))
    .sort((a, b) => rank(a.phase) - rank(b.phase) || b.count - a.count);
}

export const MAX_RELEASE_FILE = 128 * 1024;

/** `release.json` as `scripts/bridge_release.py` writes it: exactly what the API takes, or null. */
export function releaseFrom(text: string): { manifest: string; signature: string; key_id: string } | null {
  let raw: unknown;
  try {
    raw = JSON.parse(text);
  } catch {
    return null;
  }
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const { manifest, signature, key_id } = raw as Record<string, unknown>;
  if (typeof manifest !== "string" || typeof signature !== "string" || typeof key_id !== "string") return null;
  return manifest && signature && key_id ? { manifest, signature, key_id } : null;
}
