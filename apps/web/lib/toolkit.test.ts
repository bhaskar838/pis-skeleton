import { describe, expect, it } from "vitest";

import {
  ARTIFACT_KEY,
  downloadHref,
  durationText,
  isActive,
  levelTone,
  logTime,
  paramRows,
  reasonText,
  RUN_ID,
  requestedRunHref,
  runHref,
  STARTING_MS,
  statusView,
  stillStarting,
  TOOL_ID,
  triggerText,
} from "./toolkit";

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
    expect(reasonText("entitlement_minutes_spent")).toMatch(/used this month's sandbox minutes/);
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

  it("waits a while for a run just asked for, which the runner records moments after the API accepts it", () => {
    const now = 1_800_000_000_000;
    expect(requestedRunHref("ref.echo", "run_x", now)).toBe(`/toolkit/tools/ref.echo/runs/run_x?requested=${now}`);
    expect(stillStarting(String(now), now)).toBe(true);
    expect(stillStarting(String(now - STARTING_MS + 1), now)).toBe(true);
    // too long ago, from a clock far ahead, missing or not a time: there is no such run
    expect(stillStarting(String(now - STARTING_MS), now)).toBe(false);
    expect(stillStarting(String(now + 60_000), now)).toBe(false);
    expect(stillStarting(undefined, now)).toBe(false);
    expect(stillStarting(["1", "2"], now)).toBe(false);
    expect(stillStarting("1e12", now)).toBe(false);
    expect(stillStarting("-5", now)).toBe(false);
  });

  it("links a kept file's download through the app's own route, by a key data-api accepts", () => {
    expect(ARTIFACT_KEY.test("revenue_table")).toBe(true);
    expect(ARTIFACT_KEY.test("model.card-v2")).toBe(true);
    expect(ARTIFACT_KEY.test("../x")).toBe(false);
    expect(ARTIFACT_KEY.test("a/b")).toBe(false);
    expect(ARTIFACT_KEY.test("k".repeat(65))).toBe(false);
    expect(downloadHref("run_x", "main")).toBe("/api/tool-runs/run_x/files/main");
  });

  it("shows a log line's level and time", () => {
    expect(levelTone("error")).toBe("danger");
    expect(levelTone("warning")).toBe("warning");
    expect(levelTone("debug")).toBe("neutral");
    expect(levelTone("loud")).toBe("neutral");
    expect(logTime("2026-12-12T09:00:03.120000+00:00")).toBe("09:00:03");
    expect(logTime("2026-12-12T14:30:00+05:30")).toBe("09:00:00");
    expect(logTime("not a time")).toBe("—");
  });
});
