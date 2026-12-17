import type { RecommendationChange, RecommendationItem, ToolActivation, ToolActivationList } from "@dcs/api-client";
import { describe, expect, it } from "vitest";

import {
  actionFor,
  capText,
  changeView,
  connectorList,
  connectorName,
  minorOf,
  relevanceText,
  sections,
  unlockLines,
} from "./recommendation";

function item(extra: Partial<RecommendationItem> = {}): RecommendationItem {
  return {
    tool_id: "ref.revenue_by_month",
    version: "1.2.3",
    name: "Revenue by month",
    category: "finance.revenue",
    status: "primary",
    relevance: 0.82,
    eligible: true,
    core: true,
    overflow: false,
    factors: [],
    unlock_hints: [],
    explanation: { code: "primary", text: "Recommended because you have 6 months of invoices.", reasons: [] },
    ...extra,
  };
}

function activation(extra: Partial<ToolActivation> = {}): ToolActivation {
  return {
    tool_id: "ref.revenue_by_month",
    name: "Revenue by month",
    category: "finance.revenue",
    tier: "PRIMARY",
    status: "active",
    pinned_version: "1.2",
    version: "1.2.3",
    recommendation_version: 1,
    activated_at: "2026-12-13T09:00:00Z",
    updated_at: "2026-12-13T09:00:00Z",
    params_schema: {},
    schedule_default: null,
    schedule: { kind: "default", cron: null, timezone: "Asia/Kolkata", blocked: null },
    ...extra,
  };
}

function toolkit(extra: Partial<ToolActivationList> = {}): ToolActivationList {
  return { items: [], primary_cap: 5, primary_used: 0, addons_free: true, sandbox_minutes_month: 0, sandbox_minutes_quota: 3000, ...extra };
}

describe("T-01 recommendation", () => {
  it("groups by status in the assessment's order, leaving empty statuses out", () => {
    const items = [
      item({ tool_id: "a.locked", status: "locked" }),
      item({ tool_id: "a.primary" }),
      item({ tool_id: "b.locked", status: "locked" }),
      item({ tool_id: "a.secondary", status: "secondary" }),
    ];
    expect(sections(items).map((s) => [s.status, s.items.map((i) => i.tool_id)])).toEqual([
      ["primary", ["a.primary"]],
      ["secondary", ["a.secondary"]],
      ["locked", ["a.locked", "b.locked"]],
    ]);
    expect(sections([])).toEqual([]);
  });

  it("relevance and minors", () => {
    expect(relevanceText(0.824)).toBe("82% relevant");
    expect([relevanceText(1.4), relevanceText(-1)]).toEqual(["100% relevant", "0% relevant"]);
    expect([minorOf("1.4.2"), minorOf("0.0.1"), minorOf("10.20.30")]).toEqual(["1.4", "0.0", "10.20"]);
    expect([minorOf("1.4.2-rc.1"), minorOf("01.2.3"), minorOf("1.2")]).toEqual([null, null, null]);
    expect([capText(2, 5), capText(0, 1)]).toEqual(["2 of 5 primary tools activated", "0 of 1 primary tool activated"]);
  });

  it("says which action each tool offers", () => {
    expect(actionFor(item(), toolkit(), true)).toEqual({ kind: "activate", tier: "PRIMARY" });
    expect(actionFor(item(), toolkit({ primary_used: 5 }), true)).toEqual({ kind: "cap_full", cap: 5 });
    expect(actionFor(item({ status: "secondary" }), toolkit(), true)).toEqual({ kind: "activate", tier: "ADDON" });
    expect(actionFor(item({ status: "secondary" }), toolkit({ addons_free: false }), true)).toEqual({
      kind: "addon_closed",
    });
    expect(actionFor(item({ status: "locked" }), toolkit(), true)).toEqual({ kind: "needs_data" });
    expect(actionFor(item({ status: "not_relevant" }), toolkit(), true)).toEqual({ kind: "none" });
    expect(actionFor(item(), toolkit(), false)).toEqual({ kind: "none" }); // a reader sees no button
    expect(actionFor(item({ status: "locked" }), toolkit(), false)).toEqual({ kind: "needs_data" });
  });

  it("an activated tool offers its new minor to those who may move it", () => {
    const kit = toolkit({ items: [activation()], primary_used: 1 });
    expect(actionFor(item(), kit, true)).toEqual({ kind: "activated", activation: activation(), update: null });
    expect(actionFor(item({ version: "1.3.0" }), kit, true)).toMatchObject({ kind: "activated", update: "1.3" });
    expect(actionFor(item({ version: "2.0.0" }), kit, false)).toMatchObject({ kind: "activated", update: null });
    // locked now, or not offered: it stays activated, with nothing to move to
    expect(actionFor(item({ version: "1.3.0", status: "locked" }), kit, true)).toMatchObject({ update: null });
  });

  it("describes each change since the last assessment", () => {
    const change = (kind: RecommendationChange["kind"], from: RecommendationChange["from"], to: RecommendationChange["to"]) =>
      changeView({ tool_id: "a.b", name: "Churn", kind, from, to });
    expect(change("added", null, "secondary")).toEqual({ text: "Churn is new: add-on.", tone: "success" });
    expect(change("removed", "primary", null)).toEqual({ text: "Churn is no longer offered.", tone: "neutral" });
    expect(change("unlocked", "locked", "primary")).toEqual({ text: "Churn is unlocked: now primary.", tone: "success" });
    expect(change("locked", "primary", "locked")).toEqual({ text: "Churn is locked: it needs data first.", tone: "warning" });
    expect(change("changed", "primary", "secondary").text).toBe("Churn moved from primary to add-on.");
    expect(change("changed", "secondary", "not_relevant").text).toBe("Churn moved from add-on to not relevant.");
  });

  it("names connectors, known or not", () => {
    expect(connectorName("zoho_books")).toBe("Zoho Books");
    expect(connectorName("tally_prime")).toBe("Tally Prime");
    // Top Products' connectors (ref.top_products): names their makers write, not their IDs title-cased
    expect(connectorList(["shopify", "woocommerce", "petpooja", "square_pos", "loyverse"])).toBe(
      "Shopify, WooCommerce, Petpooja, Square POS or Loyverse",
    );
    expect(connectorList(["hubspot", "zoho_crm"])).toBe("HubSpot or Zoho CRM");
    expect(connectorName("acme-ledger_pro")).toBe("Acme Ledger Pro");
    expect(connectorList(["zoho_books"])).toBe("Zoho Books");
    expect(connectorList(["zoho_books", "tally_prime", "razorpay", "zoho_books"])).toBe(
      "Zoho Books, Tally Prime or Razorpay",
    );
    expect(connectorList([])).toBe("");
    const gap = { path: "domains.finance.months", op: "gte", value: 3, negated: false, actual: 1 };
    expect(
      unlockLines([
        { gaps: [gap], connectors: ["zoho_books", "quickbooks_online"] },
        { gaps: [gap], connectors: [] },
      ]),
    ).toEqual(["Data from Zoho Books or QuickBooks Online."]);
  });
});
