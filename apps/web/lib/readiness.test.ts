import { describe, expect, it } from "vitest";

import { DRP, entity } from "@/test/drp";

import { completeness, domainRows, historyText, isDrp, monthsText, percent, suggestions } from "./readiness";

describe("the readiness report", () => {
  it("reads each domain from the profile", () => {
    const rows = domainRows(DRP);
    expect(rows.map((r) => r.domain)).toEqual([
      "party",
      "sales",
      "commerce",
      "finance",
      "marketing",
      "web",
      "support",
      "people",
      "operations",
      "communication",
      "generic",
    ]);
    const party = rows[0];
    expect(party?.entities.map((e) => e.name)).toEqual(["party", "person"]);
    expect([party?.rows, party?.readiness, party?.history]).toEqual([238, "PARTIAL", null]);
    expect(party?.completeness).toBeCloseTo((0.95 + 1.6 / 3) / 2);
    expect(party?.total).toBeGreaterThan(2);
    const operations = rows[8];
    expect([operations?.domain, operations?.history?.months]).toEqual(["operations", 35]); // a dimension's, without facts
    const finance = rows[3];
    expect([finance?.rows, finance?.history?.field]).toEqual([40, "issued_at"]);
    const sales = rows[1];
    expect([sales?.entities.length, sales?.rows, sales?.history, sales?.completeness]).toEqual([0, 0, null, null]);
  });

  it("averages the commonly needed fields", () => {
    expect(completeness(entity(1, { a: 1, b: 0.5 }))).toBe(0.75);
    expect(completeness(entity(1, {}))).toBeNull();
    expect(percent(0.756)).toBe("76 %");
    expect(percent(null)).toBe("—");
  });

  it("says how far back the data goes", () => {
    expect(monthsText(1)).toBe("1 month");
    expect(monthsText(12)).toBe("1 year");
    expect(monthsText(35)).toBe("2 years 11 months");
    expect(historyText({ field: "d", first: "2024-01-01", last: "2026-11-30", months: 35, gap_months: 2 })).toBe(
      "2 years 11 months (2024-01-01 to 2026-11-30, 2 without rows)",
    );
    expect(historyText(null)).toBe("—");
  });

  it("suggests what to connect, and which fields to fill", () => {
    const tips = suggestions(domainRows(DRP)).map((t) => t.text);
    expect(tips).toContain("Connect your CRM's leads and opportunities to add sales.");
    expect(tips.some((t) => t.includes("other records"))).toBe(false); // custom records are optional
    expect(tips).toContain("Person: 53 % of the commonly needed fields are filled. Map or add phone, email to improve customers and contacts.");
    expect(tips).toContain("Invoice: 50 % of the commonly needed fields are filled. Map or add status, issued at, total minor to improve finance.");
    expect(tips).toContain("Connect orders from your store, POS or marketplace to add commerce.");
    expect(tips).toContain("Connect inventory, purchase orders or bookings: operations has lists but no records of activity yet.");
    expect(tips.some((t) => t.startsWith("Party:") || t.startsWith("Membership:"))).toBe(false); // filled well enough
  });

  it("only shows documents of the version it knows", () => {
    expect(isDrp(DRP)).toBe(true);
    expect(isDrp({ ...DRP, drp_version: "2.0" })).toBe(false);
    expect(isDrp(null)).toBe(false);
  });
});
