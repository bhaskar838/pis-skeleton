import type { ToolActivationList, ToolRunList, ToolRunSummary } from "@dcs/api-client";
import { ForbiddenState, PageHeader } from "@dcs/ui";
import type { Metadata } from "next";

import { ApiState } from "@/components/api-state";
import { MyToolsView } from "@/components/toolkit/my-tools-view";
import { call } from "@/lib/api";
import { requireContext } from "@/lib/context";
import { can } from "@/lib/org";

import { runTool, setToolSchedule, setToolStatus } from "./actions";

export const metadata: Metadata = { title: "My tools" };

const PAGE = "/toolkit/mine";

// T-04 (SPEC §9.2): the organisation's toolkit, to run, schedule, pause and follow (P3-T9c2, P3-T7d3; ADR-0098,
// ADR-0099, ADR-0103 §5, ADR-0104).
export default async function MyToolsPage() {
  const { membership } = await requireContext();
  if (!can(membership, "tools:read")) return <ForbiddenState />;
  const org = membership.org_id;
  const toolkit = await call<ToolActivationList>("/v1/toolkit/activations", { org });
  if (!toolkit.ok) return <ApiState result={toolkit} returnTo={PAGE} />;
  const canRun = can(membership, "tools:run");
  let lastRuns: Record<string, ToolRunSummary | undefined> | null = null;
  if (canRun) {
    const found = await Promise.all(
      toolkit.data.items.map((a) =>
        call<ToolRunList>(`/v1/tools/${a.tool_id}/runs?limit=1`, { org, service: "data" }).then(
          (r) => [a.tool_id, r.ok ? r.data.items[0] : undefined] as const,
        ),
      ),
    );
    lastRuns = Object.fromEntries(found);
  }
  return (
    <>
      <PageHeader
        title="My tools"
        description="The tools in your toolkit. Run one now, follow its last run, set when it runs, or pause it."
      />
      <MyToolsView
        toolkit={toolkit.data}
        lastRuns={lastRuns}
        canRun={canRun}
        canManage={can(membership, "tools:manage")}
        run={runTool}
        setStatus={setToolStatus}
        setSchedule={setToolSchedule}
      />
    </>
  );
}
