/**
 * InsightResult v1 (`contracts/insight_result.v1.json`, ADR-0082) as T-05 reads it (P3-T8a2, ADR-0090): the types of
 * the blocks this release renders (kpi, timeseries, chart, narrative) and the pure parts of rendering them.
 *
 * A run's insights are what its tool wrote, checked against the contract when the run ended. Nothing here trusts
 * them further: text stays text, figures are only formatted (never computed), a chart gets its data inline and
 * nothing else, and a block this release does not draw says so. The other block types arrive with P3-T8b.
 */
import { formatMoneyMinor, formatNumber, type TenantLocale } from "@dcs/ui";

import type { Tone } from "./mapping";

/** `INR_minor` (money in minor units of a currency), or a count, share or duration. */
export type Unit = string;
export type Interval = "day" | "week" | "month" | "quarter" | "year";
export type Importance = "low" | "medium" | "high" | "critical";

export interface Delta {
  value: number; // a share: 0.12 is +12 %
  period: "dod" | "wow" | "mom" | "qoq" | "yoy" | "period";
  good?: "up" | "down";
}

export interface KpiBlock {
  type: "kpi";
  label: string;
  value: number | null;
  unit: Unit;
  delta?: Delta;
  caption?: string;
}

export interface Point {
  t: string;
  v: number | null;
}

export interface TimeseriesBlock {
  type: "timeseries";
  title?: string;
  unit: Unit;
  interval: Interval;
  series: { name: string; points: Point[] }[];
}

/** The contract's subset of a Vega-Lite 5 unit spec: data inline only. */
export interface VegaLiteSpec {
  $schema?: string;
  title?: string;
  description?: string;
  width?: number | "container";
  height?: number;
  mark: string | { type: string; [option: string]: unknown };
  data: { values: Record<string, string | number | boolean | null>[] };
  encoding: Record<string, unknown>;
}

export interface ChartBlock {
  type: "chart";
  title?: string;
  spec: VegaLiteSpec;
}

export interface NarrativeBlock {
  type: "narrative";
  markdown: string;
}

export interface Block {
  type: string;
}

export interface Insight {
  id: string;
  title: string;
  summary?: string;
  importance: Importance;
  blocks: Block[];
  confidence?: number;
}

export const RENDERED = ["kpi", "timeseries", "chart", "narrative"] as const;

export function isKpi(block: Block): block is KpiBlock {
  return block.type === "kpi";
}
export function isTimeseries(block: Block): block is TimeseriesBlock {
  return block.type === "timeseries";
}
export function isChart(block: Block): block is ChartBlock {
  return block.type === "chart";
}
export function isNarrative(block: Block): block is NarrativeBlock {
  return block.type === "narrative";
}

/** Whether a stored insight has the shape this page reads (the API serves it as the tool wrote it). */
export function isInsight(value: unknown): value is Insight {
  if (typeof value !== "object" || value === null) return false;
  const v = value as Record<string, unknown>;
  return (
    typeof v.title === "string" &&
    Array.isArray(v.blocks) &&
    v.blocks.every((b) => typeof b === "object" && b !== null && typeof (b as Block).type === "string")
  );
}

const MONEY = /^([A-Z]{3})_minor$/;

export function currencyOf(unit: Unit): string | null {
  return MONEY.exec(unit)?.[1] ?? null;
}

/** Minor units → major units, for a chart's axis: presentation only, the tool computed the figure. */
export function majorUnits(value: number, currency: string): number {
  const digits = new Intl.NumberFormat("en", { style: "currency", currency }).resolvedOptions().maximumFractionDigits ?? 2;
  return value / 10 ** digits;
}

const DURATIONS: Record<string, [string, string]> = {
  days: ["day", "days"],
  hours: ["hour", "hours"],
  minutes: ["minute", "minutes"],
};

/**
 * One figure in its unit. `percent` and `ratio` are shares, as a delta is (0.12 → 12 %): the contract calls them
 * shares and gives no scale of its own (P3-Q7).
 */
export function formatValue(value: number | null, unit: Unit, locale: TenantLocale = {}): string {
  if (value === null || !Number.isFinite(value)) return "—";
  const currency = currencyOf(unit);
  if (currency) return formatMoneyMinor(value, currency, locale);
  if (unit === "percent" || unit === "ratio") {
    return new Intl.NumberFormat("en", { style: "percent", maximumFractionDigits: 1 }).format(value);
  }
  const duration = DURATIONS[unit];
  if (duration) return `${formatNumber(value, locale)} ${value === 1 ? duration[0] : duration[1]}`;
  return formatNumber(value, locale);
}

export function unitLabel(unit: Unit): string {
  const currency = currencyOf(unit);
  if (currency) return currency;
  if (unit === "percent" || unit === "ratio") return "%";
  return unit === "number" ? "" : unit;
}

const PERIODS: Record<Delta["period"], string> = {
  dod: "vs the day before",
  wow: "vs the week before",
  mom: "vs the month before",
  qoq: "vs the quarter before",
  yoy: "vs the year before",
  period: "vs the period before",
};

/** A delta as a chip: its sign, its size as a share and whether that way is good. */
export function deltaView(delta: Delta): { text: string; tone: Tone; period: string } {
  const pct = new Intl.NumberFormat("en", { style: "percent", maximumFractionDigits: 1, signDisplay: "exceptZero" });
  const better = delta.good === "down" ? delta.value < 0 : delta.value > 0;
  const tone: Tone = delta.value === 0 ? "neutral" : better ? "success" : "danger";
  return { text: pct.format(delta.value), tone, period: PERIODS[delta.period] };
}

const TIME_UNITS: Record<Interval, string> = {
  day: "yearmonthdate",
  week: "yearweek",
  month: "yearmonth",
  quarter: "yearquarter",
  year: "year",
};

/** A timeseries block drawn as a line chart: the same renderer and the same subset as a tool's own charts. */
export function timeseriesSpec(block: TimeseriesBlock): VegaLiteSpec {
  const currency = currencyOf(block.unit);
  const values = block.series.flatMap((s) =>
    s.points.map((p) => ({
      series: s.name,
      t: p.t,
      v: p.v === null ? null : currency ? majorUnits(p.v, currency) : p.v,
    })),
  );
  const share = block.unit === "percent" || block.unit === "ratio";
  const y: Record<string, unknown> = {
    field: "v",
    type: "quantitative",
    title: unitLabel(block.unit) || null,
    ...(share ? { axis: { format: "%" } } : {}),
  };
  const encoding: Record<string, unknown> = {
    x: { field: "t", type: "temporal", timeUnit: TIME_UNITS[block.interval], title: null },
    y,
    tooltip: [
      { field: "t", type: "temporal", timeUnit: TIME_UNITS[block.interval], title: "When" },
      { field: "v", type: "quantitative", title: block.series.length > 1 ? "Value" : block.series[0]?.name ?? "Value" },
    ],
  };
  if (block.series.length > 1) encoding.color = { field: "series", type: "nominal", title: null };
  return {
    width: "container",
    height: 240,
    mark: { type: "line", point: true, tooltip: true },
    data: { values },
    encoding,
  };
}

/**
 * A tool's chart as it is drawn: its own encoding and marks, inline data only (a `url`, which the contract already
 * refuses, could never reach the renderer), no `$schema`, and the container's width unless it set one.
 */
export function chartSpec(spec: VegaLiteSpec): VegaLiteSpec {
  const values = Array.isArray(spec.data?.values) ? spec.data.values : [];
  const { $schema: _schema, data: _data, ...rest } = spec;
  return { ...rest, width: spec.width ?? "container", height: spec.height ?? 240, data: { values } };
}

/** Words for a chart's screen-reader label. */
export function chartLabel(title: string | undefined, spec: VegaLiteSpec): string {
  return [title ?? spec.title, spec.description].filter(Boolean).join(": ") || "Chart";
}
