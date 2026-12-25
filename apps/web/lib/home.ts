/**
 * H-01, the home dashboard in full (P3-T9d, SPEC §9.2 H-01, ADR-0108): the pipeline health strip (sources, freshness,
 * data readiness, data quality), "Needs your attention", the toolkit summary and the latest insights. Each part reads
 * an API the person may read and is left out otherwise. Everything here is counted from what those APIs return:
 * nothing is decided here, and a figure the API does not give is said to be missing, never guessed.
 */
import type {
  BridgeAgent,
  DrpSnapshot,
  ProposalItem,
  Recommendation,
  ReviewList,
  Source,
  ToolActivationList,
} from "@dcs/api-client";
import { relativeTime } from "@dcs/ui";

import type { Tone } from "./ingest";
import { mayDecide } from "./proposals";
import type { Drp, PresentEntity } from "./readiness";
import { isSynced } from "./sources";

export interface Tile {
  title: string;
  value: string;
  detail: string;
  tone: Tone;
  href: string;
}

export interface Task {
  text: string;
  href: string;
}

const HOUR_MS = 60 * 60 * 1000;
const FAILED_RUNS = new Set(["failed", "quarantined"]);

function plural(n: number, one: string, many: string = `${one}s`): string {
  return `${n} ${n === 1 ? one : many}`;
}

/** A source whose last file failed, or that is in error: its runs page says why. */
export function failing(source: Pick<Source, "status" | "last_run">): boolean {
  return source.status === "error" || (source.last_run !== null && FAILED_RUNS.has(source.last_run.status));
}

/** An API or database source waiting for a new sign-in (ADR-0123): nothing syncs until its owner gives one. */
export function signInDue(source: Pick<Source, "status">): boolean {
  return source.status === "needs_reauth";
}

/** Paired computers DCS has not heard from for longer than an office's night (ADR-0167): what they read is old. */
function away(computers: BridgeAgent[] | null): BridgeAgent[] {
  return (computers ?? []).filter((c) => c.overdue);
}

export function sourcesTile(sources: Source[], computers: BridgeAgent[] | null = null): Tile {
  const href = "/sources";
  if (sources.length === 0) {
    return { title: "Sources", value: "None yet", detail: "Send a file to start", tone: "neutral", href: "/sources/upload" };
  }
  const signIn = sources.filter(signInDue).length;
  const broken = sources.filter(failing).length;
  const paused = sources.filter((s) => s.status === "paused").length;
  const value = plural(sources.length, "source");
  if (signIn > 0) return { title: "Sources", value, detail: `${signIn} need${signIn === 1 ? "s" : ""} a new sign-in`, tone: "danger", href };
  if (broken > 0) return { title: "Sources", value, detail: `${broken} need${broken === 1 ? "s" : ""} attention`, tone: "danger", href };
  const offline = away(computers).length;
  if (offline > 0)
    return { title: "Sources", value, detail: `${plural(offline, "computer")} offline`, tone: "warning", href: "/sources/bridge" };
  if (paused > 0) return { title: "Sources", value, detail: `${paused} paused`, tone: "warning", href };
  return { title: "Sources", value, detail: "All received well", tone: "success", href };
}

function present(drp: Drp): PresentEntity[] {
  return Object.values(drp.entities).filter((e): e is PresentEntity => e.present);
}

/**
 * How old the newest data in core is now: the profile's freshness (hours from the newest batch to the profile) plus
 * the time since the profile was made. Else the newest file a source received. Null when neither is known.
 */
export function newestData(snapshot: DrpSnapshot | null, sources: Source[] | null, now: Date): { hours: number; at: string } | null {
  if (snapshot) {
    const drp = snapshot.drp as unknown as Drp;
    const hours = present(drp)
      .map((e) => e.freshness_hours)
      .filter((h): h is number => typeof h === "number");
    if (hours.length > 0) {
      const at = new Date(new Date(snapshot.generated_at).getTime() - Math.min(...hours) * HOUR_MS);
      return { hours: Math.max(0, (now.getTime() - at.getTime()) / HOUR_MS), at: at.toISOString() };
    }
  }
  const received = (sources ?? []).map((s) => s.last_success_at).filter((t): t is string => typeof t === "string");
  if (received.length === 0) return null;
  const at = received.reduce((a, b) => (new Date(a) > new Date(b) ? a : b));
  return { hours: Math.max(0, (now.getTime() - new Date(at).getTime()) / HOUR_MS), at };
}

export function freshnessTile(snapshot: DrpSnapshot | null, sources: Source[] | null, now: Date): Tile {
  const newest = newestData(snapshot, sources, now);
  if (newest === null) {
    return { title: "Freshness", value: "No data yet", detail: "Shown once data is loaded", tone: "neutral", href: "/sources" };
  }
  return {
    title: "Freshness",
    value: `Newest data ${relativeTime(newest.at, now)}`,
    detail: snapshot ? `Profile made ${relativeTime(snapshot.generated_at, now)}` : "From the files received",
    tone: "primary",
    href: snapshot ? "/studio/readiness" : "/sources",
  };
}

export function readinessTile(snapshot: DrpSnapshot | null): Tile {
  const href = "/studio/readiness";
  if (snapshot === null) {
    return { title: "Data readiness", value: "Not profiled yet", detail: "Made after your first load", tone: "neutral", href };
  }
  const levels = Object.values((snapshot.drp as unknown as Drp).domains); // the contract lists every domain
  const ready = levels.filter((r) => r === "READY").length;
  const partial = levels.filter((r) => r === "PARTIAL").length;
  return {
    title: "Data readiness",
    value: `${ready} of ${levels.length} areas ready`,
    detail: partial > 0 ? `${partial} partly ready` : ready === 0 ? "Nothing ready yet" : "The rest have no data",
    tone: ready > 0 ? "success" : partial > 0 ? "warning" : "neutral",
    href,
  };
}

/** The rows' data quality score, weighted by rows, over the entities that have one (null until P7's rules run). */
export function qualityScore(snapshot: DrpSnapshot | null): number | null {
  if (snapshot === null) return null;
  const scored = present(snapshot.drp as unknown as Drp).filter((e) => typeof e.dq_score === "number" && e.rows > 0);
  const rows = scored.reduce((n, e) => n + e.rows, 0);
  if (rows === 0) return null;
  return scored.reduce((sum, e) => sum + (e.dq_score as number) * e.rows, 0) / rows;
}

export function qualityTile(snapshot: DrpSnapshot | null): Tile {
  const score = qualityScore(snapshot);
  if (score === null) {
    return {
      title: "Data quality",
      value: "Not scored yet",
      detail: "Scored once data quality rules run",
      tone: "neutral",
      href: "/studio/readiness",
    };
  }
  return {
    title: "Data quality",
    value: `${Math.round(score * 100)}%`,
    detail: "Weighted by rows",
    tone: "primary",
    href: "/studio/readiness",
  };
}

/** Mapping reviews waiting, sources to sign in to again, sources whose last file failed, computers offline, proposals
 * this person may decide. */
export function attentionTasks(parts: {
  reviews: ReviewList | null;
  sources: Source[] | null;
  computers?: BridgeAgent[] | null;
  now?: Date;
  proposals: ProposalItem[] | null;
  deciding: { basic: boolean; elevated: boolean };
}): Task[] {
  const tasks: Task[] = [];
  if (parts.reviews && parts.reviews.items.length > 0) {
    const n = parts.reviews.items.length;
    const count = parts.reviews.next_cursor ? `${n}+` : String(n);
    tasks.push({
      text: `${count} mapping ${n === 1 && !parts.reviews.next_cursor ? "review waits" : "reviews wait"} for a person`,
      href: "/studio/reviews",
    });
  }
  for (const s of (parts.sources ?? []).filter(signInDue).slice(0, 3)) {
    const how = s.database?.auth_type;
    const again = how === "oauth2" ? "sign in to it again" : how === "generated_key_pair" ? "give it DCS's key again" : "save its user's new password";
    const what = s.channel === "database" ? again : "sign in to its app again";
    tasks.push({ text: `${s.name}: ${what} to keep it syncing`, href: `/sources/${s.id}` });
  }
  for (const s of (parts.sources ?? []).filter((s) => failing(s) && !signInDue(s)).slice(0, 3)) {
    if (s.status === "error" && s.database?.ssh) {
      tasks.push({ text: `${s.name}: its SSH server showed another host key. Check that it is yours`, href: `/sources/${s.id}?tab=settings` });
    } else tasks.push({ text: `${s.name}: its last ${isSynced(s.channel) ? "sync" : "file"} needs attention`, href: `/sources/${s.id}` });
  }
  for (const c of away(parts.computers ?? null).slice(0, 3)) {
    tasks.push({
      text: `${c.hostname}: DCS last heard from this computer ${relativeTime(c.last_seen_at, parts.now)}. Check that it is on and online`,
      href: "/sources/bridge",
    });
  }
  const mine = (parts.proposals ?? []).filter((p) => mayDecide(p.governance_level, parts.deciding)).length;
  if (mine > 0) {
    tasks.push({
      text: `${plural(mine, "action proposal")} ${mine === 1 ? "waits" : "wait"} for your decision`,
      href: "/insights",
    });
  }
  return tasks;
}

export interface ToolkitSummary {
  active: number;
  paused: number;
  /** Recommended (primary or secondary) and not in the toolkit yet. */
  waiting: number;
  lines: string[];
}

export function toolkitSummary(activations: ToolActivationList | null, recommendation: Recommendation | null): ToolkitSummary {
  const items = activations?.items ?? [];
  const active = items.filter((a) => a.status === "active").length;
  const paused = items.filter((a) => a.status === "paused").length;
  const mine = new Set(items.map((a) => a.tool_id));
  const waiting = (recommendation?.items ?? []).filter(
    (i) => (i.status === "primary" || i.status === "secondary") && !mine.has(i.tool_id),
  ).length;
  const lines: string[] = [];
  if (items.length > 0) lines.push(`${plural(active, "tool")} running${paused > 0 ? `, ${paused} paused` : ""}`);
  if (waiting > 0) lines.push(`${plural(waiting, "recommended tool")} not in your toolkit yet`);
  if (activations && activations.sandbox_minutes_quota > 0) {
    lines.push(`${Math.round(activations.sandbox_minutes_month)} of ${activations.sandbox_minutes_quota} sandbox minutes used this month`);
  }
  return { active, paused, waiting, lines };
}
