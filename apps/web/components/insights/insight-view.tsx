/**
 * One insight of a run (InsightResult v1, ADR-0082): its title, summary and blocks, each drawn by its own renderer
 * (plan D10; `blocks.tsx`, every block type since P3-T8b1, ADR-0105), then the evidence behind it as links into D-07.
 * An action proposal block shows the proposal the run kept under that ID. A block no renderer knows says so instead of
 * guessing at it. Every string from the tool is rendered as text.
 */
import type { RunActionProposal } from "@dcs/api-client";
import { Badge, Card, CardContent, CardDescription, CardHeader, CardTitle, Notice, type TenantLocale } from "@dcs/ui";

import {
  type Block,
  type Insight,
  isAnomalyList,
  isChart,
  isForecast,
  isKpi,
  isKpiGroup,
  isNarrative,
  isProposal,
  isRecommendation,
  isSegmentList,
  isTable,
  isTimeseries,
} from "@/lib/insights";

import {
  AnomalyList,
  Chart,
  type DecideWith,
  EvidenceList,
  Forecast,
  Kpi,
  KpiGroup,
  ProposalCard,
  Recommendation,
  SegmentList,
  TableView,
  Timeseries,
} from "./blocks";
import { Narrative } from "./narrative";

export { Kpi, Timeseries } from "./blocks";

const IMPORTANCE = {
  low: "neutral",
  medium: "primary",
  high: "warning",
  critical: "danger",
} as const;

export function BlockView({
  block,
  locale,
  proposals = [],
  decideWith,
}: {
  block: Block;
  locale: TenantLocale;
  proposals?: RunActionProposal[];
  decideWith?: DecideWith;
}) {
  if (isKpi(block)) return <Kpi block={block} locale={locale} />;
  if (isKpiGroup(block)) return <KpiGroup block={block} locale={locale} />;
  if (isTimeseries(block)) return <Timeseries block={block} locale={locale} />;
  if (isTable(block)) return <TableView block={block} locale={locale} />;
  if (isChart(block)) return <Chart block={block} />;
  if (isSegmentList(block)) return <SegmentList block={block} locale={locale} />;
  if (isForecast(block)) return <Forecast block={block} locale={locale} />;
  if (isAnomalyList(block)) return <AnomalyList block={block} locale={locale} />;
  if (isRecommendation(block)) return <Recommendation block={block} />;
  if (isNarrative(block)) return <Narrative markdown={block.markdown} />;
  if (isProposal(block)) {
    const proposal = proposals.find((p) => p.key === block.proposal_id);
    return <ProposalCard proposal={proposal} locale={locale} decideWith={decideWith} />;
  }
  return <Notice>This part of the insight ({block.type.replaceAll("_", " ")}) cannot be shown.</Notice>;
}

export function InsightView({
  insight,
  locale,
  proposals = [],
  decideWith,
}: {
  insight: Insight;
  locale: TenantLocale;
  /** The run's kept proposals, which its action proposal blocks show. */
  proposals?: RunActionProposal[];
  /** On a page where people decide about proposals (P3-T8c1, ADR-0106). */
  decideWith?: DecideWith;
}) {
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
          <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3" data-block="kpi">
            {kpis.map((block, i) => (
              <Kpi key={`kpi-${i}`} block={block} locale={locale} />
            ))}
          </div>
        ) : null}
        {rest.map((block, i) => (
          // data-block: each block's own place on the page, which the E2E journey's visual snapshots take (P3-T8b2)
          <div key={`${block.type}-${i}`} data-block={block.type}>
            <BlockView block={block} locale={locale} proposals={proposals} decideWith={decideWith} />
          </div>
        ))}
        <EvidenceList evidence={Array.isArray(insight.evidence) ? insight.evidence : []} />
      </CardContent>
    </Card>
  );
}
