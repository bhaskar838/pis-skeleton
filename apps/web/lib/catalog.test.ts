import { describe, expect, it } from "vitest";

import {
  CATEGORIES,
  COVERAGE,
  catalogQuery,
  categoryLabel,
  offerFor,
  readFilter,
  requestName,
} from "./catalog";

describe("S-02's catalog (P4-T9c)", () => {
  it("reads the search and a known category from the address, and nothing else", () => {
    expect(readFilter({ q: "  zoho  ", category: "crm" })).toEqual({ q: "zoho", category: "crm" });
    expect(readFilter({ q: ["a", "b"], category: "not-one" })).toEqual({ q: "a", category: null });
    expect(readFilter({})).toEqual({ q: null, category: null });
    expect(readFilter({ q: "x".repeat(300) }).q).toHaveLength(100);
  });

  it("asks control-api for the filter", () => {
    expect(catalogQuery({ q: null, category: null })).toBe("/v1/catalog?limit=100");
    expect(catalogQuery({ q: "tally prime", category: "accounting" })).toBe(
      "/v1/catalog?limit=100&q=tally+prime&category=accounting",
    );
  });

  it("offers the connector when DCS ships one with API coverage, else the system's exports", () => {
    const none = { database: null, bridge: null };
    expect(offerFor({ connector: "zoho_books", coverage: "FULL", ...none })).toEqual({
      kind: "connect",
      href: "/sources/new/api/zoho_books",
      label: "Connect",
    });
    expect(offerFor({ connector: "paypal", coverage: "PARTIAL", ...none }).kind).toBe("connect");
    expect(offerFor({ connector: null, coverage: "FULL", ...none })).toEqual({
      kind: "files",
      href: "/sources/upload",
      label: "Upload its exports",
    });
    expect(offerFor({ connector: "x", coverage: "EXPORT_ONLY", ...none }).kind).toBe("files");
  });

  it("offers a system's database, then DCS Bridge, where this deployment has them (P5-T9)", () => {
    const system = { connector: null, coverage: "NONE", database: "postgres", bridge: "sql" } as const;
    expect(offerFor(system)).toEqual({
      kind: "database",
      href: "/sources/new/database/postgres",
      label: "Connect the database",
    });
    expect(offerFor({ ...system, database: null, bridge: "tally" })).toEqual({
      kind: "bridge",
      href: "/sources/bridge",
      label: "Read it with DCS Bridge",
    });
    expect(offerFor({ ...system, connector: "ga4", coverage: "FULL" }).kind).toBe("connect"); // the app's own API first
  });

  it("names every category and coverage in words", () => {
    expect(Object.keys(CATEGORIES)).toHaveLength(29);
    expect(categoryLabel("vertical_saas")).toBe("Industry software");
    expect(categoryLabel("space_mining")).toBe("space mining");
    expect(COVERAGE.EVENTS_ONLY.label).toBe("Events only");
  });

  it("takes a request's name only with letters or digits, within its length", () => {
    expect(requestName("  Dukaan ")).toEqual({ ok: true, name: "Dukaan" });
    expect(requestName("   ")).toEqual({ ok: false, error: "Name the system you use." });
    expect(requestName("!!!")).toEqual({ ok: false, error: "Name the system with letters or digits." });
    expect(requestName("x".repeat(121)).ok).toBe(false);
    expect(requestName("दुकान").ok).toBe(true);
  });
});
