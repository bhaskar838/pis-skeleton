/**
 * T-03 tool detail (SPEC §9.2 T-03, P3-T9b2): one tool as the marketplace offers it, where it stands for this
 * organisation, what it needs against the organisation's readiness (✓/✗ from the latest assessment, ADR-0096 §4),
 * what it shows, and the button T-01 would show. Rendered on the server; only the buttons are client components.
 * A tool's words are text, never HTML.
 */
import type { OfferedToolDetail, RecommendationItem, ToolActivationList, ToolRunSummary } from "@dcs/api-client";
import { Badge, Card, CardContent, CardDescription, CardHeader, CardTitle, relativeTime } from "@dcs/ui";
import Link from "next/link";
import type { ReactNode } from "react";

import type { ActionResult } from "@/app/(app)/toolkit/recommendation/actions";
import {
  categoryLabel,
  kindLabel,
  outputsText,
  priceText,
  readsText,
  requirementRows,
  scheduleText,
  standing,
} from "@/lib/marketplace";
import { actionFor, relevanceText, UNLOCK_HREF, unlockLines } from "@/lib/recommendation";
import { runHref, statusView } from "@/lib/toolkit";

import { AssessButton } from "./recommendation-actions";
import { ActionView } from "./recommendation-view";

export interface ToolDetailViewProps {
  tool: OfferedToolDetail;
  item: RecommendationItem | undefined;
  toolkit: ToolActivationList;
  canManage: boolean;
  latestRun: ToolRunSummary | undefined;
  activate: (toolId: string) => Promise<ActionResult>;
  assess: () => Promise<ActionResult>;
}

export function ToolDetailView({ tool, item, toolkit, canManage, latestRun, activate, assess }: ToolDetailViewProps) {
  const activation = toolkit.items.find((a) => a.tool_id === tool.id);
  const where = standing(item, activation);
  const { rows, marked } = requirementRows(tool, item);
  const lines = item?.status === "locked" ? unlockLines(item.unlock_hints) : [];
  return (
    <div className="grid gap-6 lg:grid-cols-[1fr_18rem]">
      <div className="space-y-6">
        <Card>
          <CardHeader>
            <div className="flex items-start justify-between gap-2">
              <CardTitle>For your business</CardTitle>
              <Badge tone={where.tone}>{where.label}</Badge>
            </div>
            {item ? <CardDescription>{relevanceText(item.relevance)}</CardDescription> : null}
          </CardHeader>
          <CardContent className="space-y-3 text-sm">
            {item ? (
              <>
                <p>{item.explanation.text}</p>
                {item.version !== tool.version ? (
                  <p className="text-muted-foreground">
                    The latest assessment read version {item.version}; this is version {tool.version}.
                  </p>
                ) : null}
                <ActionView item={item} action={actionFor(item, toolkit, canManage)} activate={activate} />
              </>
            ) : (
              <p>Your business has not been assessed for this tool yet. It is once the assessment runs again.</p>
            )}
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle>What it needs</CardTitle>
            <CardDescription>
              {marked ? "Against your data and profile at the latest assessment." : "What the tool asks of your data."}
            </CardDescription>
          </CardHeader>
          <CardContent className="space-y-3 text-sm">
            {rows.length === 0 ? (
              <p>It needs no data in particular.</p>
            ) : (
              <ul className="space-y-1" aria-label={`What ${tool.name} needs`}>
                {rows.map((r) => (
                  <li key={r.index} className="flex gap-2">
                    {r.held === null ? (
                      <span aria-hidden className="w-4 text-muted-foreground">
                        •
                      </span>
                    ) : (
                      <span aria-hidden className={r.held ? "w-4 text-success" : "w-4 text-destructive"}>
                        {r.held ? "✓" : "✗"}
                      </span>
                    )}
                    <span>
                      {r.held === null ? null : <span className="sr-only">{r.held ? "Met: " : "Missing: "}</span>}
                      {r.text}
                    </span>
                  </li>
                ))}
              </ul>
            )}
            {rows.length > 0 && !marked ? (
              <div className="flex flex-wrap items-center justify-between gap-2">
                <p className="text-muted-foreground">Assess again to see which of these your data has.</p>
                <AssessButton assess={assess} />
              </div>
            ) : null}
            {item?.status === "locked" ? (
              <div className="space-y-1">
                {lines.length > 0 ? (
                  <ul className="list-disc pl-5" aria-label={`What unlocks ${tool.name}`}>
                    {lines.map((line) => (
                      <li key={line}>{line}</li>
                    ))}
                  </ul>
                ) : null}
                <Link href={UNLOCK_HREF} className="text-primary underline-offset-4 hover:underline">
                  Upload an export to unlock it
                </Link>
              </div>
            ) : null}
          </CardContent>
        </Card>

        <Card>
          <CardHeader>
            <CardTitle>What it shows</CardTitle>
          </CardHeader>
          <CardContent className="space-y-2 text-sm">
            <p>{tool.outputs.length > 0 ? `${outputsText(tool.outputs)}.` : "Nothing it declares yet."}</p>
            {latestRun ? (
              <p>
                <Link href={runHref(tool.id, latestRun.id)} className="text-primary underline-offset-4 hover:underline">
                  See its latest run
                </Link>{" "}
                <span className="text-muted-foreground">
                  ({statusView(latestRun.status).label.toLowerCase()}, {relativeTime(latestRun.requested_at)})
                </span>
              </p>
            ) : (
              <p className="text-muted-foreground">A sample of its output is not available yet.</p>
            )}
          </CardContent>
        </Card>
      </div>

      <Card className="h-fit">
        <CardHeader>
          <CardTitle>About this tool</CardTitle>
        </CardHeader>
        <CardContent>
          <dl className="space-y-3 text-sm">
            <Fact term="Version">{tool.version}</Fact>
            <Fact term="Category">{categoryLabel(tool.category)}</Fact>
            <Fact term="Kind">{kindLabel(tool.kind)}</Fact>
            <Fact term="Price">{priceText(tool.addon_price, toolkit.addons_free)}</Fact>
            <Fact term="Primary tool">{tool.primary_eligible ? "Can be one of your plan's primary tools" : "Add-on only"}</Fact>
            {tool.reads.length > 0 ? <Fact term="Reads">{readsText(tool.reads)}</Fact> : null}
            <Fact term="Runs">{scheduleText(tool.schedule_default)}</Fact>
          </dl>
        </CardContent>
      </Card>
    </div>
  );
}

function Fact({ term, children }: { term: string; children: ReactNode }) {
  return (
    <div>
      <dt className="text-muted-foreground">{term}</dt>
      <dd>{children}</dd>
    </div>
  );
}
