import type { RunLogs, ToolRunDetail, ToolRunList } from "@dcs/api-client";
import { EmptyState, ForbiddenState, Notice, PageHeader } from "@dcs/ui";
import type { Metadata } from "next";
import { notFound } from "next/navigation";

import { ApiState } from "@/components/api-state";
import { InsightView } from "@/components/insights/insight-view";
import { LiveRun } from "@/components/toolkit/live-run";
import { KeptFiles, Proposals, RunHistory, RunLog, RunSummary } from "@/components/toolkit/run-view";
import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import { isInsight } from "@/lib/insights";
import { can } from "@/lib/org";
import { isActive, RUN_ID, TOOL_ID } from "@/lib/toolkit";

export const metadata: Metadata = { title: "Tool run" };

const HISTORY = 10;

// T-05 (SPEC §9.2): one run of a tool and what it found, the engine's output slot (P3-T8a2, ADR-0090); followed live,
// its stored files downloadable and, for people who manage tools, its log (P3-T7c2, ADR-0102).
export default async function ToolRunPage({ params }: { params: Promise<{ toolId: string; runId: string }> }) {
  const { membership } = await requireContext();
  if (!can(membership, "insights:read")) return <ForbiddenState />;
  const { toolId, runId } = await params;
  if (!TOOL_ID.test(toolId) || !RUN_ID.test(runId)) notFound();
  const org = membership.org_id;
  const [run, history, logs] = await Promise.all([
    call<ToolRunDetail>(`/v1/results/runs/${runId}`, { org, service: "data" }),
    can(membership, "tools:run")
      ? call<ToolRunList>(`/v1/tools/${toolId}/runs?limit=${HISTORY}`, { org, service: "data" })
      : Promise.resolve(null),
    can(membership, "tools:manage")
      ? call<RunLogs>(`/v1/results/runs/${runId}/logs`, { org, service: "data" })
      : Promise.resolve(null),
  ]);
  const href = `/toolkit/tools/${toolId}/runs/${runId}`;
  if (!run.ok) {
    if (run.status === 404) {
      return (
        <>
          <PageHeader title={toolId} />
          <EmptyState title="No such run" description="This run does not exist in your organisation." />
        </>
      );
    }
    return <ApiState result={run} returnTo={href} />;
  }
  const r = run.data;
  if (r.tool_id !== toolId) notFound();
  const insights = r.insights.map((i) => ({ key: i.key, value: { ...i.insight, title: i.title } }));
  const shown = insights.filter((i) => isInsight(i.value));
  const locale = {};

  return (
    <>
      {isActive(r.status) ? (
        <LiveRun orgId={org} runId={r.id} realtimeUrl={process.env.NEXT_PUBLIC_REALTIME_URL} />
      ) : null}
      <PageHeader title={toolId} description={`Version ${r.version} · ${r.id}`} />
      <div className="grid gap-6 lg:grid-cols-[1fr_18rem]">
        <div className="space-y-6">
          {r.status === "succeeded" && r.insights.length === 0 ? (
            <EmptyState title="Nothing to report" description="The tool ran and found nothing worth showing." />
          ) : null}
          {r.result_status === "partial" ? (
            <Notice tone="warning">The tool could answer only part of what it was asked.</Notice>
          ) : null}
          {shown.map(({ key, value }) =>
            isInsight(value) ? (
              <InsightView key={key} insight={value} locale={locale} proposals={r.action_proposals} />
            ) : null,
          )}
          {shown.length < insights.length ? (
            <Notice tone="warning">Some of this run&apos;s insights cannot be shown.</Notice>
          ) : null}
          <KeptFiles runId={r.id} artifacts={r.artifacts} />
          <Proposals proposals={r.action_proposals} />
          {logs?.ok ? <RunLog logs={logs.data} /> : null}
        </div>
        <aside className="space-y-6">
          <RunSummary run={r} />
          {history?.ok && history.data.items.length > 0 ? (
            <RunHistory toolId={toolId} runs={history.data.items} current={r.id} />
          ) : null}
        </aside>
      </div>
    </>
  );
}
