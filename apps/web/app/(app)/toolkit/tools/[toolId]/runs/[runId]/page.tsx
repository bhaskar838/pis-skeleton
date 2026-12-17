import type { RunLogs, Team, ToolRunDetail, ToolRunList } from "@dcs/api-client";
import { EmptyState, ForbiddenState, Notice, PageHeader } from "@dcs/ui";
import type { Metadata } from "next";
import { notFound } from "next/navigation";

import { decideProposal } from "@/app/(app)/insights/actions";
import { ApiState } from "@/components/api-state";
import { InsightView } from "@/components/insights/insight-view";
import { LiveRun } from "@/components/toolkit/live-run";
import { PollRefresh } from "@/components/toolkit/poll-refresh";
import { KeptFiles, Proposals, RunHistory, RunLog, RunSummary } from "@/components/toolkit/run-view";
import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import { type Insight, isInsight, proposalKeys } from "@/lib/insights";
import { can } from "@/lib/org";
import { BASIC, type Deciding, ELEVATED, namesOf } from "@/lib/proposals";
import { isActive, RUN_ID, stillStarting, TOOL_ID } from "@/lib/toolkit";

export const metadata: Metadata = { title: "Tool run" };

const HISTORY = 10;

// T-05 (SPEC §9.2): one run of a tool and what it found, the engine's output slot (P3-T8a2, ADR-0090); followed live,
// its stored files downloadable and, for people who manage tools, its log (P3-T7c2, ADR-0102); its action proposals
// decided here by the people their level allows (P3-T8c1, ADR-0106).
export default async function ToolRunPage({
  params,
  searchParams,
}: {
  params: Promise<{ toolId: string; runId: string }>;
  searchParams: Promise<Record<string, string | string[] | undefined>>;
}) {
  const { me, membership } = await requireContext();
  if (!can(membership, "insights:read")) return <ForbiddenState />;
  const { toolId, runId } = await params;
  if (!TOOL_ID.test(toolId) || !RUN_ID.test(runId)) notFound();
  const org = membership.org_id;
  const [run, history, logs, team] = await Promise.all([
    call<ToolRunDetail>(`/v1/results/runs/${runId}`, { org, service: "data" }),
    can(membership, "tools:run")
      ? call<ToolRunList>(`/v1/tools/${toolId}/runs?limit=${HISTORY}`, { org, service: "data" })
      : Promise.resolve(null),
    can(membership, "tools:manage")
      ? call<RunLogs>(`/v1/results/runs/${runId}/logs`, { org, service: "data" })
      : Promise.resolve(null),
    can(membership, "members:read") ? call<Team>(`/v1/orgs/${org}/members`, { org }) : Promise.resolve(null),
  ]);
  const href = `/toolkit/tools/${toolId}/runs/${runId}`;
  if (!run.ok) {
    if (run.status === 404 && stillStarting((await searchParams).requested)) {
      // T-04 opened this page as soon as the API accepted the run; the runner records it moments later.
      return (
        <>
          <PageHeader title={toolId} />
          <EmptyState title="Starting the run" description="It shows here as soon as the tool runner takes it." />
          <PollRefresh />
        </>
      );
    }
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
  const deciding: Deciding = {
    basic: can(membership, BASIC),
    elevated: can(membership, ELEVATED),
    me: me.user.id,
    names: team?.ok ? namesOf(team.data.members) : {},
  };
  const decideWith = { deciding, decide: decideProposal };
  const inInsights = proposalKeys(shown.map((i) => i.value as Insight));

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
              <InsightView
                key={key}
                insight={value}
                locale={locale}
                proposals={r.action_proposals}
                decideWith={decideWith}
              />
            ) : null,
          )}
          {shown.length < insights.length ? (
            <Notice tone="warning">Some of this run&apos;s insights cannot be shown.</Notice>
          ) : null}
          <KeptFiles runId={r.id} artifacts={r.artifacts} />
          <Proposals
            proposals={r.action_proposals.filter((p) => !inInsights.has(p.key))}
            decideWith={decideWith}
          />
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
