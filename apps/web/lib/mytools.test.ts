import { describe, expect, it } from "vitest";

import type { ToolSchedule } from "@dcs/api-client";

import {
  cronProblem,
  cronText,
  defaultParams,
  draftOf,
  minutesView,
  paramFields,
  parseParams,
  readParams,
  type ScheduleDraft,
  scheduleChange,
  scheduleText,
} from "./mytools";

const KOLKATA: ToolSchedule = { kind: "default", cron: "0 6 * * *", timezone: "Asia/Kolkata", blocked: null };
const DRAFT: ScheduleDraft = draftOf(KOLKATA);

const MONTHS = { type: "object", properties: { months: { type: "integer", default: 12, minimum: 1, maximum: 60 } } };

describe("T-04 schedules", () => {
  it.each([
    ["0 6 * * *", "Every day at 06:00"],
    ["30 18 * * 1-5", "Every weekday at 18:30"],
    ["0 9 * * 1", "Every Monday at 09:00"],
    ["0 9 * * 7", "Every Sunday at 09:00"],
    ["15 2 1 * *", "On day 1 of every month at 02:15"],
    ["5 * * * *", "Every hour at 05 minutes past"],
    ["*/15 * * * *", "On the schedule */15 * * * *"],
    ["0 6 * 1 *", "On the schedule 0 6 * 1 *"],
    ["0 24 * * *", "On the schedule 0 24 * * *"],
    ["0 6 32 * *", "On the schedule 0 6 32 * *"],
  ])("%s", (cron, words) => {
    expect(cronText(cron)).toBe(words);
  });

  it("says what runs when, whose schedule it is, and why one waits", () => {
    expect(scheduleText(KOLKATA, false)).toBe("Every day at 06:00 (Asia/Kolkata), the tool's own schedule.");
    expect(scheduleText({ ...KOLKATA, kind: "custom", cron: "30 7 * * 1-5" }, true)).toBe(
      "Every weekday at 07:30 (Asia/Kolkata), your schedule. Paused with the tool.",
    );
    expect(scheduleText({ ...KOLKATA, cron: null }, false)).toBe("Runs only when someone starts it.");
    expect(scheduleText({ ...KOLKATA, kind: "off", cron: null }, false)).toBe(
      "No scheduled runs: it runs when someone starts it.",
    );
    expect(scheduleText({ ...KOLKATA, blocked: "needs_params" }, false)).toMatch(/^Scheduled runs wait: this version needs/);
    expect(scheduleText({ ...KOLKATA, cron: null, blocked: "invalid_cron" }, false)).toBe(
      "Scheduled runs wait: the tool's own schedule is out of range.",
    );
  });

  it.each([
    ["30 7 * * *", { repeat: "daily", time: "07:30" }],
    ["30 7 * * 1-5", { repeat: "weekdays", time: "07:30" }],
    ["0 18 * * 5", { repeat: "weekly", time: "18:00", weekday: "5" }],
    ["15 2 28 * *", { repeat: "monthly", time: "02:15", day: "28" }],
    ["45 * * * *", { repeat: "hourly", minute: "45" }],
    ["0 9 * * 1,3", { repeat: "cron", cron: "0 9 * * 1,3" }],
    ["0 9 1 1 *", { repeat: "cron" }],
  ])("opens %s as the editor builds it", (cron, expected) => {
    expect(draftOf({ ...KOLKATA, kind: "custom", cron })).toMatchObject({ kind: "custom", cron, ...expected });
  });

  it("opens the tool's own schedule and none with the editor's defaults", () => {
    expect(DRAFT).toEqual({ kind: "default", repeat: "daily", time: "06:00", minute: "0", weekday: "1", day: "1", cron: "" });
    expect(draftOf({ ...KOLKATA, kind: "off", cron: null }).kind).toBe("off");
  });

  it.each<[Partial<ScheduleDraft>, string]>([
    [{ repeat: "daily", time: "07:05" }, "5 7 * * *"],
    [{ repeat: "weekdays", time: "18:30" }, "30 18 * * 1-5"],
    [{ repeat: "weekly", time: "00:00", weekday: "0" }, "0 0 * * 0"],
    [{ repeat: "monthly", time: "23:59", day: "31" }, "59 23 31 * *"],
    [{ repeat: "hourly", minute: "7" }, "7 * * * *"],
    [{ repeat: "cron", cron: "  0   6 * * 1,3 " }, "0 6 * * 1,3"],
  ])("builds %o as %s", (draft, cron) => {
    expect(scheduleChange({ ...DRAFT, kind: "custom", ...draft })).toEqual({ change: { kind: "custom", cron } });
  });

  it("asks for the tool's own schedule or none without a cron, and refuses what the API would", () => {
    expect(scheduleChange(DRAFT)).toEqual({ change: { kind: "default" } });
    expect(scheduleChange({ ...DRAFT, kind: "off", cron: "0 6 * * *" })).toEqual({ change: { kind: "off" } });
    const custom = { ...DRAFT, kind: "custom" as const };
    expect(scheduleChange({ ...custom, time: "" })).toEqual({ error: "Choose a time of day." });
    expect(scheduleChange({ ...custom, repeat: "hourly", minute: "60" })).toEqual({ error: "Choose a minute from 0 to 59." });
    expect(scheduleChange({ ...custom, repeat: "cron", cron: "*/5 * * * *" })).toEqual({
      error: "A schedule runs at most once an hour: give its minute as one number.",
    });
  });

  it.each([
    ["0 6 * * *", null],
    ["0 6-18/2 1,15 * 1-5", null],
    ["0 6 * *", "A schedule has five fields: minute, hour, day of the month, month and day of the week."],
    ["0 24 * * *", "The hour field takes 0 to 23."],
    ["0 6 * * 7", "The day of the week field takes 0 to 6."],
    ["0 6 0 * *", "The day of the month field takes 1 to 31."],
    ["0 18-6 * * *", "A range in the hour field runs from low to high."],
    ["0 */0 * * *", "A step in the hour field is at least 1."],
    ["0 6 * jan *", "The month field is not a number, a range, a list or *."],
    ["* 6 * * *", "A schedule runs at most once an hour: give its minute as one number."],
    [`0 6 * * ${"1,".repeat(30)}1`, "A schedule is at most 64 characters."],
  ])("checks %s as control-api does", (cron, problem) => {
    expect(cronProblem(cron)).toBe(problem);
  });
});

describe("T-04 sandbox minutes", () => {
  it("counts them against the quota and warns from 80%", () => {
    expect(minutesView(2.5, 3000)).toEqual({ text: "2.5 of 3000 sandbox minutes used this month (UTC)", notice: null });
    expect(minutesView(2399.9, 3000).notice).toBeNull();
    expect(minutesView(2400, 3000).notice?.tone).toBe("warning");
    expect(minutesView(3000, 3000).notice?.tone).toBe("danger");
    expect(minutesView(0, 0).notice?.tone).toBe("danger"); // a quota of 0 refuses every run
    expect(minutesView(0.5, 1).text).toBe("0.5 of 1 sandbox minute used this month (UTC)");
  });
});

describe("T-04 run form", () => {
  it("draws a field for each plain property", () => {
    const schema = {
      type: "object",
      additionalProperties: false,
      required: ["region"],
      properties: {
        months: MONTHS.properties.months,
        region: { type: "string", enum: ["north", "south"], title: "Region", description: "Where to look." },
        note: { type: "string", maxLength: 20, default: "hello" },
        since: { type: "string", format: "date" },
        share: { type: "number", minimum: 0, maximum: 1 },
        compare: { type: "boolean", default: true },
      },
    };
    const { fields, simple } = paramFields(schema);
    expect(simple).toBe(true);
    expect(fields.map((f) => [f.name, f.kind, f.label, f.required, f.defaultValue])).toEqual([
      ["months", "integer", "Months", false, "12"],
      ["region", "select", "Region", true, null],
      ["note", "text", "Note", false, "hello"],
      ["since", "date", "Since", false, null],
      ["share", "number", "Share", false, null],
      ["compare", "boolean", "Compare", false, true],
    ]);
    expect(fields[1]).toMatchObject({ options: ["north", "south"], description: "Where to look." });
    expect(fields[0]).toMatchObject({ min: 1, max: 60 });
    expect(fields[2]).toMatchObject({ maxLength: 20 });
  });

  it("asks for JSON when a property is not a plain one", () => {
    for (const odd of [
      { type: "object", properties: { tags: { type: "array", items: { type: "string" } } } },
      { type: "object", properties: { range: { type: "object" } } },
      { type: "object", properties: { level: { enum: [1, 2] } } },
      { type: "object", properties: { pick: { oneOf: [{ type: "string" }, { type: "integer" }] } } },
      { type: "object", properties: { ref: { $ref: "#/$defs/x" } } },
      { type: "array" },
    ]) {
      expect(paramFields(odd)).toEqual({ fields: [], simple: false });
    }
    expect(paramFields({})).toEqual({ fields: [], simple: true }); // no parameters at all
    expect(paramFields({ type: "object" })).toEqual({ fields: [], simple: true });
    expect(defaultParams({ type: "object", properties: { a: { default: [1] }, b: { type: "string" } } })).toEqual({
      a: [1],
    });
  });

  it("reads the form's values as parameters, or says what is wrong", () => {
    const { fields } = paramFields({
      type: "object",
      required: ["region"],
      properties: {
        months: MONTHS.properties.months,
        region: { type: "string", enum: ["north", "south"] },
        note: { type: "string", maxLength: 5 },
        share: { type: "number" },
        compare: { type: "boolean" },
      },
    });
    expect(readParams(fields, { months: "24", region: "north", note: "", share: "0.5", compare: true })).toEqual({
      params: { months: 24, region: "north", share: 0.5, compare: true },
      errors: {},
    });
    expect(readParams(fields, { months: "2.5", region: "", note: "too long", share: "x", compare: false })).toEqual({
      params: { compare: false },
      errors: {
        months: "A whole number.",
        region: "Required.",
        note: "At most 5 characters.",
        share: "A number.",
      },
    });
    expect(readParams(fields, { months: "0", region: "east" }).errors).toEqual({
      months: "At least 1.",
      region: "Choose one of the options.",
    });
    expect(readParams(fields, { months: "61", region: "south" }).errors).toEqual({ months: "At most 60." });
  });

  it("reads the JSON form", () => {
    expect(parseParams('{"months": 3}')).toEqual({ params: { months: 3 } });
    expect(parseParams("  ")).toEqual({ params: {} });
    expect(parseParams("[1]")).toEqual({ error: "The parameters must be a JSON object." });
    expect(parseParams("{")).toEqual({ error: "The parameters are not valid JSON." });
    expect(parseParams(`{"a": "${"x".repeat(16_000)}"}`)).toEqual({
      error: "The parameters are longer than 16000 characters.",
    });
  });
});
