import type {
  OfferedToolDetail,
  Recommendation,
  ToolActivationList,
  ToolRunList,
} from "@dcs/api-client";
import { ForbiddenState, PageHeader } from "@dcs/ui";
import type { Metadata } from "next";
import Link from "next/link";
import { notFound } from "next/navigation";

import { activateTool, assessAgain } from "@/app/(app)/toolkit/recommendation/actions";
import { ApiState } from "@/components/api-state";
import { ToolDetailView } from "@/components/toolkit/tool-detail";
import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import { MARKET, toolHref } from "@/lib/marketplace";
import { can } from "@/lib/org";
import { TOOL_ID } from "@/lib/toolkit";

export const metadata: Metadata = { title: "Tool" };

// T-03 (SPEC §9.2): one tool, what it needs against this business's readiness, and activating it (P3-T9b2;
// ADR-0096, ADR-0097).
export default async function ToolPage({ params }: { params: Promise<{ toolId: string }> }) {
  const { membership } = await requireContext();
  if (!can(membership, "tools:read")) return <ForbiddenState />;
  const { toolId } = await params;
  if (!TOOL_ID.test(toolId)) notFound();
  const org = membership.org_id;
  const [tool, recommendation, toolkit, runs] = await Promise.all([
    call<OfferedToolDetail>(`/v1/registry/tools/${toolId}`, { org }),
    call<Recommendation>("/v1/toolkit/recommendation", { org }),
    call<ToolActivationList>("/v1/toolkit/activations", { org }),
    can(membership, "tools:run")
      ? call<ToolRunList>(`/v1/tools/${toolId}/runs?limit=1`, { org, service: "data" })
      : Promise.resolve(null),
  ]);
  const here = toolHref(toolId);
  if (!tool.ok) {
    if (tool.status === 404) notFound();
    return <ApiState result={tool} returnTo={here} />;
  }
  if (!toolkit.ok) return <ApiState result={toolkit} returnTo={here} />;
  if (!recommendation.ok && recommendation.status !== 404) return <ApiState result={recommendation} returnTo={here} />;
  const t = tool.data;
  return (
    <>
      <PageHeader
        title={t.name}
        description={t.description}
        actions={
          <Link href={MARKET} className="text-sm text-primary underline-offset-4 hover:underline">
            Back to the marketplace
          </Link>
        }
      />
      <ToolDetailView
        tool={t}
        item={recommendation.ok ? recommendation.data.items.find((i) => i.tool_id === t.id) : undefined}
        toolkit={toolkit.data}
        canManage={can(membership, "tools:manage")}
        latestRun={runs?.ok ? runs.data.items[0] : undefined}
        activate={activateTool}
        assess={assessAgain}
      />
    </>
  );
}
