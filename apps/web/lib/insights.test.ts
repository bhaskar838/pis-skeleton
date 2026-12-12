import { describe, expect, it } from "vitest";

import {
  chartLabel,
  chartSpec,
  currencyOf,
  deltaView,
  formatValue,
  isInsight,
  majorUnits,
  timeseriesSpec,
  type TimeseriesBlock,
  unitLabel,
  type VegaLiteSpec,
} from "./insights";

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
