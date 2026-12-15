import { describe, expect, it } from "vitest";

import { durationText, isActive, paramRows, reasonText, RUN_ID, runHref, statusView, TOOL_ID, triggerText } from "./toolkit";

describe("tool runs in words", () => {
  it("names every status and keeps an unknown one as it is", () => {
    expect(statusView("succeeded")).toEqual({ label: "Succeeded", tone: "success" });
    expect(statusView("needs_data")).toEqual({ label: "Needs more data", tone: "warning" });
    expect(statusView("timed_out").tone).toBe("danger");
    expect(statusView("paused")).toEqual({ label: "paused", tone: "neutral" });
    expect(["queued", "running", "succeeded", "failed"].map(isActive)).toEqual([true, true, false, false]);
  });

  it("explains reason codes, never the tool's words", () => {
    expect(reasonText("timeout")).toMatch(/time limit/);
    expect(reasonText("invalid_result")).toMatch(/nothing of it was kept/);
    // a run the organisation was not entitled to (ADR-0094)
    expect(reasonText("entitlement_not_activated")).toMatch(/not in your organisation's toolkit/);
    expect(reasonText("entitlement_paused")).toMatch(/paused/);
    expect(reasonText("entitlement_outside_pin")).toMatch(/another version/);
    expect(reasonText("sandbox_unavailable")).toMatch(/No sandbox/);
    expect(reasonText("something_new")).toBe("The run ended with the reason “something_new”.");
    expect(reasonText(null)).toBeNull();
    expect(reasonText(undefined)).toBeNull();
  });

  it("formats triggers, durations and parameters", () => {
    expect(triggerText("manual")).toBe("started by hand");
    expect(triggerText("webhook")).toBe("webhook");
    expect(durationText(1.5)).toBe("1.5 s");
    expect(durationText(42.4)).toBe("42 s");
    expect(durationText(125)).toBe("2 min 5 s");
    expect(durationText(null)).toBeNull();
    expect(paramRows({ months: 6, region: "south", tags: ["a"] })).toEqual([
      ["months", "6"],
      ["region", "south"],
      ["tags", '["a"]'],
    ]);
  });

  it("knows a tool's and a run's IDs and links a run's page", () => {
    expect(TOOL_ID.test("ref.revenue_by_month")).toBe(true);
    expect(TOOL_ID.test("../etc")).toBe(false);
    expect(RUN_ID.test(`run_${"a".repeat(32)}`)).toBe(true);
    expect(RUN_ID.test("run_1")).toBe(false);
    expect(runHref("ref.echo", "run_x")).toBe("/toolkit/tools/ref.echo/runs/run_x");
  });
});
