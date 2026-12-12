/**
 * One insight of a run (InsightResult v1, ADR-0082): its title, summary and blocks, each drawn by its own renderer
 * (plan D10). This release draws kpi, timeseries, chart and narrative; another block type says it will be shown in a
 * later release instead of guessing at it (P3-T8b). Every string from the tool is rendered as text.
 */
import { Badge, Card, CardContent, CardDescription, CardHeader, CardTitle, Notice, type TenantLocale } from "@dcs/ui";

import {
  type Block,
  chartLabel,
  chartSpec,
  deltaView,
  formatValue,
  type Insight,
  isChart,
  isKpi,
  isNarrative,
  isTimeseries,
  type KpiBlock,
  type TimeseriesBlock,
  timeseriesSpec,
} from "@/lib/insights";

import { Narrative } from "./narrative";
import { VegaChart } from "./vega-chart";

const IMPORTANCE = {
  low: "neutral",
  medium: "primary",
  high: "warning",
  critical: "danger",
} as const;

export function Kpi({ block, locale }: { block: KpiBlock; locale: TenantLocale }) {
  const delta = block.delta ? deltaView(block.delta) : null;
  return (
    <div className="rounded-md border p-4">
      <p className="text-sm text-muted-foreground">{block.label}</p>
      <p className="mt-1 text-2xl font-semibold tabular-nums">{formatValue(block.value, block.unit, locale)}</p>
      {delta ? (
        <p className="mt-1 flex items-center gap-2 text-xs text-muted-foreground">
          <Badge tone={delta.tone}>{delta.text}</Badge>
          {delta.period}
        </p>
      ) : null}
      {block.caption ? <p className="mt-2 text-xs text-muted-foreground">{block.caption}</p> : null}
    </div>
  );
}

export function Timeseries({ block, locale }: { block: TimeseriesBlock; locale: TenantLocale }) {
  const label = block.title ?? block.series.map((s) => s.name).join(", ");
  return (
    <figure className="space-y-2">
      {block.title ? <figcaption className="text-sm font-medium">{block.title}</figcaption> : null}
      <VegaChart spec={timeseriesSpec(block)} label={label} />
      <details className="text-sm">
        <summary className="cursor-pointer text-muted-foreground">Show the figures</summary>
        <table className="mt-2 w-full text-left text-xs">
          <thead>
            <tr>
              <th className="py-1 pr-4 font-medium">Series</th>
              <th className="py-1 pr-4 font-medium">When</th>
              <th className="py-1 font-medium">Value</th>
            </tr>
          </thead>
          <tbody>
            {block.series.flatMap((s) =>
              s.points.map((p) => (
                <tr key={`${s.name}|${p.t}`}>
                  <td className="py-1 pr-4">{s.name}</td>
                  <td className="py-1 pr-4">{p.t}</td>
                  <td className="py-1 tabular-nums">{formatValue(p.v, block.unit, locale)}</td>
                </tr>
              )),
            )}
          </tbody>
        </table>
      </details>
    </figure>
  );
}

export function BlockView({ block, locale }: { block: Block; locale: TenantLocale }) {
  if (isKpi(block)) return <Kpi block={block} locale={locale} />;
  if (isTimeseries(block)) return <Timeseries block={block} locale={locale} />;
  if (isChart(block)) {
    return (
      <figure className="space-y-2">
        {block.title ? <figcaption className="text-sm font-medium">{block.title}</figcaption> : null}
        <VegaChart spec={chartSpec(block.spec)} label={chartLabel(block.title, block.spec)} />
      </figure>
    );
  }
  if (isNarrative(block)) return <Narrative markdown={block.markdown} />;
  return <Notice>This part of the insight ({block.type.replaceAll("_", " ")}) is shown in a later release.</Notice>;
}

export function InsightView({ insight, locale }: { insight: Insight; locale: TenantLocale }) {
  const kpis = insight.blocks.filter(isKpi);
  const rest = insight.blocks.filter((b) => !isKpi(b));
  return (
    <Card>
      <CardHeader>
        <div className="flex items-start justify-between gap-4">
          <CardTitle>{insight.title}</CardTitle>
          <Badge tone={IMPORTANCE[insight.importance] ?? "neutral"}>{insight.importance}</Badge>
        </div>
        {insight.summary ? <CardDescription>{insight.summary}</CardDescription> : null}
      </CardHeader>
      <CardContent className="space-y-4">
        {kpis.length > 0 ? (
          <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
            {kpis.map((block, i) => (
              <Kpi key={`kpi-${i}`} block={block} locale={locale} />
            ))}
          </div>
        ) : null}
        {rest.map((block, i) => (
          <BlockView key={`${block.type}-${i}`} block={block} locale={locale} />
        ))}
      </CardContent>
    </Card>
  );
}
