/**
 * InsightResult v1 (`contracts/insight_result.v1.json`, ADR-0082) as T-05 reads it (P3-T8a2, ADR-0090; every block
 * type since P3-T8b1, ADR-0105): the blocks' types and the pure parts of rendering them, and the links from an
 * insight's evidence and a table's record cells to D-07.
 *
 * A run's insights are what its tool wrote, checked against the contract when the run ended. Nothing here trusts
 * them further: text stays text, figures are only formatted (never computed), a chart gets its data inline and
 * nothing else, a link goes to D-07 only when the entity and ID have its shape, and a block no renderer knows says so.
 */
import { formatMoneyMinor, formatNumber, type TenantLocale } from "@dcs/ui";

import type { Tone } from "./ingest";
import { ENTITY_NAME, modelHref, RECORD_ID } from "./model";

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

export type Level = "low" | "medium" | "high";

/** A KPI inside a group or a segment: a kpi block without its type. */
export type KpiValue = Omit<KpiBlock, "type">;

export interface KpiGroupBlock {
  type: "kpi_group";
  title?: string;
  items: KpiValue[];
}

export type Cell = string | number | boolean | null;
export type ColumnKind = "text" | "number" | "money" | "percent" | "date" | "record";

export interface TableColumn {
  key: string;
  label: string;
  kind: ColumnKind;
  unit?: Unit;
  /** For kind record: the CBM entity whose ID the cell holds. */
  entity?: string;
}

export interface TableBlock {
  type: "table";
  title?: string;
  columns: TableColumn[];
  rows: Record<string, Cell>[];
  total_rows?: number;
}

export interface Segment {
  id?: string;
  name: string;
  size: number;
  share?: number;
  description?: string;
  metrics?: KpiValue[];
}

export interface SegmentListBlock {
  type: "segment_list";
  title?: string;
  segments: Segment[];
}

export interface ForecastPoint {
  t: string;
  v: number;
  lower: number;
  upper: number;
}

export interface ForecastBlock {
  type: "forecast";
  title?: string;
  unit: Unit;
  interval: Interval;
  history: Point[];
  forecast: ForecastPoint[];
  interval_level: number;
}

export interface Anomaly {
  t?: string;
  label: string;
  value?: number;
  expected?: number;
  severity: Level;
  explanation?: string;
}

export interface AnomalyListBlock {
  type: "anomaly_list";
  title?: string;
  unit?: Unit;
  anomalies: Anomaly[];
}

export interface RecommendationBlock {
  type: "recommendation";
  title: string;
  text: string;
  priority: Level;
  impact?: string;
}

export interface ProposalBlock {
  type: "action_proposal";
  /** The proposal's ID in the result (`key` once kept). */
  proposal_id: string;
}

export type EvidenceOp = "eq" | "ne" | "gt" | "gte" | "lt" | "lte" | "in";

export interface Evidence {
  entity: string;
  label?: string;
  ids?: string[];
  filter?: { field: string; op: EvidenceOp; value: string | number | boolean | (string | number)[] }[];
}

export interface Insight {
  id: string;
  title: string;
  summary?: string;
  importance: Importance;
  blocks: Block[];
  evidence?: Evidence[];
  confidence?: number;
}

export const RENDERED = [
  "kpi",
  "kpi_group",
  "timeseries",
  "table",
  "chart",
  "segment_list",
  "forecast",
  "anomaly_list",
  "recommendation",
  "narrative",
  "action_proposal",
] as const;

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
export function isKpiGroup(block: Block): block is KpiGroupBlock {
  return block.type === "kpi_group";
}
export function isTable(block: Block): block is TableBlock {
  return block.type === "table";
}
export function isSegmentList(block: Block): block is SegmentListBlock {
  return block.type === "segment_list";
}
export function isForecast(block: Block): block is ForecastBlock {
  return block.type === "forecast";
}
export function isAnomalyList(block: Block): block is AnomalyListBlock {
  return block.type === "anomaly_list";
}
export function isRecommendation(block: Block): block is RecommendationBlock {
  return block.type === "recommendation";
}
export function isProposal(block: Block): block is ProposalBlock {
  return block.type === "action_proposal";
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

// ---------------------------------------------------------------- tables, segments, anomalies (P3-T8b1)

/** A record's page in D-07, when the entity and the ID have the shapes D-07 takes; else no link. */
export function recordHref(entity: string | undefined, id: unknown): string | null {
  if (!entity || !ENTITY_NAME.test(entity) || typeof id !== "string" || !RECORD_ID.test(id)) return null;
  return `/studio/model/${entity}/${id.toLowerCase()}`;
}

/** One table cell as text, by its column's kind; a figure only formatted. */
export function cellText(value: Cell, column: TableColumn, locale: TenantLocale = {}): string {
  if (value === null) return "—";
  if (typeof value === "boolean") return value ? "Yes" : "No";
  if (typeof value === "number") {
    if (column.kind === "money") return formatValue(value, column.unit && currencyOf(column.unit) ? column.unit : "number", locale);
    if (column.kind === "percent") return formatValue(value, "percent", locale);
    return formatValue(value, column.unit ?? "number", locale);
  }
  return value;
}

export function isNumeric(column: TableColumn): boolean {
  return column.kind === "number" || column.kind === "money" || column.kind === "percent";
}

/** "Showing 20 of 1,234 rows" when the rows are a sample. */
export function sampleText(block: TableBlock, locale: TenantLocale = {}): string | null {
  const total = block.total_rows;
  if (total === undefined || total <= block.rows.length) return null;
  return `Showing ${formatNumber(block.rows.length, locale)} of ${formatNumber(total, locale)} rows`;
}

const SEVERITY: Record<Level, Tone> = { low: "neutral", medium: "warning", high: "danger" };
const PRIORITY: Record<Level, Tone> = { low: "neutral", medium: "primary", high: "warning" };

export function severityTone(level: Level): Tone {
  return SEVERITY[level] ?? "neutral";
}

export function priorityTone(level: Level): Tone {
  return PRIORITY[level] ?? "neutral";
}

/** 0.8 → "80% prediction interval". */
export function intervalText(level: number): string {
  return `${new Intl.NumberFormat("en", { style: "percent", maximumFractionDigits: 1 }).format(level)} prediction interval`;
}

/** A forecast drawn as lines: the history, the forecast and its interval's bounds (dashed), in one renderer. */
export function forecastSpec(block: ForecastBlock): VegaLiteSpec {
  const currency = currencyOf(block.unit);
  const shown = (v: number | null) => (v === null ? null : currency ? majorUnits(v, currency) : v);
  const values = [
    ...block.history.map((p) => ({ t: p.t, v: shown(p.v), part: "History" })),
    ...block.forecast.flatMap((p) => [
      { t: p.t, v: shown(p.v), part: "Forecast" },
      { t: p.t, v: shown(p.lower), part: "Lower bound" },
      { t: p.t, v: shown(p.upper), part: "Upper bound" },
    ]),
  ];
  const share = block.unit === "percent" || block.unit === "ratio";
  const parts = ["History", "Forecast", "Lower bound", "Upper bound"];
  return {
    width: "container",
    height: 240,
    mark: { type: "line", tooltip: true },
    data: { values },
    encoding: {
      x: { field: "t", type: "temporal", timeUnit: TIME_UNITS[block.interval], title: null },
      y: { field: "v", type: "quantitative", title: unitLabel(block.unit) || null, ...(share ? { axis: { format: "%" } } : {}) },
      color: { field: "part", type: "nominal", title: null, scale: { domain: parts } },
      strokeDash: {
        field: "part",
        type: "nominal",
        legend: null,
        scale: { domain: parts, range: [[1, 0], [6, 3], [2, 3], [2, 3]] },
      },
    },
  };
}

// ---------------------------------------------------------------- evidence (D-07)

const OP_WORDS: Record<EvidenceOp, string> = {
  eq: "is",
  ne: "is not",
  gt: "above",
  gte: "at least",
  lt: "below",
  lte: "at most",
  in: "is one of",
};
/** D-07's operators for the evidence's; `in` has none, so such a filter is shown in words only. */
const D07_OPS: Partial<Record<EvidenceOp, string>> = { eq: "eq", ne: "ne", gt: "gt", gte: "ge", lt: "lt", lte: "le" };
export const EVIDENCE_LINKS = 10;

export interface EvidenceView {
  label: string;
  /** Each record's page, at most `EVIDENCE_LINKS`. */
  records: { id: string; href: string }[];
  more: number;
  /** The filter in words, and D-07's page with it when D-07 can filter so. */
  filter: { text: string; href: string | null } | null;
}

function valueText(value: string | number | boolean | (string | number)[]): string {
  if (Array.isArray(value)) return value.join(", ");
  return typeof value === "boolean" ? (value ? "yes" : "no") : String(value);
}

/** An insight's evidence as links into D-07: each record by ID, or the entity's page filtered as the tool said. */
export function evidenceView(evidence: Evidence): EvidenceView {
  const entity = ENTITY_NAME.test(evidence.entity) ? evidence.entity : null;
  const ids = evidence.ids ?? [];
  const records = ids
    .map((id) => ({ id, href: recordHref(evidence.entity, id) }))
    .filter((r): r is { id: string; href: string } => r.href !== null)
    .slice(0, EVIDENCE_LINKS);
  const filters = evidence.filter ?? [];
  let filter: EvidenceView["filter"] = null;
  if (filters.length > 0) {
    const text = filters.map((f) => `${f.field.replaceAll("_", " ")} ${OP_WORDS[f.op] ?? f.op} ${valueText(f.value)}`).join(", ");
    const linkable = entity !== null && filters.every((f) => D07_OPS[f.op] && !Array.isArray(f.value));
    const href = linkable ? modelHref(entity, filters.map((f) => `${f.field}:${D07_OPS[f.op]}:${String(f.value)}`)) : null;
    filter = { text, href };
  }
  const label =
    evidence.label ??
    (ids.length > 0 ? `${formatNumber(ids.length)} ${evidence.entity.replaceAll("_", " ")} ${ids.length === 1 ? "record" : "records"}` : `${evidence.entity.replaceAll("_", " ")} records`);
  return { label, records, more: Math.max(0, ids.length - records.length), filter };
}

// ---------------------------------------------------------------- action proposals (P3-T8b1)

/** The proposals an insight's blocks show, by key: the page lists the others on their own (P3-T8c1). */
export function proposalKeys(insights: Insight[]): Set<string> {
  return new Set(insights.flatMap((i) => i.blocks.filter(isProposal).map((b) => b.proposal_id)));
}

/** "Level 4: needs two approvers"; the decision itself is P3-T8c's. */
export function governanceText(level: number): string {
  if (level >= 4) return `Level ${level}: needs two approvers`;
  if (level <= 0) return "Level 0: for information";
  return `Level ${level}`;
}

/** A proposal's payload, each value as the tool wrote it, shown as text. */
export function payloadRows(payload: unknown): { key: string; value: string }[] {
  if (typeof payload !== "object" || payload === null || Array.isArray(payload)) return [];
  return Object.entries(payload as Record<string, unknown>).map(([key, v]) => {
    const text = typeof v === "string" ? v : JSON.stringify(v) ?? "";
    return { key, value: text.length > 200 ? `${text.slice(0, 199)}…` : text };
  });
}
