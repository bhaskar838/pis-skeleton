/**
 * T-02 marketplace and T-03 tool detail (SPEC §9.2; P3-T9b2, ADR-0096, ADR-0097): the tools the marketplace offers,
 * as the API describes them, joined with the organisation's latest recommendation and its toolkit. The API decides
 * what is offered, at which version, and whether a requirement held; this only puts it in words.
 */
import type {
  OfferedToolDetail,
  RecommendationItem,
  ToolActivation,
  ToolPrice,
} from "@dcs/api-client";
import { formatMoneyMinor } from "@dcs/ui";

import type { Tone } from "./mapping";
import { SECTION } from "./recommendation";

export const CATEGORY = /^[a-z][a-z_]{0,31}(\.[a-z][a-z_]{0,31}){0,2}$/;
export const QUERY_MAX = 100;
export const MARKET = "/toolkit/marketplace";

export type Filters = { q: string; category: string | null };

/** The page's search, as far as the API would take it: longer words are cut, an odd category is dropped. */
export function readFilters(params: { q?: string | string[]; category?: string | string[] }): Filters {
  const first = (v: string | string[] | undefined) => (Array.isArray(v) ? v[0] : v) ?? "";
  const q = first(params.q).trim().slice(0, QUERY_MAX);
  const category = first(params.category);
  return { q, category: CATEGORY.test(category) ? category : null };
}

function query(filters: Filters): string {
  const sp = new URLSearchParams();
  if (filters.q) sp.set("q", filters.q);
  if (filters.category) sp.set("category", filters.category);
  const s = sp.toString();
  return s ? `?${s}` : "";
}

export function marketApiPath(filters: Filters): string {
  return `/v1/registry/tools${query(filters)}`;
}

export function marketHref(filters: Filters): string {
  return `${MARKET}${query(filters)}`;
}

export function toolHref(toolId: string): string {
  return `/toolkit/tools/${toolId}`;
}

export function categoryLabel(category: string): string {
  const words = category.replaceAll(".", " · ").replaceAll("_", " ");
  return words.charAt(0).toUpperCase() + words.slice(1);
}

const KIND: Record<string, string> = {
  analysis: "Analysis",
  forecast: "Forecast",
  monitor: "Monitor",
  action: "Action",
  utility: "Utility",
};

export function kindLabel(kind: string): string {
  return KIND[kind] ?? kind;
}

/** Where a tool stands for this organisation: in its toolkit, else what the latest assessment said. */
export function standing(
  item: RecommendationItem | undefined,
  activation: ToolActivation | undefined,
): { label: string; tone: Tone } {
  if (activation) return { label: activation.status === "paused" ? "Paused" : "In your toolkit", tone: "success" };
  if (item) return { label: SECTION[item.status].badge, tone: SECTION[item.status].tone };
  return { label: "Not assessed yet", tone: "neutral" };
}

export function priceText(price: ToolPrice | null | undefined, addonsFree: boolean): string {
  if (!price) return addonsFree ? "Free as an add-on for now" : "No add-on price set";
  const amount = formatMoneyMinor(price.amount_minor, price.currency);
  return addonsFree ? `${amount} a month as an add-on, free for now` : `${amount} a month as an add-on`;
}

const BLOCKS: Record<string, string> = {
  kpi: "key figures",
  kpi_group: "groups of key figures",
  timeseries: "figures over time",
  table: "tables",
  chart: "charts",
  segment_list: "segments",
  forecast: "forecasts",
  anomaly_list: "unusual changes",
  recommendation: "recommendations",
  narrative: "a written summary",
  action_proposal: "proposed actions",
};

/** "Key figures, figures over time and a written summary". */
export function outputsText(outputs: string[]): string {
  const words = [...new Set(outputs.map((o) => BLOCKS[o] ?? o.replaceAll("_", " ")))];
  const last = words.pop();
  if (last === undefined) return "";
  const joined = words.length === 0 ? last : `${words.join(", ")} and ${last}`;
  return joined.charAt(0).toUpperCase() + joined.slice(1);
}

export function readsText(reads: string[]): string {
  return reads.map((r) => r.replaceAll("_", " ")).join(", ");
}

export function scheduleText(cron: string | null | undefined): string {
  return cron ? "Runs on its own on a schedule once activated, and whenever you start it." : "Runs when you start it.";
}

export type RequirementRow = { index: number; text: string; held: boolean | null };

/**
 * The tool's requirements, each held or not when the latest assessment read the version offered and recorded them
 * (ADR-0096 §4); otherwise unmarked (`held` null) and `marked` false.
 */
export function requirementRows(
  tool: Pick<OfferedToolDetail, "version" | "requirements">,
  item: RecommendationItem | undefined,
): { rows: RequirementRow[]; marked: boolean } {
  const results = item?.requirements ?? [];
  const marked = item !== undefined && item.version === tool.version && results.length === tool.requirements.length;
  const held = new Map(results.map((r) => [r.index, r.held]));
  return {
    rows: tool.requirements.map((r) => ({ index: r.index, text: r.text, held: marked ? (held.get(r.index) ?? null) : null })),
    marked,
  };
}
