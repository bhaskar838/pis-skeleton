/**
 * T-01 toolkit recommendation (SPEC §9.2, §7.3, §7.4; P3-T9a): the latest assessment by status, why, what unlocks a
 * locked tool, what changed since the last one, and what a person may do with each tool. The words of an item's
 * explanation are the assessment's templates (ADR-0091), never a tenant's values; the API decides every activation
 * (ADR-0093), so this only says which button to show.
 */
import type {
  RecommendationChange,
  RecommendationItem,
  RecommendationUnlockHint,
  ToolActivation,
  ToolActivationList,
} from "@dcs/api-client";

import type { Tone } from "./mapping";

export type ToolStatus = RecommendationItem["status"];

export const STATUS_ORDER: readonly ToolStatus[] = ["primary", "secondary", "locked", "not_relevant"];

export const SECTION: Record<ToolStatus, { title: string; description: string; badge: string; tone: Tone }> = {
  primary: {
    title: "Primary tools",
    description: "The most relevant tools for your business, included in your plan.",
    badge: "Primary",
    tone: "success",
  },
  secondary: {
    title: "Add-ons",
    description: "Also useful for your business, beyond the primary tools your plan includes.",
    badge: "Add-on",
    tone: "neutral",
  },
  locked: {
    title: "Locked",
    description: "Suited to your business once the data they need is connected.",
    badge: "Locked",
    tone: "warning",
  },
  not_relevant: {
    title: "Not for this business",
    description: "Tools that do not fit what your data and profile say about the business.",
    badge: "Not relevant",
    tone: "neutral",
  },
};

export function statusLabel(status: ToolStatus | null | undefined): string {
  return status ? SECTION[status].badge.toLowerCase() : "not offered";
}

/** The items by status, in the assessment's order within each; statuses without items are left out. */
export function sections(items: RecommendationItem[]): { status: ToolStatus; items: RecommendationItem[] }[] {
  return STATUS_ORDER.map((status) => ({ status, items: items.filter((i) => i.status === status) })).filter(
    (s) => s.items.length > 0,
  );
}

export function relevanceText(relevance: number): string {
  return `${Math.round(Math.min(Math.max(relevance, 0), 1) * 100)}% relevant`;
}

const RELEASE = /^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$/;

/** The minor a release belongs to (`1.4` for `1.4.2`), as activations pin it; a pre-release has none. */
export function minorOf(version: string): string | null {
  const found = RELEASE.exec(version);
  return found ? `${found[1]}.${found[2]}` : null;
}

/** What a person may do with a tool on T-01. */
export type ToolAction =
  | { kind: "activated"; activation: ToolActivation; update: string | null }
  | { kind: "activate"; tier: "PRIMARY" | "ADDON" }
  | { kind: "cap_full"; cap: number }
  | { kind: "addon_closed" }
  | { kind: "needs_data" }
  | { kind: "none" };

export function actionFor(
  item: RecommendationItem,
  toolkit: Pick<ToolActivationList, "items" | "primary_cap" | "primary_used" | "addons_free">,
  canManage: boolean,
): ToolAction {
  const activation = toolkit.items.find((a) => a.tool_id === item.tool_id);
  const offered = item.status === "primary" || item.status === "secondary";
  if (activation) {
    const minor = minorOf(item.version);
    const update = canManage && offered && minor !== null && minor !== activation.pinned_version ? minor : null;
    return { kind: "activated", activation, update };
  }
  if (item.status === "locked") return { kind: "needs_data" };
  if (!offered || !canManage) return { kind: "none" };
  if (item.status === "primary") {
    return toolkit.primary_used >= toolkit.primary_cap
      ? { kind: "cap_full", cap: toolkit.primary_cap }
      : { kind: "activate", tier: "PRIMARY" };
  }
  return toolkit.addons_free ? { kind: "activate", tier: "ADDON" } : { kind: "addon_closed" };
}

export function capText(used: number, cap: number): string {
  return `${used} of ${cap} primary ${cap === 1 ? "tool" : "tools"} activated`;
}

const CHANGE_TONE: Record<RecommendationChange["kind"], Tone> = {
  added: "success",
  unlocked: "success",
  locked: "warning",
  removed: "neutral",
  changed: "neutral",
};

/** One change since the previous assessment, in words. */
export function changeView(change: RecommendationChange): { text: string; tone: Tone } {
  const name = change.name;
  const text = {
    added: `${name} is new: ${statusLabel(change.to)}.`,
    removed: `${name} is no longer offered.`,
    unlocked: `${name} is unlocked: now ${statusLabel(change.to)}.`,
    locked: `${name} is locked: it needs data first.`,
    changed: `${name} moved from ${statusLabel(change.from)} to ${statusLabel(change.to)}.`,
  }[change.kind];
  return { text, tone: CHANGE_TONE[change.kind] };
}

// Every connector a released manifest names, spelt as its maker spells it (an ID alone gives "Square Pos").
const CONNECTORS: Record<string, string> = {
  hubspot: "HubSpot",
  loyverse: "Loyverse",
  petpooja: "Petpooja",
  quickbooks_online: "QuickBooks Online",
  razorpay: "Razorpay",
  shopify: "Shopify",
  square_pos: "Square POS",
  stripe: "Stripe",
  tally_prime: "Tally Prime",
  woocommerce: "WooCommerce",
  xero: "Xero",
  zoho_books: "Zoho Books",
  zoho_crm: "Zoho CRM",
};

/** A connector catalog ID as a person reads it; one this release does not know is spelt out from its ID. */
export function connectorName(id: string): string {
  return (
    CONNECTORS[id] ??
    id
      .split(/[_-]+/)
      .filter(Boolean)
      .map((w) => w.charAt(0).toUpperCase() + w.slice(1))
      .join(" ")
  );
}

/** "Zoho Books, Tally Prime or Razorpay". */
export function connectorList(ids: string[]): string {
  const names = [...new Set(ids)].map(connectorName);
  if (names.length <= 1) return names.join("");
  return `${names.slice(0, -1).join(", ")} or ${names[names.length - 1]}`;
}

/** Where a person goes to bring a tool's data: S-02's catalog, which offers a connector or the system's exports (P4-T9c). */
export const UNLOCK_HREF = "/sources/catalog";

/** The unlock hints that name a connector to bring the data from, one line each. */
export function unlockLines(hints: RecommendationUnlockHint[]): string[] {
  return hints.filter((h) => h.connectors.length > 0).map((h) => `Data from ${connectorList(h.connectors)}.`);
}
