import { describe, expect, it } from "vitest";

import {
  feedQuery,
  filterHref,
  filterText,
  importanceFrom,
  insightOf,
  isFiltered,
  pinLine,
  readFilter,
  runHref,
  shareHref,
  shareUrl,
} from "./feed";

const NOW = new Date("2026-12-16T09:00:00Z");
const ME = "0193a5c2-0000-7000-8000-00000000000a";
const ASHA = "0193a5c2-0000-7000-8000-00000000000b";

describe("T-06's feed filters (P3-T8c2)", () => {
  it("reads the page's address, leaving out what it cannot read", () => {
    expect(readFilter({})).toEqual({
      scope: "latest",
      tool: null,
      atLeast: null,
      days: null,
      q: null,
      pinned: false,
      cursor: null,
    });
    expect(
      readFilter({
        scope: "all",
        tool: "ref.churn",
        importance: "high",
        days: "30",
        q: "  late payers ",
        pinned: "1",
        cursor: "abc_DEF-1",
      }),
    ).toEqual({
      scope: "all",
      tool: "ref.churn",
      atLeast: "high",
      days: 30,
      q: "late payers",
      pinned: true,
      cursor: "abc_DEF-1",
    });
    expect(
      readFilter({ scope: "some", tool: "Ref.Churn", importance: "urgent", days: "12", q: "   ", pinned: "yes", cursor: "a b" }),
    ).toEqual(readFilter({}));
    expect(readFilter({ q: "x".repeat(150) }).q).toHaveLength(100);
    expect(readFilter({ tool: ["ref.churn", "ref.echo"] }).tool).toBe("ref.churn");
  });

  it("asks data-api for this importance and above, since a number of days", () => {
    expect(importanceFrom(null)).toEqual([]);
    expect(importanceFrom("high")).toEqual(["high", "critical"]);
    expect(importanceFrom("low")).toEqual(["low", "medium", "high", "critical"]);
    const q = new URLSearchParams(
      feedQuery({ ...readFilter({}), tool: "ref.churn", atLeast: "high", days: 7, q: "late", pinned: true, cursor: "c1" }, NOW),
    );
    expect(q.get("scope")).toBe("latest");
    expect(q.get("limit")).toBe("20");
    expect(q.get("tool_id")).toBe("ref.churn");
    expect(q.getAll("importance")).toEqual(["high", "critical"]);
    expect(q.get("since")).toBe("2026-12-09T09:00:00.000Z");
    expect([q.get("q"), q.get("pinned"), q.get("cursor")]).toEqual(["late", "true", "c1"]);
    expect(feedQuery(readFilter({}), NOW, 6)).toBe("scope=latest&limit=6");
  });

  it("links the page to itself, a new filter starting again from the newest", () => {
    const f = readFilter({ tool: "ref.churn", cursor: "c1" });
    expect(filterHref(f)).toBe("/insights?tool=ref.churn");
    expect(filterHref(f, { cursor: "c2" })).toBe("/insights?tool=ref.churn&cursor=c2");
    expect(filterHref(readFilter({}))).toBe("/insights");
    expect(filterHref(readFilter({}), { scope: "all", atLeast: "critical", days: 90, q: "a&b", pinned: true })).toBe(
      "/insights?scope=all&importance=critical&days=90&q=a%26b&pinned=1",
    );
  });

  it("says the filter in words", () => {
    expect(isFiltered(readFilter({}))).toBe(false);
    expect(isFiltered(readFilter({ cursor: "c1" }))).toBe(false);
    expect(isFiltered(readFilter({ pinned: "1" }))).toBe(true);
    expect(filterText(readFilter({}))).toBe("Latest run of each tool");
    expect(filterText(readFilter({ scope: "all", tool: "ref.churn", importance: "high", days: "7", q: "late" }))).toBe(
      "Every run · ref.churn · high and above · last 7 days · “late”",
    );
    expect(filterText(readFilter({ pinned: "1", importance: "critical" }))).toBe("Pinned · critical");
  });
});

describe("T-06's links and words (P3-T8c2)", () => {
  it("shares an insight by an in-app link only", () => {
    const id = "0193a5c2-d1e0-7c3b-9f2a-4d6e8b0c1f99";
    expect(shareHref(id)).toBe(`/insights/${id}`);
    expect(shareUrl("https://app.dcs.example/", id)).toBe(`https://app.dcs.example/insights/${id}`);
    expect(runHref({ tool_id: "ref.churn", run_id: `run_${"a".repeat(32)}` })).toBe(
      `/toolkit/tools/ref.churn/runs/run_${"a".repeat(32)}`,
    );
  });

  it("draws an insight by its stored title, or not at all when it breaks the contract", () => {
    const insight = { id: "churn", title: "as the tool wrote it", importance: "high", blocks: [] };
    expect(insightOf({ insight, title: "Members at risk" })?.title).toBe("Members at risk");
    expect(insightOf({ insight: { id: "x" }, title: "Broken" })).toBeNull();
  });

  it("says who pinned it", () => {
    const who = { me: ME, names: { [ASHA]: "Asha" } };
    const at = "2026-12-16T09:00:00Z";
    expect(pinLine({ pinned_by: ME, pinned_at: at }, who)).toBe("Pinned by You");
    expect(pinLine({ pinned_by: ASHA, pinned_at: at }, who)).toBe("Pinned by Asha");
    expect(pinLine({ pinned_by: ASHA, pinned_at: at }, { me: ME, names: {} })).toBe("Pinned by A colleague");
  });
});
