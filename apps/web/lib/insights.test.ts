import { describe, expect, it } from "vitest";

import {
  cellText,
  chartLabel,
  chartSpec,
  currencyOf,
  deltaView,
  EVIDENCE_LINKS,
  evidenceView,
  type ForecastBlock,
  forecastSpec,
  formatValue,
  governanceText,
  intervalText,
  isInsight,
  isNumeric,
  majorUnits,
  payloadRows,
  recordHref,
  sampleText,
  type TableBlock,
  type TableColumn,
  timeseriesSpec,
  type TimeseriesBlock,
  unitLabel,
  type VegaLiteSpec,
} from "./insights";

const ID = "0193A5C2-D1E0-7C3B-9F2A-4D6E8B0C1F23";

describe("InsightResult figures", () => {
  it("formats each unit, money in minor units of its currency", () => {
    expect(currencyOf("INR_minor")).toBe("INR");
    expect(currencyOf("count")).toBeNull();
    expect(formatValue(900000, "INR_minor")).toBe("₹9,000.00");
    expect(formatValue(123456789, "INR_minor")).toBe("₹12,34,567.89"); // Indian grouping for rupees
    expect(formatValue(1050, "GBP_minor")).toBe("£10.50");
    expect(formatValue(1234, "count")).toBe("1,234");
    expect(formatValue(0.125, "percent")).toBe("12.5%");
    expect(formatValue(0.5, "ratio")).toBe("50%");
    expect(formatValue(1, "days")).toBe("1 day");
    expect(formatValue(3, "hours")).toBe("3 hours");
    expect(formatValue(null, "count")).toBe("—");
    expect(formatValue(Number.NaN, "count")).toBe("—");
    expect(majorUnits(900000, "INR")).toBe(9000);
    expect(majorUnits(500, "JPY")).toBe(500); // no minor unit
    expect([unitLabel("INR_minor"), unitLabel("percent"), unitLabel("number"), unitLabel("days")]).toEqual([
      "INR",
      "%",
      "",
      "days",
    ]);
  });

  it("says which way a change went and whether that way is good", () => {
    expect(deltaView({ value: 0.12, period: "mom" })).toEqual({ text: "+12%", tone: "success", period: "vs the month before" });
    expect(deltaView({ value: -0.05, period: "yoy" }).tone).toBe("danger");
    expect(deltaView({ value: -0.05, period: "wow", good: "down" }).tone).toBe("success"); // e.g. churn
    expect(deltaView({ value: 0, period: "period" })).toEqual({ text: "0%", tone: "neutral", period: "vs the period before" });
  });

  it("reads only insights with a title and typed blocks", () => {
    expect(isInsight({ title: "Revenue", blocks: [{ type: "kpi" }] })).toBe(true);
    expect(isInsight({ title: "Revenue", blocks: [{}] })).toBe(false);
    expect(isInsight({ blocks: [] })).toBe(false);
    expect(isInsight(null)).toBe(false);
    expect(isInsight("Revenue")).toBe(false);
  });
});

describe("charts", () => {
  const series: TimeseriesBlock = {
    type: "timeseries",
    title: "Revenue",
    unit: "INR_minor",
    interval: "month",
    series: [{ name: "Revenue", points: [{ t: "2026-10-01", v: 400000 }, { t: "2026-11-01", v: null }] }],
  };

  it("draws a timeseries as a line in major units, a colour per series only when there are several", () => {
    const spec = timeseriesSpec(series);
    expect(spec.data.values).toEqual([
      { series: "Revenue", t: "2026-10-01", v: 4000 },
      { series: "Revenue", t: "2026-11-01", v: null },
    ]);
    expect(spec.mark).toEqual({ type: "line", point: true, tooltip: true });
    expect(spec.encoding.x).toEqual({ field: "t", type: "temporal", timeUnit: "yearmonth", title: null });
    expect(spec.encoding.y).toEqual({ field: "v", type: "quantitative", title: "INR" });
    expect(spec.encoding.color).toBeUndefined();
    const two = timeseriesSpec({
      ...series,
      unit: "percent",
      interval: "week",
      series: [...series.series, { name: "Target", points: [{ t: "2026-10-01", v: 0.5 }] }],
    });
    expect(two.encoding.color).toEqual({ field: "series", type: "nominal", title: null });
    expect(two.encoding.y).toMatchObject({ axis: { format: "%" } });
    expect(two.data.values.at(-1)).toEqual({ series: "Target", t: "2026-10-01", v: 0.5 }); // shares stay shares
  });

  it("gives a tool's chart its inline data only, without $schema, at the container's width", () => {
    const spec = {
      $schema: "https://vega.github.io/schema/vega-lite/v5.json",
      title: "By channel",
      mark: "bar",
      data: { values: [{ channel: "web", n: 3 }], url: "https://evil.example/x.json" },
      encoding: { x: { field: "channel", type: "nominal" }, y: { field: "n", type: "quantitative" } },
    } as unknown as VegaLiteSpec;
    const drawn = chartSpec(spec);
    expect(drawn).toEqual({
      title: "By channel",
      mark: "bar",
      width: "container",
      height: 240,
      data: { values: [{ channel: "web", n: 3 }] },
      encoding: spec.encoding,
    });
    expect(JSON.stringify(drawn)).not.toContain("evil");
    expect(chartSpec({ ...spec, width: 400, data: { url: "x" } } as unknown as VegaLiteSpec)).toMatchObject({
      width: 400,
      data: { values: [] },
    });
    expect(chartLabel(undefined, { ...spec, description: "Orders by channel" })).toBe("By channel: Orders by channel");
    expect(chartLabel("Mine", spec)).toBe("Mine");
    expect(chartLabel(undefined, { mark: "bar", data: { values: [] }, encoding: {} })).toBe("Chart");
  });
});

describe("Tables, forecasts, evidence and proposals (P3-T8b1)", () => {
  it("links a record to D-07 only when the entity and the ID have D-07's shapes", () => {
    expect(recordHref("party", ID)).toBe(`/studio/model/party/${ID.toLowerCase()}`);
    expect(recordHref(undefined, ID)).toBeNull();
    expect(recordHref("Party", ID)).toBeNull();
    expect(recordHref("../admin", ID)).toBeNull();
    expect(recordHref("party", "javascript:alert(1)")).toBeNull();
    expect(recordHref("party", 42)).toBeNull();
  });

  it("writes each cell by its column's kind, figures only formatted", () => {
    const col = (kind: TableColumn["kind"], unit?: string): TableColumn => ({ key: "k", label: "K", kind, unit });
    expect(cellText(5120000, col("money", "INR_minor"))).toBe("₹51,200.00");
    expect(cellText(0.106, col("percent"))).toBe("10.6%");
    expect(cellText(1240, col("number"))).toBe("1,240");
    expect(cellText(18, col("number", "days"))).toBe("18 days");
    expect(cellText(null, col("text"))).toBe("—");
    expect(cellText(true, col("text"))).toBe("Yes");
    expect(cellText("<b>x</b>", col("text"))).toBe("<b>x</b>");
    expect(cellText(7, col("money", "count"))).toBe("7"); // not money after all
    expect([isNumeric(col("money")), isNumeric(col("percent")), isNumeric(col("date")), isNumeric(col("record"))]).toEqual([
      true,
      true,
      false,
      false,
    ]);
  });

  it("says when a table's rows are a sample", () => {
    const table: TableBlock = { type: "table", columns: [], rows: [{}, {}] };
    expect(sampleText(table)).toBeNull();
    expect(sampleText({ ...table, total_rows: 2 })).toBeNull();
    expect(sampleText({ ...table, total_rows: 1240 })).toBe("Showing 2 of 1,240 rows");
  });

  it("draws a forecast's history, forecast and bounds as lines in major units", () => {
    const block: ForecastBlock = {
      type: "forecast",
      unit: "INR_minor",
      interval: "month",
      interval_level: 0.8,
      history: [{ t: "2025-12", v: 3920000 }],
      forecast: [{ t: "2026-01", v: 4010000, lower: 3700000, upper: 4300000 }],
    };
    const spec = forecastSpec(block);
    expect((spec.data as { values: unknown[] }).values).toEqual([
      { t: "2025-12", v: 39200, part: "History" },
      { t: "2026-01", v: 40100, part: "Forecast" },
      { t: "2026-01", v: 37000, part: "Lower bound" },
      { t: "2026-01", v: 43000, part: "Upper bound" },
    ]);
    expect(spec.mark).toEqual({ type: "line", tooltip: true });
    expect(JSON.stringify(spec)).not.toMatch(/"url"|"expr"|"signal"/);
    expect(intervalText(0.8)).toBe("80% prediction interval");
    expect(intervalText(0.955)).toBe("95.5% prediction interval");
  });

  it("links evidence into D-07: at most ten records, and a filter D-07 can apply", () => {
    const ids = Array.from({ length: 12 }, (_, i) => ID.replace(/23$/, String(i).padStart(2, "0")));
    const many = evidenceView({ entity: "party", ids });
    expect(many.label).toBe("12 party records");
    expect(many.records).toHaveLength(EVIDENCE_LINKS);
    expect(many.more).toBe(2);
    expect(many.filter).toBeNull();

    const one = evidenceView({ entity: "invoice_line", ids: [ID, "not-an-id"] });
    expect(one.label).toBe("2 invoice line records");
    expect(one.records).toEqual([{ id: ID, href: `/studio/model/invoice_line/${ID.toLowerCase()}` }]);
    expect(one.more).toBe(1);

    const filtered = evidenceView({
      entity: "invoice",
      label: "Invoices issued this year",
      filter: [
        { field: "issued_at", op: "gte", value: "2024-12-01" },
        { field: "paid", op: "eq", value: false },
      ],
    });
    expect(filtered.label).toBe("Invoices issued this year");
    expect(filtered.filter).toEqual({
      text: "issued at at least 2024-12-01, paid is no",
      href: "/studio/model/invoice?filter=issued_at%3Age%3A2024-12-01&filter=paid%3Aeq%3Afalse",
    });

    // `in`, and any filter on a name D-07 would not take, are words only
    expect(evidenceView({ entity: "invoice", filter: [{ field: "status", op: "in", value: ["open", "overdue"] }] }).filter).toEqual({
      text: "status is one of open, overdue",
      href: null,
    });
    expect(evidenceView({ entity: "../x", filter: [{ field: "a", op: "eq", value: 1 }] }).filter?.href).toBeNull();
  });

  it("names a proposal's governance level and lists its payload as text", () => {
    expect(governanceText(2)).toBe("Level 2");
    expect(governanceText(4)).toBe("Level 4: needs two approvers");
    expect(governanceText(0)).toBe("Level 0: for information");
    expect(payloadRows({ channel: "email", days: 30, to: ["a", "b"], html: "<script>x</script>" })).toEqual([
      { key: "channel", value: "email" },
      { key: "days", value: "30" },
      { key: "to", value: '["a","b"]' },
      { key: "html", value: "<script>x</script>" },
    ]);
    expect(payloadRows({ long: "x".repeat(300) })[0]?.value).toHaveLength(200);
    expect(payloadRows(["a"])).toEqual([]);
    expect(payloadRows(null)).toEqual([]);
  });
});
