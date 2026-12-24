import type { AcquisitionPlanItem } from "@dcs/api-client";
import { describe, expect, it } from "vitest";

import { CATEGORIES } from "./catalog";
import {
  actionFor,
  addPicked,
  addTyped,
  type Channel,
  CHIPS,
  channelLine,
  draftsFromPlan,
  monogram,
  nameKey,
  otherWays,
  planItem,
  progress,
  toPlanTools,
  withSuggestion,
} from "./plan";

function item(extra: Partial<AcquisitionPlanItem> = {}): AcquisitionPlanItem {
  return {
    id: "i1",
    tool_label: "Razorpay",
    catalog_id: "razorpay",
    display_name: "Razorpay",
    match: "picked",
    suggestion: null,
    deployment: null,
    channel: "API",
    built: true,
    offered: "API",
    available: [extra.offered ?? "API"],
    complement: null,
    options: [],
    coverage: "FULL",
    missing: [],
    effort: "LOW",
    connector_id: "razorpay",
    recipe_id: null,
    guide_id: null,
    status: "planned",
    source_id: null,
    ...extra,
  };
}

describe("O-02's list (P4-T9b)", () => {
  it("adds a picked system and a typed one, once each", () => {
    let r = addPicked([], { id: "zoho_books", display_name: "Zoho Books", deployment: "cloud" });
    expect(r).toEqual({
      ok: true,
      tools: [{ name: "Zoho Books", catalog_id: "zoho_books", desktop: false, ask: false }],
    });
    if (!r.ok) throw new Error();
    expect(addPicked(r.tools, { id: "zoho_books", display_name: "Zoho Books", deployment: "cloud" })).toEqual(
      {
        ok: false,
        error: "Zoho Books is already on the list.",
      },
    );
    const busy = addPicked(r.tools, { id: "busy", display_name: "Busy", deployment: "hybrid" });
    expect(busy.ok && busy.tools[1]?.ask).toBe(true);
    r = addTyped(r.tools, "  Dukaan ");
    expect(r.ok && r.tools[1]).toEqual({ name: "Dukaan", catalog_id: null, desktop: false, ask: true });
    if (!r.ok) throw new Error();
    expect(addTyped(r.tools, "DUKAAN!").ok).toBe(false);
    expect(addTyped(r.tools, " ")).toEqual({ ok: false, error: "Type the tool's name." });
    expect(addTyped(r.tools, "***")).toEqual({ ok: false, error: "Name the tool with letters or digits." });
  });

  it("holds at most 30 tools", () => {
    const tools = Array.from({ length: 30 }, (_, i) => ({
      name: `T${i}`,
      catalog_id: null,
      desktop: false,
      ask: true,
    }));
    expect(addTyped(tools, "One more")).toEqual({ ok: false, error: "List at most 30 tools." });
  });

  it("folds names as a person reads them", () => {
    expect(nameKey("Tally  Prime!")).toBe("tally prime");
    expect(nameKey("ＴＡＬＬＹ")).toBe("tally");
  });

  it("sends each tool as the API takes it, desktop as its deployment only where the owner was asked", () => {
    expect(
      toPlanTools([
        { name: "Tally", catalog_id: null, desktop: true, ask: true },
        { name: "Shopify", catalog_id: "shopify", desktop: true, ask: false },
      ]),
    ).toEqual([
      { name: "Tally", catalog_id: null, deployment: "desktop" },
      { name: "Shopify", catalog_id: "shopify", deployment: null },
    ]);
  });

  it("rebuilds the list from the plan, a name matched exactly sent by name again", () => {
    expect(
      draftsFromPlan([
        item(),
        item({
          id: "i2",
          tool_label: "tally prime",
          catalog_id: "tally_prime",
          match: "name",
          deployment: "desktop",
        }),
        item({ id: "i3", tool_label: "Dukaan", catalog_id: null, match: "none" }),
      ]),
    ).toEqual([
      { name: "Razorpay", catalog_id: "razorpay", desktop: false, ask: false },
      { name: "tally prime", catalog_id: null, desktop: true, ask: true },
      { name: "Dukaan", catalog_id: null, desktop: false, ask: true },
    ]);
  });
});

describe("O-03's plan (P4-T9b)", () => {
  it("takes a suggestion only for the item the owner confirmed", () => {
    const items = [
      item(),
      item({
        id: "i2",
        tool_label: "Zoho Bks",
        catalog_id: null,
        match: "none",
        suggestion: { catalog_id: "zoho_books", display_name: "Zoho Books", by: "model" },
      }),
    ];
    expect(withSuggestion(items, "i2")).toEqual([
      { name: "Razorpay", catalog_id: "razorpay", deployment: null },
      { name: "Zoho Bks", catalog_id: "zoho_books", deployment: null },
    ]);
    expect(withSuggestion(items, "i1")).toBeNull();
    expect(withSuggestion(items, "nope")).toBeNull();
  });

  it("offers Connect with the plan item, uploads, the source once done, nothing when skipped", () => {
    expect(actionFor(item())).toEqual({ label: "Connect", href: "/sources/new/api/razorpay?plan=i1" });
    expect(actionFor(item({ channel: "BRIDGE", built: false, offered: "FILE", connector_id: null }))).toEqual(
      {
        label: "Upload exports",
        href: "/sources/upload",
      },
    );
    expect(actionFor(item({ status: "connected", source_id: "s1" }))).toEqual({
      label: "Open the source",
      href: "/sources/s1",
    });
    expect(actionFor(item({ status: "connected" }))).toBeNull();
    expect(actionFor(item({ status: "skipped" }))).toBeNull();
  });

  it("leads to a database's page and to DCS Bridge with the plan item (P5-T9)", () => {
    const warehouse = { channel: "DATABASE", offered: "DATABASE", options: ["FILE"] as Channel[] } as const;
    expect(actionFor(item({ ...warehouse, connector_id: "postgres" }))).toEqual({
      label: "Connect the database",
      href: "/sources/new/database/postgres?plan=i1",
    });
    expect(actionFor(item({ channel: "BRIDGE", offered: "BRIDGE", connector_id: null }))).toEqual({
      label: "Set up DCS Bridge",
      href: "/sources/bridge?plan=i1",
    });
  });

  it("links the tool's other ways this deployment can use, while the tool waits", () => {
    const server = item({
      channel: "BRIDGE",
      built: false,
      offered: "DATABASE",
      available: ["DATABASE", "FILE"],
      options: ["DATABASE", "FILE", "CONCIERGE"],
      connector_id: "postgres",
    });
    expect(otherWays(server)).toEqual([
      { channel: "FILE", label: "Upload exports", href: "/sources/upload" },
      { channel: "CONCIERGE", label: "The DCS team helps", href: null },
    ]);
    expect(otherWays({ ...server, status: "connected" }).map((w) => w.href)).toEqual([null, null]);
    expect(otherWays(item())).toEqual([]);
  });

  it("calls DCS Bridge a folder on their computer where a tool goes by its exports", () => {
    const till = item({
      channel: "FILE",
      offered: "FILE",
      options: ["BRIDGE", "CONCIERGE"],
      available: ["FILE", "BRIDGE"],
    });
    expect(otherWays(till)[0]).toEqual({
      channel: "BRIDGE",
      label: "A folder on your computer",
      href: "/sources/bridge?plan=i1",
    });
    const books = item({ channel: "DATABASE", offered: "DATABASE", options: ["BRIDGE"], available: ["DATABASE", "BRIDGE"] });
    expect(otherWays(books).map((w) => w.label)).toEqual(["DCS Bridge"]);
  });

  it("says when a channel cannot be used yet and what is offered meanwhile", () => {
    expect(channelLine(item())).toBe("Connect the app");
    expect(channelLine(item({ channel: "BRIDGE", built: false, offered: "FILE" }))).toBe(
      "DCS Bridge: not available yet; upload exports meanwhile",
    );
    expect(channelLine(item({ channel: "BRIDGE", built: false, offered: "DATABASE" }))).toBe(
      "DCS Bridge: not available yet; read its database meanwhile",
    );
  });

  it("reads the plan item a connect page was opened for, and nothing else", () => {
    const id = "11111111-1111-4111-8111-111111111111";
    expect(planItem({ plan: id })).toBe(id);
    expect(planItem({ plan: [id, id] })).toBeNull();
    expect(planItem({ plan: "../v1/orgs" })).toBeNull();
    expect(planItem({})).toBeNull();
  });

  it("counts what is done of what is not skipped", () => {
    expect(progress([item({ status: "connected" }), item({ status: "skipped" }), item()])).toEqual({
      done: 1,
      total: 2,
      skipped: 1,
    });
  });
});

describe("O-02's marks and chips", () => {
  it("draws a monogram from the first two words", () => {
    expect(monogram("Zoho Books")).toBe("ZB");
    expect(monogram("tally")).toBe("T");
    expect(monogram("Google Analytics 4")).toBe("GA");
    expect(monogram("!!")).toBe("");
  });

  it("offers only categories the catalog has", () => {
    expect(CHIPS.every((c) => c in CATEGORIES)).toBe(true);
  });
});
