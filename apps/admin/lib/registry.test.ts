import { describe, expect, it } from "vitest";

import {
  aliasesFrom,
  entryHref,
  filtered,
  filterFrom,
  type Health,
  healthLabel,
  healthTone,
  rateProblem,
  type RegistryEntry,
  triageActions,
} from "./registry";

const health = (runs: number, rate: number): Health => ({
  runs,
  succeeded: runs,
  partial: 0,
  failed: 0,
  error_rate: rate,
  reasons: {},
  last_run_at: null,
});

function entry(over: Partial<RegistryEntry>): RegistryEntry {
  return {
    id: "wombat",
    display_name: "Wombat Books",
    categories: ["accounting"],
    deployment: "cloud",
    coverage: "PARTIAL",
    connector: "wombat",
    versions: [{ version: "1.0.0", status: "active", released_at: "2026-12-01T00:00:00Z" }],
    spec_rate_per_second: 4,
    verified_source: "https://wombat.example/api",
    verified_at: "2026-12-21",
    in_release: true,
    enabled: true,
    operator_aliases: [],
    operator_notes: null,
    rate_per_second: null,
    operator_updated_at: null,
    health: health(10, 0),
    ...over,
  };
}

describe("M-04 registry", () => {
  it("links an entry by its ID", () => {
    expect(entryHref("zoho_crm")).toBe("/connectors/zoho_crm");
  });

  it("says how a connector's week went, by its error rate", () => {
    expect([healthTone(null), healthTone(health(0, 0)), healthTone(health(40, 0.02))]).toEqual(["neutral", "neutral", "success"]);
    expect([healthTone(health(40, 0.1)), healthTone(health(40, 0.2))]).toEqual(["warning", "danger"]);
    expect(healthLabel(null)).toBe("No connector");
    expect(healthLabel(health(0, 0))).toBe("No syncs this week");
    expect(healthLabel(health(1, 1))).toBe("100% of 1 sync failed or partial");
    expect(healthLabel(health(40, 0.125))).toBe("13% of 40 syncs failed or partial");
  });

  it("reads the list's filters from the address and keeps only known views", () => {
    expect(filterFrom({ q: "  zoho ", view: "disabled" })).toEqual({ q: "zoho", view: "disabled" });
    expect(filterFrom({ q: ["a", "b"], view: "evil" })).toEqual({ q: "a", view: "all" });
    expect(filterFrom({}).q).toBe("");
  });

  it("filters by view and by name, alias or category", () => {
    const all = [
      entry({ id: "wombat" }),
      entry({ id: "ledger", display_name: "Ledger", connector: null, versions: [], health: null, enabled: false }),
      entry({ id: "guess", display_name: "Guess", verified_source: null, verified_at: null, operator_aliases: ["old name"] }),
      entry({ id: "gone", display_name: "Gone", in_release: false, categories: ["payroll"] }),
    ];
    const ids = (view: "all" | "shipped" | "disabled" | "hypotheses" | "dropped", q = "") => filtered(all, { q, view }).map((e) => e.id);
    expect(ids("shipped")).toEqual(["wombat", "guess", "gone"]);
    expect(ids("disabled")).toEqual(["ledger"]);
    expect(ids("hypotheses")).toEqual(["guess"]);
    expect(ids("dropped")).toEqual(["gone"]);
    expect(ids("all", "OLD")).toEqual(["guess"]);
    expect(ids("all", "payroll")).toEqual(["gone"]);
  });

  it("reads aliases one a line or comma-separated, once each", () => {
    expect(aliasesFrom("Old Wombat,  WB  Cloud\nold wombat\n\n, ")).toEqual(["old wombat", "wb cloud"]);
    expect(aliasesFrom("")).toEqual([]);
  });

  it("checks a rate override is a lower rate, and empty clears it", () => {
    expect(rateProblem("", 4)).toBeNull();
    expect(rateProblem("1.5", 4)).toBeNull();
    expect(rateProblem("4", 4)).toMatch(/Lower than/);
    expect(rateProblem("0", 4)).toMatch(/above 0/);
    expect(rateProblem("abc", 4)).toMatch(/above 0/);
    expect(rateProblem("1", null)).toMatch(/Only a connector/);
  });

  it("offers triage actions by state; a merged name stays merged", () => {
    expect(triageActions("new")).toEqual(["merge", "research", "reject"]);
    expect(triageActions("researching")).toEqual(["merge", "reject"]);
    expect(triageActions("rejected")).toEqual(["merge", "research"]);
    expect(triageActions("merged")).toEqual([]);
  });
});
