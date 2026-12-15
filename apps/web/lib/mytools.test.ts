import { describe, expect, it } from "vitest";

import { cronText, defaultParams, paramFields, parseParams, readParams, scheduleLine } from "./mytools";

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

  it("says that scheduled runs are not on yet", () => {
    expect(scheduleLine("0 6 * * *")).toBe(
      "Every day at 06:00, once scheduled runs are switched on. Until then, start its runs here.",
    );
    expect(scheduleLine(null)).toBe("Runs only when someone starts it.");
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
