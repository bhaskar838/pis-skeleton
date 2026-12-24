/**
 * O-02 and O-03 (P4-T9b, ADR-0145): the tools an organisation lists, and the Acquisition Plan the API makes of them.
 * The API decides every channel, coverage and effort (SPEC §5.2) and which of a tool's channels this deployment can use
 * now (ADR-0167); this file only words them, keeps O-02's list and says where each leads: S-03, S-04, S-07 or an
 * upload. A suggestion is never taken without the owner (D12).
 */
import type { AcquisitionPlanItem, CatalogEntrySummary, PlanTool } from "@dcs/api-client";

export const MAX_TOOLS = 30;
export const NAME_MAX = 120;

export type Channel = AcquisitionPlanItem["channel"];

/** Each channel in words: what the owner does, or what DCS will. */
export const CHANNELS: Record<Channel, string> = {
  API: "Connect the app",
  DATABASE: "Read its database",
  FILE: "Upload exports",
  BROWSER: "Browser recipe",
  BRIDGE: "DCS Bridge",
  CONCIERGE: "The DCS team helps",
};

export const EFFORT: Record<AcquisitionPlanItem["effort"], string> = {
  LOW: "A few minutes",
  MED: "Some setup",
  HIGH: "Needs more work",
};

/**
 * O-02's list: a tool picked in the search (its catalog ID), or typed; `desktop` when it runs on a computer at the
 * premises. `ask`: whether the owner's word decides that, as it does for a typed tool and a `hybrid` entry; for any
 * other entry the catalog's deployment decides (SPEC §5.2), so O-02 does not ask.
 */
export interface ToolDraft {
  name: string;
  catalog_id: string | null;
  desktop: boolean;
  ask: boolean;
}

/** A name as two drafts compare it: case, spacing and punctuation folded (the API's own key is authoritative). */
export function nameKey(name: string): string {
  return name
    .normalize("NFKC")
    .toLocaleLowerCase()
    .replace(/[^\p{L}\p{N}]+/gu, " ")
    .trim();
}

function same(a: ToolDraft, b: ToolDraft): boolean {
  if (a.catalog_id && b.catalog_id) return a.catalog_id === b.catalog_id;
  return nameKey(a.name) === nameKey(b.name);
}

export type AddResult = { ok: true; tools: ToolDraft[] } | { ok: false; error: string };

function add(tools: ToolDraft[], draft: ToolDraft): AddResult {
  if (tools.some((t) => same(t, draft))) return { ok: false, error: `${draft.name} is already on the list.` };
  if (tools.length >= MAX_TOOLS) return { ok: false, error: `List at most ${MAX_TOOLS} tools.` };
  return { ok: true, tools: [...tools, draft] };
}

/** A system picked in the search. */
export function addPicked(
  tools: ToolDraft[],
  entry: Pick<CatalogEntrySummary, "id" | "display_name" | "deployment">,
): AddResult {
  return add(tools, {
    name: entry.display_name,
    catalog_id: entry.id,
    desktop: false,
    ask: entry.deployment === "hybrid",
  });
}

/** A system the catalog does not list, typed by the owner ("not listed"). */
export function addTyped(tools: ToolDraft[], raw: string): AddResult {
  const name = raw.trim();
  if (!name) return { ok: false, error: "Type the tool's name." };
  if (name.length > NAME_MAX) return { ok: false, error: `Use at most ${NAME_MAX} characters.` };
  if (!/[\p{L}\p{N}]/u.test(name)) return { ok: false, error: "Name the tool with letters or digits." };
  return add(tools, { name, catalog_id: null, desktop: false, ask: true });
}

/** What O-02 sends: the API's `PlanToolIn` for each draft. */
export function toPlanTools(tools: ToolDraft[]): PlanTool[] {
  return tools.map((t) => ({
    name: t.name,
    catalog_id: t.catalog_id,
    deployment: t.ask && t.desktop ? "desktop" : null,
  }));
}

/** O-02's list from the plan as it stands, so coming back to O-02 shows what was listed. A picked entry is asked
 * about only if the owner answered before (its catalog deployment is not in the plan). */
export function draftsFromPlan(items: AcquisitionPlanItem[]): ToolDraft[] {
  return items.map((i) => {
    const picked = i.match === "picked";
    return {
      name: i.tool_label,
      catalog_id: picked ? i.catalog_id : null,
      desktop: i.deployment === "desktop",
      ask: !picked || i.deployment !== null,
    };
  });
}

/** The plan's tools again, with one item's suggestion taken: the owner confirmed it (D12). */
export function withSuggestion(items: AcquisitionPlanItem[], itemId: string): PlanTool[] | null {
  const chosen = items.find((i) => i.id === itemId);
  if (!chosen?.suggestion) return null;
  const taken = chosen.suggestion.catalog_id;
  return items.map((i) => ({
    name: i.tool_label,
    catalog_id: i.id === itemId ? taken : i.match === "picked" ? i.catalog_id : null,
    deployment: i.deployment,
  }));
}

export type Action = { label: string; href: string };

const PLAN_ITEM = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;

/** The plan item a connect page was opened for (`?plan=`), or null for anything that is not one. */
export function planItem(params: Record<string, string | string[] | undefined>): string | null {
  const plan = params.plan;
  return typeof plan === "string" && PLAN_ITEM.test(plan) ? plan : null;
}

/** Where a channel of the item leads, or null when this deployment cannot use it for this tool now. */
export function channelAction(item: AcquisitionPlanItem, channel: Channel): Action | null {
  if (!item.available.includes(channel)) return null;
  const plan = new URLSearchParams({ plan: item.id }).toString();
  if (channel === "API" && item.connector_id)
    return { label: "Connect", href: `/sources/new/api/${item.connector_id}?${plan}` };
  if (channel === "DATABASE" && item.connector_id)
    return { label: "Connect the database", href: `/sources/new/database/${item.connector_id}?${plan}` };
  if (channel === "BRIDGE") return { label: "Set up DCS Bridge", href: `/sources/bridge?${plan}` };
  if (channel === "FILE") return { label: "Upload exports", href: "/sources/upload" };
  return null;
}

/** What an item offers now: its source once connected, else the best channel this deployment can use (`offered`). */
export function actionFor(item: AcquisitionPlanItem): Action | null {
  if (item.status === "skipped") return null;
  if (item.status === "connected")
    return item.source_id ? { label: "Open the source", href: `/sources/${item.source_id}` } : null;
  return channelAction(item, item.offered);
}

/** What DCS Bridge does for a tool that goes by its exports: it reads the folder they are saved in (ADR-0168). */
const FOLDER_WAY = "A folder on your computer";

/** The item's other channels, each with where it leads while the tool waits; no address for one DCS cannot use yet. */
export function otherWays(item: AcquisitionPlanItem): { channel: Channel; label: string; href: string | null }[] {
  return item.options
    .filter((o) => o !== item.offered)
    .map((o) => ({
      channel: o,
      label: o === "BRIDGE" && item.channel === "FILE" ? FOLDER_WAY : CHANNELS[o],
      href: item.status === "planned" ? (channelAction(item, o)?.href ?? null) : null,
    }));
}

/** The channel, and what to do meanwhile when this deployment cannot use it for this tool yet. */
export function channelLine(item: AcquisitionPlanItem): string {
  if (item.built) return CHANNELS[item.channel];
  return `${CHANNELS[item.channel]}: not available yet; ${CHANNELS[item.offered].toLowerCase()} meanwhile`;
}

/** O-03's progress: tools done of those not skipped. */
export function progress(items: AcquisitionPlanItem[]): { done: number; total: number; skipped: number } {
  const skipped = items.filter((i) => i.status === "skipped").length;
  return {
    done: items.filter((i) => i.status === "connected").length,
    total: items.length - skipped,
    skipped,
  };
}

/** A system's mark until the catalog holds logos (ADR-0145): the first letters of its first two words. */
export function monogram(name: string): string {
  const words = name.match(/[\p{L}\p{N}]+/gu) ?? [];
  return words
    .slice(0, 2)
    .map((w) => w.charAt(0).toLocaleUpperCase())
    .join("");
}

/** The categories O-02 offers as chips; the search reaches every other. */
export const CHIPS = [
  "accounting",
  "crm",
  "payments",
  "ecommerce",
  "marketplace",
  "advertising",
  "marketing",
  "support",
  "hr",
  "pos",
] as const;
