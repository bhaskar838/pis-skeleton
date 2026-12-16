/**
 * One renderer per InsightResult block type (plan D10; P3-T8a2, ADR-0090; every type since P3-T8b1, ADR-0105), and
 * an insight's evidence. Markdown is `Narrative`'s, in its own module. Every string from the tool is rendered as
 * text; figures are only formatted; links go to D-07 alone, built from an entity and an ID of the shapes it takes.
 */
import type { RunActionProposal } from "@dcs/api-client";
import { Badge, formatDateTime, formatNumber, Notice, Table, TBody, TD, TH, THead, TR, type TenantLocale } from "@dcs/ui";
import Link from "next/link";

import {
  type AnomalyListBlock,
  cellText,
  type ChartBlock,
  chartLabel,
  chartSpec,
  deltaView,
  type Evidence,
  evidenceView,
  type ForecastBlock,
  forecastSpec,
  formatValue,
  governanceText,
  intervalText,
  isNumeric,
  type KpiGroupBlock,
  type KpiValue,
  payloadRows,
  priorityTone,
  type RecommendationBlock,
  recordHref,
  sampleText,
  type SegmentListBlock,
  severityTone,
  type TableBlock,
  type TimeseriesBlock,
  timeseriesSpec,
} from "@/lib/insights";

import { VegaChart } from "./vega-chart";

const LINK = "text-primary underline-offset-4 hover:underline";

export function Kpi({ block, locale }: { block: KpiValue; locale: TenantLocale }) {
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

export function KpiGroup({ block, locale }: { block: KpiGroupBlock; locale: TenantLocale }) {
  return (
    <section className="space-y-2" aria-label={block.title ?? "Figures"}>
      {block.title ? <h3 className="text-sm font-medium">{block.title}</h3> : null}
      <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">
        {block.items.map((item, i) => (
          <Kpi key={`${item.label}-${i}`} block={item} locale={locale} />
        ))}
      </div>
    </section>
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

/** A tool's own chart (bar, line, area, point and the contract's other marks), through the one renderer. */
export function Chart({ block }: { block: ChartBlock }) {
  return (
    <figure className="space-y-2">
      {block.title ? <figcaption className="text-sm font-medium">{block.title}</figcaption> : null}
      <VegaChart spec={chartSpec(block.spec)} label={chartLabel(block.title, block.spec)} />
    </figure>
  );
}

export function TableView({ block, locale }: { block: TableBlock; locale: TenantLocale }) {
  const sample = sampleText(block, locale);
  return (
    <figure className="space-y-2">
      {block.title ? <figcaption className="text-sm font-medium">{block.title}</figcaption> : null}
      <div className="overflow-x-auto">
        <Table>
          <THead>
            <TR>
              {block.columns.map((c) => (
                <TH key={c.key} scope="col" className={isNumeric(c) ? "text-right" : undefined}>
                  {c.label}
                </TH>
              ))}
            </TR>
          </THead>
          <TBody>
            {block.rows.map((row, i) => (
              <TR key={i}>
                {block.columns.map((c) => {
                  const value = row[c.key] ?? null;
                  const href = c.kind === "record" ? recordHref(c.entity, value) : null;
                  return (
                    <TD key={c.key} className={isNumeric(c) ? "text-right tabular-nums" : undefined}>
                      {href ? (
                        <Link href={href} className={LINK}>
                          {cellText(value, c, locale)}
                        </Link>
                      ) : (
                        cellText(value, c, locale)
                      )}
                    </TD>
                  );
                })}
              </TR>
            ))}
          </TBody>
        </Table>
      </div>
      {block.rows.length === 0 ? <p className="text-sm text-muted-foreground">No rows.</p> : null}
      {sample ? <p className="text-xs text-muted-foreground">{sample}</p> : null}
    </figure>
  );
}

export function SegmentList({ block, locale }: { block: SegmentListBlock; locale: TenantLocale }) {
  return (
    <section className="space-y-2" aria-label={block.title ?? "Segments"}>
      {block.title ? <h3 className="text-sm font-medium">{block.title}</h3> : null}
      <ul className="grid gap-3 sm:grid-cols-2">
        {block.segments.map((s, i) => (
          <li key={s.id ?? `${s.name}-${i}`} className="space-y-2 rounded-md border p-4">
            <div className="flex items-baseline justify-between gap-2">
              <p className="font-medium">{s.name}</p>
              <p className="text-sm tabular-nums text-muted-foreground">
                {formatNumber(s.size, locale)}
                {s.share !== undefined ? ` · ${formatValue(s.share, "percent", locale)}` : null}
              </p>
            </div>
            {s.description ? <p className="text-sm text-muted-foreground">{s.description}</p> : null}
            {s.metrics && s.metrics.length > 0 ? (
              <dl className="grid grid-cols-2 gap-2 text-xs">
                {s.metrics.map((m, j) => (
                  <div key={`${m.label}-${j}`}>
                    <dt className="text-muted-foreground">{m.label}</dt>
                    <dd className="tabular-nums">{formatValue(m.value, m.unit, locale)}</dd>
                  </div>
                ))}
              </dl>
            ) : null}
          </li>
        ))}
      </ul>
    </section>
  );
}

export function Forecast({ block, locale }: { block: ForecastBlock; locale: TenantLocale }) {
  const interval = intervalText(block.interval_level);
  return (
    <figure className="space-y-2">
      {block.title ? <figcaption className="text-sm font-medium">{block.title}</figcaption> : null}
      <VegaChart spec={forecastSpec(block)} label={`${block.title ?? "Forecast"}, with its ${interval}`} />
      <p className="text-xs text-muted-foreground">Dashed: the forecast and its {interval}.</p>
      <details className="text-sm">
        <summary className="cursor-pointer text-muted-foreground">Show the figures</summary>
        <table className="mt-2 w-full text-left text-xs">
          <thead>
            <tr>
              <th className="py-1 pr-4 font-medium">When</th>
              <th className="py-1 pr-4 font-medium">Forecast</th>
              <th className="py-1 font-medium">Between</th>
            </tr>
          </thead>
          <tbody>
            {block.forecast.map((p) => (
              <tr key={p.t}>
                <td className="py-1 pr-4">{p.t}</td>
                <td className="py-1 pr-4 tabular-nums">{formatValue(p.v, block.unit, locale)}</td>
                <td className="py-1 tabular-nums">
                  {formatValue(p.lower, block.unit, locale)} and {formatValue(p.upper, block.unit, locale)}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </details>
    </figure>
  );
}

export function AnomalyList({ block, locale }: { block: AnomalyListBlock; locale: TenantLocale }) {
  const unit = block.unit ?? "number";
  return (
    <section className="space-y-2" aria-label={block.title ?? "Anomalies"}>
      {block.title ? <h3 className="text-sm font-medium">{block.title}</h3> : null}
      <ul className="space-y-2">
        {block.anomalies.map((a, i) => (
          <li key={`${a.label}-${i}`} className="rounded-md border p-3 text-sm">
            <div className="flex flex-wrap items-center gap-2">
              <Badge tone={severityTone(a.severity)}>{a.severity}</Badge>
              <span className="font-medium">{a.label}</span>
              {a.t ? <span className="text-muted-foreground">{a.t}</span> : null}
            </div>
            {a.value !== undefined ? (
              <p className="mt-1 tabular-nums">
                {formatValue(a.value, unit, locale)}
                {a.expected !== undefined ? (
                  <span className="text-muted-foreground"> where {formatValue(a.expected, unit, locale)} was expected</span>
                ) : null}
              </p>
            ) : null}
            {a.explanation ? <p className="mt-1 text-muted-foreground">{a.explanation}</p> : null}
          </li>
        ))}
      </ul>
    </section>
  );
}

export function Recommendation({ block }: { block: RecommendationBlock }) {
  return (
    <section className="space-y-2 rounded-md border border-primary/30 bg-accent/40 p-4" aria-label={block.title}>
      <div className="flex items-start justify-between gap-2">
        <h3 className="font-medium">{block.title}</h3>
        <Badge tone={priorityTone(block.priority)}>{block.priority} priority</Badge>
      </div>
      <p className="whitespace-pre-line text-sm">{block.text}</p>
      {block.impact ? <p className="text-sm text-muted-foreground">Impact: {block.impact}</p> : null}
    </section>
  );
}

function asString(v: unknown): string | null {
  return typeof v === "string" && v.length > 0 ? v : null;
}

/** An action proposal, as the result kept it: what it would do, to what, and why. Deciding is P3-T8c's. */
export function ProposalCard({ proposal, locale }: { proposal: RunActionProposal | undefined; locale: TenantLocale }) {
  if (!proposal) return <Notice tone="warning">This proposal was not kept with the run.</Notice>;
  const doc = proposal.proposal;
  const target = typeof doc.target === "object" && doc.target !== null ? (doc.target as Record<string, unknown>) : {};
  const entity = asString(target.entity);
  const ids = Array.isArray(target.ids) ? target.ids.filter((id): id is string => typeof id === "string") : [];
  const links = ids.map((id) => ({ id, href: recordHref(entity ?? undefined, id) })).filter((r) => r.href !== null).slice(0, 5);
  const rationale = asString(doc.rationale);
  const expires = asString(doc.expires_at);
  const payload = payloadRows(doc.payload);
  return (
    <section className="space-y-2 rounded-md border p-4 text-sm" aria-label={`Proposed: ${proposal.title}`}>
      <div className="flex flex-wrap items-start justify-between gap-2">
        <h3 className="font-medium">{proposal.title}</h3>
        <span className="flex items-center gap-2 text-xs text-muted-foreground">
          {governanceText(proposal.governance_level)}
          <Badge tone={proposal.status === "open" ? "primary" : "neutral"}>{proposal.status}</Badge>
        </span>
      </div>
      {rationale ? <p className="whitespace-pre-line">{rationale}</p> : null}
      {entity ? (
        <p className="text-muted-foreground">
          For {formatNumber(ids.length, locale)} {entity.replaceAll("_", " ")} {ids.length === 1 ? "record" : "records"}
          {links.length > 0 ? ": " : ""}
          {links.map((r, i) => (
            <span key={r.id}>
              {i > 0 ? ", " : ""}
              <Link href={r.href as string} className={LINK}>
                {r.id.slice(0, 8)}
              </Link>
            </span>
          ))}
          {ids.length > links.length && links.length > 0 ? ` and ${formatNumber(ids.length - links.length, locale)} more` : ""}
        </p>
      ) : null}
      {payload.length > 0 ? (
        <dl className="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-xs">
          {payload.map((p) => (
            <div key={p.key} className="contents">
              <dt className="text-muted-foreground">{p.key}</dt>
              <dd className="break-all font-mono">{p.value}</dd>
            </div>
          ))}
        </dl>
      ) : null}
      {expires ? <p className="text-xs text-muted-foreground">Open until {formatDateTime(expires, locale)}</p> : null}
      <p className="text-xs text-muted-foreground">Proposals are never carried out on their own.</p>
    </section>
  );
}

/** The core records behind an insight, as links into D-07. */
export function EvidenceList({ evidence }: { evidence: Evidence[] }) {
  if (evidence.length === 0) return null;
  return (
    <section className="space-y-2 border-t pt-3 text-sm" aria-label="Evidence">
      <h3 className="font-medium">Evidence</h3>
      <ul className="space-y-1">
        {evidence.map((e, i) => {
          const view = evidenceView(e);
          return (
            <li key={`${e.entity}-${i}`}>
              <span>{view.label}</span>
              {view.filter ? (
                <>
                  {" "}
                  {view.filter.href ? (
                    <Link href={view.filter.href} className={LINK}>
                      ({view.filter.text})
                    </Link>
                  ) : (
                    <span className="text-muted-foreground">({view.filter.text})</span>
                  )}
                </>
              ) : null}
              {view.records.length > 0 ? (
                <span className="text-muted-foreground">
                  {": "}
                  {view.records.map((r, j) => (
                    <span key={r.id}>
                      {j > 0 ? ", " : ""}
                      <Link href={r.href} className={LINK}>
                        {r.id.slice(0, 8)}
                      </Link>
                    </span>
                  ))}
                  {view.more > 0 ? ` and ${formatNumber(view.more)} more` : ""}
                </span>
              ) : null}
            </li>
          );
        })}
      </ul>
    </section>
  );
}
