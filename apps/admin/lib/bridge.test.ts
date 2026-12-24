import { describe, expect, it } from "vitest";

import {
  filterFrom,
  fleetHref,
  isFiltered,
  percentFrom,
  phaseOf,
  PHASES,
  queryOf,
  reads,
  releaseFrom,
  RELEASE_VERSION,
  rolloutActions,
  rolloutOf,
  sizeOf,
  standingOf,
} from "./bridge";

const CURSOR = "0197f1a2-0000-7000-8000-000000000001";

describe("the fleet's filters", () => {
  it("come from the address, and nothing else does", () => {
    const filter = filterFrom({ q: "  Arjun ", state: "overdue", version: "1.0.0", offered: ["1.1.0", "x"], phase: "rolled_back", cursor: CURSOR });
    expect(filter).toEqual({ q: "Arjun", state: "overdue", version: "1.0.0", offered: "1.1.0", phase: "rolled_back", cursor: CURSOR });
    expect(filterFrom({ state: "asleep", phase: "almost", cursor: "../x", done: "revoked" })).toEqual({ q: "", state: "", version: "", offered: "", phase: "", cursor: "" });
    expect(filterFrom({ q: "x".repeat(200) }).q).toHaveLength(80);
  });

  it("go back into it, escaped", () => {
    expect(fleetHref({})).toBe("/bridge");
    expect(fleetHref({ q: "A & B", state: "online" })).toBe("/bridge?q=A+%26+B&state=online");
    const filter = filterFrom({ q: "A&state=paused", cursor: CURSOR });
    expect(filterFrom(Object.fromEntries(new URLSearchParams(queryOf(filter))))).toEqual(filter);
  });

  it("a page of everything is not filtered", () => {
    expect(isFiltered(filterFrom({ cursor: CURSOR }))).toBe(false);
    expect(isFiltered(filterFrom({ phase: "waiting" }))).toBe(true);
  });
});

describe("a computer", () => {
  it("reads kinds of things, as counts", () => {
    expect(reads({ tally: 1, files: 2, report_spool: 0 })).toBe("Tally, 2 × Folder");
    expect(reads({ something: 1 })).toBe("something");
    expect(reads({})).toBe("Nothing yet");
  });

  it("holds so much to send", () => {
    expect([0, 900, 2048, 12 * 1024 * 1024, 3 * 1024 ** 5].map(sizeOf)).toEqual(["0 B", "900 B", "2.0 KB", "12 MB", "3072 TB"]);
  });
});

describe("a release", () => {
  const at = (status: "active" | "paused" | "withdrawn", rollout_percent: number) => rolloutOf({ status, rollout_percent }).label;

  it("says how far it is rolled out", () => {
    expect([at("active", 0), at("active", 10), at("active", 100)]).toEqual(["Offered to no one yet", "Offered to 10%", "Offered to everyone"]);
    expect([at("paused", 25), at("withdrawn", 25)]).toEqual(["Paused at 25%", "Withdrawn"]);
  });

  it("offers what its status allows; withdrawn is for good", () => {
    expect(rolloutActions("active")).toEqual(["pause", "withdraw"]);
    expect(rolloutActions("paused")).toEqual(["resume", "withdraw"]);
    expect(rolloutActions("withdrawn")).toEqual([]);
  });

  it("takes a whole percentage", () => {
    expect(["0", " 25 ", "100"].map(percentFrom)).toEqual([0, 25, 100]);
    expect(["", "101", "-1", "1.5", "1e1", "ten"].map(percentFrom)).toEqual([null, null, null, null, null, null]);
  });

  it("words every way a computer stands with it, trouble first", () => {
    for (const phase of PHASES) expect(phaseOf(phase).label).not.toBe(phase);
    expect(phaseOf("new_phase")).toEqual({ label: "new_phase", tone: "neutral" });
    expect(standingOf({ waiting: 9, download_failed: 2, rolled_back: 1, refused_hash: 0 })).toEqual([
      { phase: "rolled_back", count: 1 },
      { phase: "download_failed", count: 2 },
      { phase: "waiting", count: 9 },
    ]);
  });

  it("is read from its file, and only the three things the API takes", () => {
    const file = { manifest: "AA==", signature: "BB==", key_id: "2027-01" };
    expect(releaseFrom(JSON.stringify({ ...file, note: "x" }))).toEqual(file);
    for (const wrong of ["", "not json", "[]", "null", "{}", JSON.stringify({ ...file, key_id: 7 }), JSON.stringify({ ...file, manifest: "" })]) {
      expect(releaseFrom(wrong)).toBeNull();
    }
  });

  it("has a version the contract would take", () => {
    for (const good of ["1.0.0", "12.3.4567", "1.2.0-rc.1"]) expect(good).toMatch(RELEASE_VERSION);
    for (const wrong of ["1.0", "v1.0.0", "1.0.0/../x", "1.0.0 "]) expect(wrong).not.toMatch(RELEASE_VERSION);
  });
});
