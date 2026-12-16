/**
 * T-06's insights feed (P3-T8c2, ADR-0107): the filters as the page's address holds them, the data-api query they
 * make, links, and the words the page uses. The API checks every filter again; nothing here decides who sees what.
 */
import type { FeedInsight, InsightPin } from "@dcs/api-client";

import { type Insight, isInsight } from "./insights";
import { TOOL_ID } from "./toolkit";

export const IMPORTANCE = ["low", "medium", "high", "critical"] as const;
export type Importance = (typeof IMPORTANCE)[number];
export const PERIODS = [7, 30, 90] as const;
export type Period = (typeof PERIODS)[number];
export const PAGE_SIZE = 20;
export const PINNED_SHOWN = 6;
export const Q_MAX = 100;
export const INSIGHT_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const CURSOR = /^[A-Za-z0-9_-]{1,512}$/;
const DAY_MS = 24 * 60 * 60 * 1000;

export interface FeedFilter {
  /** Each tool's latest run (what it says now), or every run. */
  scope: "latest" | "all";
  tool: string | null;
  /** This importance and above. */
  atLeast: Importance | null;
  days: Period | null;
  q: string | null;
  pinned: boolean;
  cursor: string | null;
}

type Params = Record<string, string | string[] | undefined>;

function one(params: Params, name: string): string | undefined {
  const v = params[name];
  return Array.isArray(v) ? v[0] : v;
}

/** The filter in the page's address; anything it cannot read is left out, never guessed at. */
export function readFilter(params: Params): FeedFilter {
  const tool = one(params, "tool");
  const atLeast = one(params, "importance");
  const days = Number(one(params, "days"));
  const q = one(params, "q")?.trim().slice(0, Q_MAX);
  const cursor = one(params, "cursor");
  return {
    scope: one(params, "scope") === "all" ? "all" : "latest",
    tool: tool && TOOL_ID.test(tool) ? tool : null,
    atLeast: (IMPORTANCE as readonly string[]).includes(atLeast ?? "") ? (atLeast as Importance) : null,
    days: (PERIODS as readonly number[]).includes(days) ? (days as Period) : null,
    q: q ? q : null,
    pinned: one(params, "pinned") === "1",
    cursor: cursor && CURSOR.test(cursor) ? cursor : null,
  };
}

/** "high" → high and critical. */
export function importanceFrom(atLeast: Importance | null): Importance[] {
  return atLeast === null ? [] : IMPORTANCE.slice(IMPORTANCE.indexOf(atLeast));
}

/** The data-api query (`GET /v1/insights?…`) for a filter. */
export function feedQuery(f: FeedFilter, now: Date = new Date(), limit: number = PAGE_SIZE): string {
  const q = new URLSearchParams({ scope: f.scope, limit: String(limit) });
  if (f.tool) q.set("tool_id", f.tool);
  for (const level of importanceFrom(f.atLeast)) q.append("importance", level);
  if (f.days) q.set("since", new Date(now.getTime() - f.days * DAY_MS).toISOString());
  if (f.q) q.set("q", f.q);
  if (f.pinned) q.set("pinned", "true");
  if (f.cursor) q.set("cursor", f.cursor);
  return q.toString();
}

/** The page's own address for a filter with some changes; a new filter starts again from the newest. */
export function filterHref(f: FeedFilter, changes: Partial<FeedFilter> = {}): string {
  const next = { ...f, cursor: null, ...changes };
  const q = new URLSearchParams();
  if (next.scope === "all") q.set("scope", "all");
  if (next.tool) q.set("tool", next.tool);
  if (next.atLeast) q.set("importance", next.atLeast);
  if (next.days) q.set("days", String(next.days));
  if (next.q) q.set("q", next.q);
  if (next.pinned) q.set("pinned", "1");
  if (next.cursor) q.set("cursor", next.cursor);
  const s = q.toString();
  return s ? `/insights?${s}` : "/insights";
}

export function isFiltered(f: FeedFilter): boolean {
  return f.scope === "all" || f.tool !== null || f.atLeast !== null || f.days !== null || f.q !== null || f.pinned;
}

/** The filter in words, for the empty state and the screen reader: "Pinned · ref.churn · high and above". */
export function filterText(f: FeedFilter): string {
  const parts = [
    f.pinned ? "Pinned" : f.scope === "all" ? "Every run" : "Latest run of each tool",
    f.tool,
    f.atLeast && f.atLeast !== "critical" ? `${f.atLeast} and above` : f.atLeast,
    f.days ? `last ${f.days} days` : null,
    f.q ? `“${f.q}”` : null,
  ];
  return parts.filter((p): p is string => Boolean(p)).join(" · ");
}

/** The internal share link: it opens only for members of the organisation (`GET /v1/insights/{id}`). */
export function shareHref(id: string): string {
  return `/insights/${id}`;
}

export function shareUrl(origin: string, id: string): string {
  return `${origin.replace(/\/+$/, "")}${shareHref(id)}`;
}

export function runHref(item: Pick<FeedInsight, "tool_id" | "run_id">): string {
  return `/toolkit/tools/${item.tool_id}/runs/${item.run_id}`;
}

/** The insight as InsightView draws it, its stored title first; null when it does not keep to the contract. */
export function insightOf(item: Pick<FeedInsight, "insight" | "title">): Insight | null {
  const value = { ...item.insight, title: item.title };
  return isInsight(value) ? value : null;
}

/** "Pinned by You", "Pinned by Asha", "Pinned by A colleague". */
export function pinLine(pin: InsightPin, who: { me: string; names: Record<string, string> }): string {
  if (pin.pinned_by === who.me) return "Pinned by You";
  return `Pinned by ${who.names[pin.pinned_by] ?? "A colleague"}`;
}
