import type { OfferedToolDetail, RecommendationItem, ToolActivation } from "@dcs/api-client";
import { describe, expect, it } from "vitest";

import {
  categoryLabel,
  kindLabel,
  marketApiPath,
  marketHref,
  outputsText,
  priceText,
  readFilters,
  readsText,
  requirementRows,
  scheduleText,
  standing,
  toolHref,
} from "./marketplace";

function item(extra: Partial<RecommendationItem> = {}): RecommendationItem {
  return {
    tool_id: "ref.revenue_by_month",
    version: "1.1.0",
    name: "Revenue by month",
    category: "finance.revenue",
    status: "locked",
    relevance: 0.8,
    eligible: false,
    core: true,
    overflow: false,
    factors: [],
    requirements: [
      { index: 0, held: true },
      { index: 1, held: false },
    ],
    unlock_hints: [],
    explanation: { code: "locked", text: "Locked.", reasons: [] },
    ...extra,
  };
}

const TOOL: Pick<OfferedToolDetail, "version" | "requirements"> = {
  version: "1.1.0",
  requirements: [
    { index: 0, text: "invoice data" },
    { index: 1, text: "at least 3 months of invoice data" },
  ],
};

const ACTIVE: ToolActivation = {
  tool_id: "ref.revenue_by_month",
  name: "Revenue by month",
  category: "finance.revenue",
  tier: "ADDON",
  status: "active",
  pinned_version: "1.1",
  version: "1.1.0",
  recommendation_version: 1,
  activated_at: "2026-12-15T09:00:00Z",
  updated_at: "2026-12-15T09:00:00Z",
  params_schema: {},
  schedule_default: null,
  schedule: { kind: "default", cron: null, timezone: "Asia/Kolkata", blocked: null },
};

describe("T-02 marketplace", () => {
  it("reads the page's search as the API would take it", () => {
    expect(readFilters({})).toEqual({ q: "", category: null });
    expect(readFilters({ q: "  churn  ", category: "finance" })).toEqual({ q: "churn", category: "finance" });
    expect(readFilters({ q: ["a", "b"], category: ["customers.churn", "x"] })).toEqual({ q: "a", category: "customers.churn" });
    expect(readFilters({ q: "x".repeat(150) }).q).toHaveLength(100);
    for (const odd of ["Finance", "finance..revenue", "a.b.c.d", "fin ance", "1finance"]) {
      expect(readFilters({ category: odd }).category).toBeNull();
    }
  });

  it("builds the API path and the page's links", () => {
    expect(marketApiPath({ q: "", category: null })).toBe("/v1/registry/tools");
    expect(marketApiPath({ q: "late fees & more", category: "finance" })).toBe(
      "/v1/registry/tools?q=late+fees+%26+more&category=finance",
    );
    expect(marketHref({ q: "churn", category: null })).toBe("/toolkit/marketplace?q=churn");
    expect(marketHref({ q: "", category: "customers" })).toBe("/toolkit/marketplace?category=customers");
    expect(toolHref("ref.echo")).toBe("/toolkit/tools/ref.echo");
  });

  it("names categories, kinds, outputs and what a tool reads", () => {
    expect([categoryLabel("finance"), categoryLabel("customers.churn_risk")]).toEqual(["Finance", "Customers · churn risk"]);
    expect([kindLabel("forecast"), kindLabel("new_kind")]).toEqual(["Forecast", "new_kind"]);
    expect(outputsText(["kpi", "timeseries"])).toBe("Key figures and figures over time");
    expect(outputsText(["narrative"])).toBe("A written summary");
    expect(outputsText(["kpi", "chart", "anomaly_list", "kpi"])).toBe("Key figures, charts and unusual changes");
    expect(outputsText(["new_block"])).toBe("New block");
    expect(outputsText([])).toBe("");
    expect(readsText(["invoice", "payment_line"])).toBe("invoice, payment line");
    expect(scheduleText("0 6 * * *")).toMatch(/^Runs on its own/);
    expect(scheduleText(null)).toBe("Runs when you start it.");
  });

  it("says where a tool stands for the organisation", () => {
    expect(standing(undefined, undefined)).toEqual({ label: "Not assessed yet", tone: "neutral" });
    expect(standing(item(), undefined)).toEqual({ label: "Locked", tone: "warning" });
    expect(standing(item({ status: "primary" }), undefined)).toEqual({ label: "Primary", tone: "success" });
    expect(standing(item(), ACTIVE)).toEqual({ label: "In your toolkit", tone: "success" });
    expect(standing(undefined, { ...ACTIVE, status: "paused" })).toEqual({ label: "Paused", tone: "success" });
  });

  it("prices add-ons, free while add-ons are", () => {
    const inr = { amount_minor: 49900, currency: "INR", period: "month" as const };
    expect(priceText(inr, false)).toBe("₹499.00 a month as an add-on");
    expect(priceText(inr, true)).toBe("₹499.00 a month as an add-on, free for now");
    expect(priceText({ amount_minor: 900, currency: "JPY", period: "month" }, false)).toBe("JP¥900 a month as an add-on");
    expect(priceText(null, false)).toBe("No add-on price set");
    expect(priceText(null, true)).toBe("Free as an add-on for now");
  });
});

describe("T-03 requirements", () => {
  it("marks each requirement when the latest assessment read the version offered", () => {
    expect(requirementRows(TOOL, item())).toEqual({
      rows: [
        { index: 0, text: "invoice data", held: true },
        { index: 1, text: "at least 3 months of invoice data", held: false },
      ],
      marked: true,
    });
  });

  it("leaves them unmarked otherwise", () => {
    const unmarked = (i: RecommendationItem | undefined) => requirementRows(TOOL, i);
    for (const result of [
      unmarked(undefined), // not assessed
      unmarked(item({ version: "1.0.0" })), // another version
      unmarked(item({ requirements: [] })), // assessed before results were kept
      unmarked(item({ requirements: undefined })),
    ]) {
      expect(result.marked).toBe(false);
      expect(result.rows.map((r) => r.held)).toEqual([null, null]);
    }
    expect(requirementRows({ version: "1.1.0", requirements: [] }, item({ requirements: [] }))).toEqual({ rows: [], marked: true });
  });
});
