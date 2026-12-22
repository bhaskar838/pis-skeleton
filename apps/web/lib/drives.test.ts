import { describe, expect, it } from "vitest";

import {
  driveLabel,
  entryPick,
  mergePicks,
  picksOf,
  removePick,
  simulatorPicks,
  sizeText,
  validPick,
} from "./drives";

describe("a drive source's picks (P4-T8b)", () => {
  it("adds picks once each, at most 50, and only ones the API would take", () => {
    const a = { id: "a1", name: "a.csv", drive_id: null };
    expect(mergePicks([a], [a, { id: "b", name: "b.xlsx", drive_id: "d!1" }])).toEqual({
      ok: true,
      picks: [a, { id: "b", name: "b.xlsx", drive_id: "d!1" }],
    });
    const many = Array.from({ length: 50 }, (_, i) => ({ id: `f${i}`, name: "x" }));
    expect(mergePicks(many, [{ id: "one", name: "more" }])).toEqual({
      ok: false,
      error: "Pick at most 50 files.",
    });
    expect(mergePicks([], [{ id: "../x", name: "x" }]).ok).toBe(false);
    expect(validPick({ id: "a", name: "" })).toBe(false);
    expect(validPick({ id: "a", name: "n", drive_id: "d/1" })).toBe(false);
    expect(validPick(null)).toBe(false);
    expect(removePick([a, { id: "b", name: "b" }], { id: "a1", name: "whatever" })).toEqual([
      { id: "b", name: "b" },
    ]);
  });

  it("reads the API's picks and a folder's files, never its folders", () => {
    expect(picksOf(null)).toEqual([]);
    expect(picksOf([{ id: "a", name: "a.csv" }])).toEqual([{ id: "a", name: "a.csv", drive_id: null }]);
    expect(entryPick({ id: "f", name: "Reports", folder: true })).toBeNull();
    expect(entryPick({ id: "x", name: "x.csv", folder: false, drive_id: "d" })).toEqual({
      id: "x",
      name: "x.csv",
      drive_id: "d",
    });
  });

  it("takes the simulator's answer only from its own origin and this request's channel", () => {
    const url = "http://localhost:8090/picker/google_drive";
    const data = { channel: "c1", picks: [{ id: "a", name: "a.csv" }] };
    expect(simulatorPicks({ origin: "http://localhost:8090", data }, url, "c1")).toEqual([
      { id: "a", name: "a.csv", drive_id: null },
    ]);
    expect(simulatorPicks({ origin: "http://evil.test", data }, url, "c1")).toBeNull();
    expect(simulatorPicks({ origin: "http://localhost:8090", data }, url, "other")).toBeNull();
    expect(
      simulatorPicks(
        { origin: "http://localhost:8090", data: { channel: "c1", picks: [{ id: "a b" }] } },
        url,
        "c1",
      ),
    ).toBeNull();
    expect(simulatorPicks({ origin: "http://localhost:8090", data: "x" }, url, "c1")).toBeNull();
    expect(simulatorPicks({ origin: "x", data }, "not a url", "c1")).toBeNull();
  });

  it("names drives and sizes", () => {
    expect(driveLabel("onedrive")).toBe("OneDrive or SharePoint");
    expect(driveLabel("other")).toBe("other");
    expect([sizeText(null), sizeText(500), sizeText(4096), sizeText(3 * 1024 * 1024)]).toEqual([
      "",
      "500 B",
      "4 KB",
      "3.0 MB",
    ]);
  });
});
